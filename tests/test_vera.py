"""Checks for the parts that would silently cost score if they broke."""

from __future__ import annotations

import glob
import json
import pathlib

import pytest
from fastapi.testclient import TestClient

from vera import facts as facts_mod
from vera import guardrails, voice as voice_mod
from vera.compose import compose
from vera.planner import consent_ok, plan
from vera.reply import detect_language, respond
from vera.store import Store, fingerprint

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA = ROOT / "expanded"

pytestmark = pytest.mark.skipif(
    not DATA.exists(),
    reason="run: cd dataset && python generate_dataset.py --out ../expanded",
)

CANNED = "Thank you for contacting Dr. Meera's Dental Clinic! Our team will respond shortly."


@pytest.fixture(autouse=True)
def no_llm(monkeypatch):
    """Tests never call a paid API. The deterministic path is what they assert on."""
    monkeypatch.delenv("VERA_LLM_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
MEERA = "m_001_drmeera_dentist_delhi"


def _load(kind: str, key: str) -> dict[str, dict]:
    return {json.load(open(p))[key]: json.load(open(p))
            for p in glob.glob(str(DATA / kind / "*.json"))}


@pytest.fixture(scope="module")
def data() -> dict:
    return {
        "categories": _load("categories", "slug"),
        "merchants": _load("merchants", "merchant_id"),
        "customers": _load("customers", "customer_id"),
        "triggers": _load("triggers", "id"),
        "pairs": json.load(open(DATA / "test_pairs.json"))["pairs"],
    }


@pytest.fixture
def loaded(data) -> Store:
    store = Store()
    for scope, bucket in (("category", "categories"), ("merchant", "merchants"),
                          ("customer", "customers"), ("trigger", "triggers")):
        for key, payload in data[bucket].items():
            store.put_context(scope, key, 1, payload)
    return store


# --------------------------------------------------------------------- store

def test_context_version_is_idempotent_then_replaces():
    store = Store()
    assert store.put_context("merchant", "m1", 1, {"v": 1}) == (True, None)
    assert store.put_context("merchant", "m1", 1, {"v": 2}) == (False, 1)
    assert store.put_context("merchant", "m1", 2, {"v": 3}) == (True, None)
    assert store.get("merchant", "m1")["v"] == 3
    assert store.counts()["merchant"] == 1


def test_autoreply_strikes_are_keyed_by_merchant_not_conversation():
    """The harness rotates conversation ids, so per-conversation counters never fire."""
    store = Store()
    assert [store.record_autoreply("m1", CANNED) for _ in range(3)] == [1, 2, 3]
    assert fingerprint("THANK you  for contacting!") == fingerprint("thank you for contacting")


# ---------------------------------------------------------------- guardrails

@pytest.mark.parametrize("body, expected", [
    ("Read more at magicpin.com/blog today.", "url_in_body"),
    ("A 9,999-patient trial says so.", "ungrounded_numbers"),
    ("Your stale_posts signal fired.", "internal_jargon"),
    ("Trigger m_001 fired today.", "internal_jargon"),
    ("Want A? Or maybe B?", "multiple_ctas"),
    ("Want this? Extra detail here.", "buried_cta"),
])
def test_guardrails_catch_each_penalty(body, expected):
    found = guardrails.check(body, {"38"}, ["guaranteed"], "binary_yes_no")
    assert any(p.startswith(expected) for p in found), found


def test_guardrails_pass_a_clean_body_and_allow_slot_choices():
    clean = "Dr. Meera, JIDA Oct 2026 p.14 landed — 38% lower recurrence. Want me to draft it?"
    assert guardrails.check(clean, {"2026", "14", "38"}, ["guaranteed"], "open_ended") == []
    assert guardrails.check("Reply 1 for Wed, 2 for Thu?", {"1", "2"}, [], "multi_choice_slot") == []


def test_taboo_vocabulary_is_rejected():
    assert any(p.startswith("taboo") for p in
               guardrails.check("This is guaranteed.", set(), ["guaranteed"], "none"))


# --------------------------------------------------------------------- facts

def test_numbers_are_rendered_and_licensed(data):
    pack = facts_mod.build(data["categories"]["dentists"], data["merchants"][MEERA],
                           data["triggers"]["trg_001_research_digest_dentists"])
    assert pack.get("ctr") == "2.1%"
    assert "2,100" in pack.get("digest_trial_n")
    assert {"2.1", "2,100"} <= pack.allowed


def test_human_date_keeps_the_same_digits():
    assert facts_mod.human_date("2026-05-12") == "12 May 2026"
    assert facts_mod.numbers_in("12 May 2026") <= facts_mod.numbers_in("2026-05-12")


# --------------------------------------------------------------------- voice

def test_language_matching_never_fakes_an_unwritable_language(data):
    category, merchant = data["categories"]["dentists"], data["merchants"][MEERA]
    assert voice_mod.resolve(category, merchant).salutation == "Dr. Meera"
    assert voice_mod.resolve(category, merchant).code_mixed  # merchant lists hi

    def with_pref(pref: str) -> str:
        customer = json.loads(json.dumps(data["customers"]["c_001_priya_for_m001"]))
        customer["identity"]["language_pref"] = pref
        return voice_mod.resolve(category, merchant, customer).lang

    assert with_pref("hi-en mix") == "hi"
    assert with_pref("ta-en mix") == "en"
    assert with_pref("english") == "en"


def test_customer_facing_asks_speak_as_the_merchant(data):
    customer = data["customers"]["c_001_priya_for_m001"]
    v = voice_mod.resolve(data["categories"]["dentists"], data["merchants"][MEERA], customer)
    assert v.facing == "customer"
    assert "main" not in v.ask("binary_yes_no").lower()  # not Vera's first person


# ------------------------------------------------------------------- compose

def test_every_trigger_composes_within_guardrails(data):
    """The whole dataset, end to end: no violations, no silent gaps."""
    skipped = []
    for trigger in data["triggers"].values():
        merchant = data["merchants"].get(trigger.get("merchant_id"))
        if not merchant:
            continue
        message = compose(data["categories"][merchant["category_slug"]], merchant, trigger,
                          data["customers"].get(trigger.get("customer_id")),
                          now="2026-04-26T10:35:00Z", use_llm=False)
        if message is None:
            skipped.append(trigger["id"])
            continue
        assert message.body and message.rationale
        assert message.cta
        assert "http" not in message.body
    assert not skipped, f"unexpectedly silent on {skipped}"


def test_customer_scoped_trigger_sends_as_the_merchant(data):
    trigger = next(t for t in data["triggers"].values()
                   if t["kind"] == "recall_due" and t.get("customer_id"))
    merchant = data["merchants"][trigger["merchant_id"]]
    message = compose(data["categories"][merchant["category_slug"]], merchant, trigger,
                      data["customers"][trigger["customer_id"]], use_llm=False)
    assert message.send_as == "merchant_on_behalf"
    assert message.cta == "multi_choice_slot"


def test_composition_is_deterministic(data):
    merchant = data["merchants"][MEERA]
    args = (data["categories"]["dentists"], merchant,
            data["triggers"]["trg_001_research_digest_dentists"])
    first = compose(*args, now="2026-04-26T10:35:00Z", use_llm=False)
    second = compose(*args, now="2026-04-26T10:35:00Z", use_llm=False)
    assert first.body == second.body and first.suppression_key == second.suppression_key


# ------------------------------------------------------------------- planner

def test_suppression_key_stops_a_second_send(loaded, data):
    trigger_id = "trg_001_research_digest_dentists"
    assert len(plan(loaded, "2026-04-26T10:35:00Z", [trigger_id])) == 1
    assert plan(loaded, "2026-04-26T10:40:00Z", [trigger_id]) == []


def test_opted_out_merchant_is_never_messaged_again(loaded):
    loaded.opt_out(MEERA, days=30)
    assert plan(loaded, "2026-04-26T10:35:00Z", ["trg_001_research_digest_dentists"]) == []


def test_listed_trigger_is_honoured_regardless_of_clock(loaded):
    """The judge's available_triggers list is authoritative. The local simulator
    sends the wall clock against April-dated triggers; dropping on expiry there
    silenced 21 of 25 seed triggers."""
    assert plan(loaded, "2027-01-01T00:00:00Z", ["trg_001_research_digest_dentists"])


def test_tick_respects_the_action_cap(loaded, data):
    actions = plan(loaded, "2026-04-26T10:35:00Z", list(data["triggers"]))
    assert 0 < len(actions) <= 20
    recipients = [a["customer_id"] or a["merchant_id"] for a in actions]
    assert len(recipients) == len(set(recipients)), "one message per recipient per tick"


def test_service_reminders_and_marketing_have_different_consent_bars():
    only_appointments = {"consent": {"scope": ["appointment_reminders"]}, "preferences": {}}
    assert consent_ok("recall_due", only_appointments) is True
    assert consent_ok("customer_lapsed_soft", only_appointments) is False
    assert consent_ok("recall_due", {"consent": {"scope": []}}) is False
    assert consent_ok("recall_due", {"consent": {"scope": ["promotional_offers"]},
                                     "preferences": {"reminder_opt_in": False}}) is False


def test_most_canonical_pairs_produce_a_message(loaded, data):
    ids = [p["trigger_id"] for p in data["pairs"]]
    sent = len(plan(loaded, "2026-04-26T10:35:00Z", ids))
    sent += len(plan(loaded, "2026-04-26T10:40:00Z", ids))
    assert sent >= 25, f"only {sent}/30 canonical pairs produced a message"


# --------------------------------------------------------------------- reply

def test_auto_reply_hell_escalates_and_closes(loaded):
    moves = [respond(loaded, f"conv_auto_{i}", CANNED, MEERA, i)
             for i in range(2, 6)]
    assert moves[0]["action"] == "send"          # flag it for the owner once
    assert moves[1]["action"] == "wait" and moves[1]["wait_seconds"] >= 3600
    assert moves[2]["action"] == "end"           # third strike closes
    assert moves[3]["action"] == "end"


def test_explicit_intent_never_re_qualifies(loaded):
    move = respond(loaded, "conv_intent", "Ok let's do it. What's next?", MEERA, 3)
    assert move["action"] == "send"
    body = move["body"].lower()
    assert not any(q in body for q in ("would you", "do you", "are you", "kya aap"))
    assert any(w in body for w in ("done", "confirm", "draft", "ho gaya"))


def test_hostility_ends_and_suppresses_the_merchant(loaded):
    move = respond(loaded, "conv_hostile", "This is useless spam. Stop messaging me.", MEERA, 2)
    assert move["action"] == "end"
    assert loaded.is_opted_out(MEERA)
    assert plan(loaded, "2026-04-26T10:35:00Z", ["trg_001_research_digest_dentists"]) == []


def test_out_of_scope_declines_but_keeps_the_thread(loaded):
    move = respond(loaded, "conv_gst", "Can you help with my GST filing?", MEERA, 2)
    assert move["action"] == "send"
    assert move["body"].count("?") == 1


def test_language_switch_is_detected_per_turn(loaded):
    assert detect_language("Mujhe yeh karna hai, aap bata dijiye") == "hi"
    assert detect_language("Please send the abstract") is None


# ----------------------------------------------------------------------- api

@pytest.fixture
def client(data) -> TestClient:
    from vera.main import app, store
    store.reset()
    return TestClient(app)


def test_warmup_counts_start_at_zero_then_match(client, data):
    assert client.get("/v1/healthz").json()["contexts_loaded"] == {
        "category": 0, "merchant": 0, "customer": 0, "trigger": 0}

    for scope, bucket in (("category", "categories"), ("merchant", "merchants"),
                          ("customer", "customers")):
        for key, payload in data[bucket].items():
            assert client.post("/v1/context", json={
                "scope": scope, "context_id": key, "version": 1, "payload": payload,
            }).status_code == 200

    assert client.get("/v1/healthz").json()["contexts_loaded"] == {
        "category": 5, "merchant": 50, "customer": 200, "trigger": 0}


def test_context_conflict_and_malformed_status_codes(client, data):
    merchant = data["merchants"][MEERA]
    body = {"scope": "merchant", "context_id": MEERA, "version": 1, "payload": merchant}
    assert client.post("/v1/context", json=body).status_code == 200
    conflict = client.post("/v1/context", json=body)
    assert conflict.status_code == 409
    assert conflict.json()["reason"] == "stale_version"

    bad_scope = client.post("/v1/context", json={**body, "scope": "bogus"})
    assert bad_scope.status_code == 400 and bad_scope.json()["reason"] == "invalid_scope"
    assert client.post("/v1/tick", json={"nope": 1}).status_code == 400


def test_tick_returns_every_required_field(client, data):
    for scope, bucket in (("category", "categories"), ("merchant", "merchants")):
        for key, payload in data[bucket].items():
            client.post("/v1/context", json={"scope": scope, "context_id": key,
                                             "version": 1, "payload": payload})
    trigger = data["triggers"]["trg_001_research_digest_dentists"]
    client.post("/v1/context", json={"scope": "trigger", "context_id": trigger["id"],
                                     "version": 1, "payload": trigger})

    actions = client.post("/v1/tick", json={
        "now": "2026-04-26T10:35:00Z", "available_triggers": [trigger["id"]]}).json()["actions"]
    assert len(actions) == 1
    assert set(actions[0]) == {
        "conversation_id", "merchant_id", "customer_id", "send_as", "trigger_id",
        "template_name", "template_params", "body", "cta", "suppression_key", "rationale"}
    assert client.post("/v1/tick", json={"now": "2026-04-26T10:40:00Z",
                                         "available_triggers": []}).json() == {"actions": []}


def test_updated_context_version_reaches_the_next_message(client, data):
    """Phase 3 adaptation: a v2 push must change what the next send says."""
    for key, payload in data["categories"].items():
        client.post("/v1/context", json={"scope": "category", "context_id": key,
                                         "version": 1, "payload": payload})
    merchant = json.loads(json.dumps(data["merchants"][MEERA]))
    client.post("/v1/context", json={"scope": "merchant", "context_id": MEERA,
                                     "version": 1, "payload": merchant})

    merchant["performance"]["views"] = 9137
    assert client.post("/v1/context", json={"scope": "merchant", "context_id": MEERA,
                                            "version": 2, "payload": merchant}).status_code == 200

    # A trigger the bot has never seen, pushed mid-test — exactly the phase 3 shape.
    trigger = {
        "id": "trg_injected_curious_m001", "scope": "merchant", "kind": "curious_ask_due",
        "source": "internal", "merchant_id": MEERA, "customer_id": None,
        "payload": {"ask_template": "what_service_in_demand_this_week", "last_ask_at": None},
        "urgency": 1, "suppression_key": "curious:m001:2026-W17",
        "expires_at": "2026-05-03T00:00:00Z",
    }
    client.post("/v1/context", json={"scope": "trigger", "context_id": trigger["id"],
                                     "version": 1, "payload": trigger})
    actions = client.post("/v1/tick", json={
        "now": "2026-04-26T10:35:00Z", "available_triggers": [trigger["id"]]}).json()["actions"]
    assert actions and "9,137" in actions[0]["body"]


# ------------------------------------------------------- degenerate input

DEGENERATE = [
    ("empty category", {"category": {}}),
    ("empty merchant", {"merchant": {}}),
    ("empty trigger", {"trigger": {}}),
    ("category without voice", {"drop_category": "voice"}),
    ("merchant without identity", {"drop_merchant": "identity"}),
    ("merchant without performance", {"drop_merchant": "performance"}),
    ("null sub-objects", {"merchant_patch": {"performance": None, "offers": None,
                                             "signals": None, "identity": None}}),
    ("performance holding strings", {"merchant_patch": {
        "performance": {"views": "lots", "ctr": "high", "delta_7d": {"views_pct": "up"}}}}),
    ("payload is a list", {"trigger_patch": {"payload": [1, 2, 3]}}),
    ("payload is None", {"trigger_patch": {"payload": None}}),
    ("unknown trigger kind", {"trigger_patch": {"kind": "invented_kind_2099"}}),
    ("unparseable dates", {"trigger_patch": {"payload": {"due_date": "nope",
                                                         "x_iso": "2026-13-45"}}}),
    ("emoji and markup in name", {"merchant_patch": {
        "identity": {"name": "Dr 🦷 M<b>&</b>x", "owner_first_name": "🦷", "languages": ["hi"]}}}),
    ("5k-char name", {"merchant_patch": {
        "identity": {"name": "X" * 5000, "owner_first_name": "Y" * 2000}}}),
]


@pytest.mark.parametrize("label, mutation", DEGENERATE, ids=[d[0] for d in DEGENERATE])
def test_degenerate_context_never_raises(data, label, mutation):
    """Judge-injected context is not guaranteed well-formed. Compose or stay silent."""
    category = mutation.get("category", dict(data["categories"]["dentists"]))
    merchant = mutation.get("merchant", json.loads(json.dumps(data["merchants"][MEERA])))
    trigger = mutation.get("trigger",
                           dict(data["triggers"]["trg_001_research_digest_dentists"]))
    if "drop_category" in mutation:
        category = {k: v for k, v in category.items() if k != mutation["drop_category"]}
    if "drop_merchant" in mutation:
        merchant = {k: v for k, v in merchant.items() if k != mutation["drop_merchant"]}
    merchant.update(mutation.get("merchant_patch", {}))
    trigger.update(mutation.get("trigger_patch", {}))

    message = compose(category, merchant, trigger, None,
                      now="2026-04-26T10:35:00Z", use_llm=False)
    if message is not None:           # silence is an acceptable outcome
        assert message.body.strip()
        assert "None" not in message.body
        assert "http" not in message.body


def test_non_numeric_metrics_are_dropped_not_printed(data):
    merchant = json.loads(json.dumps(data["merchants"][MEERA]))
    merchant["performance"] = {"views": "many", "ctr": "high", "window_days": None}
    pack = facts_mod.build(data["categories"]["dentists"], merchant,
                           data["triggers"]["trg_001_research_digest_dentists"])
    assert "views" not in pack.items and "ctr" not in pack.items


def test_non_string_language_preference_is_tolerated(data):
    customer = json.loads(json.dumps(data["customers"]["c_001_priya_for_m001"]))
    customer["identity"]["language_pref"] = 12345
    voice = voice_mod.resolve(data["categories"]["dentists"], data["merchants"][MEERA], customer)
    assert voice.lang in {"en", "hi"}


def test_unparseable_now_does_not_expire_everything(loaded):
    """A bad clock must not silently suppress every trigger."""
    assert plan(loaded, "not-a-timestamp", ["trg_001_research_digest_dentists"])


# ---------------------------------------------------------- rewrite safety

def test_rewrite_may_not_introduce_new_names_or_sources():
    draft = "Dr. Meera, JIDA Oct 2026 p.14 landed — 38% lower recurrence. Draft it?"
    reference = draft + " high risk adults"
    assert guardrails.unsupported_terms(draft, reference) == []
    invented = draft.replace("JIDA", "Lancet India")
    assert guardrails.unsupported_terms(invented, reference)
    # Rewording and Hindi code-mix must not be flagged.
    reworded = "Dr. Meera, JIDA Oct 2026 p.14: 38% lower recurrence. Main draft kar dun?"
    assert guardrails.unsupported_terms(reworded, reference) == []


# ------------------------------------------------------------ tick limits

def test_tick_is_capped_and_deduped_under_load(loaded, data):
    """100 triggers offered at once still yields at most 20, one per recipient."""
    actions = plan(loaded, "2026-04-26T10:35:00Z", list(data["triggers"]))
    assert len(actions) <= 20
    recipients = [a["customer_id"] or a["merchant_id"] for a in actions]
    assert len(recipients) == len(set(recipients))


def test_oversized_and_concurrent_pushes_are_handled(client, data):
    """A ~400KB payload (under the 500KB cap) is accepted, and parallel pushes are safe."""
    import threading

    big = dict(data["merchants"][MEERA])
    big["filler"] = "x" * 400_000
    assert client.post("/v1/context", json={
        "scope": "merchant", "context_id": "m_big", "version": 1, "payload": big,
    }).status_code == 200

    errors: list[Exception] = []

    def push(index: int) -> None:
        try:
            client.post("/v1/context", json={
                "scope": "merchant", "context_id": f"m_thread_{index}",
                "version": 1, "payload": data["merchants"][MEERA]})
        except Exception as exc:                        # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=push, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert client.get("/v1/healthz").json()["contexts_loaded"]["merchant"] >= 17


# ------------------------------------------------------ multi-turn replay

def _fresh_thread(loaded) -> str:
    """Open a real thread via a tick, the way the harness does."""
    action = plan(loaded, "2026-04-26T10:35:00Z", ["trg_001_research_digest_dentists"])[0]
    return action["conversation_id"]


def test_bare_yes_is_intent_and_delivers_an_artefact(loaded):
    move = respond(loaded, _fresh_thread(loaded), "Yes", MEERA, 2)
    assert move["action"] == "send"
    assert '"' in move["body"]                      # an actual quoted draft, not a promise
    assert "confirm" in move["body"].lower()


def test_full_conversation_yes_confirm_thanks(loaded):
    conv = _fresh_thread(loaded)
    first = respond(loaded, conv, "yes go ahead", MEERA, 2)
    second = respond(loaded, conv, "CONFIRM", MEERA, 3)
    third = respond(loaded, conv, "thanks", MEERA, 4)
    assert first["action"] == "send"
    assert second["action"] == "send" and second["body"] != first["body"]   # completion, not a repeat
    assert third["action"] == "end"


def test_soft_no_closes_without_global_opt_out(loaded):
    move = respond(loaded, _fresh_thread(loaded), "No thanks", MEERA, 2)
    assert move["action"] == "end"
    assert not loaded.is_opted_out(MEERA)           # a soft no is not "never contact me"


def test_no_problem_is_not_a_decline(loaded):
    move = respond(loaded, _fresh_thread(loaded), "No problem, go ahead", MEERA, 2)
    assert move["action"] == "send"


def test_explicit_deferral_beats_a_yes(loaded):
    move = respond(loaded, _fresh_thread(loaded), "ok but later", MEERA, 2)
    assert move["action"] == "wait"


def test_human_thank_you_is_not_an_auto_reply(loaded):
    move = respond(loaded, "conv_thanks", "Shukriya", MEERA, 2)
    assert "auto-reply" not in (move.get("body") or "").lower()


def test_repeated_non_canned_message_is_treated_as_auto_reply(loaded):
    canned = "Hello! We are open 10am to 9pm, all days. Visit us anytime."
    first = respond(loaded, "conv_r1", canned, MEERA, 2)
    second = respond(loaded, "conv_r2", canned, MEERA, 3)
    assert "auto-reply" not in (first.get("body") or "").lower()
    assert "auto-reply" in (second.get("body") or "").lower()


def test_in_scope_question_is_answered_from_facts(loaded):
    move = respond(loaded, _fresh_thread(loaded), "What offer is live right now?", MEERA, 2)
    assert move["action"] == "send"
    assert "299" in move["body"]                    # Meera's real live offer price


def test_customer_slot_pick_confirms_in_merchant_voice(loaded, data):
    recall = next(t["id"] for t in data["triggers"].values()
                  if t["kind"] == "recall_due" and t.get("customer_id") == "c_001_priya_for_m001")
    action = plan(loaded, "2026-04-26T10:35:00Z", [recall])[0]
    move = respond(loaded, action["conversation_id"], "2", MEERA, 2, from_role="customer")
    assert move["action"] == "send"
    assert "Thu 6 Nov" in move["body"]              # the second offered slot
    assert "main " not in move["body"].lower()      # not Vera's first person


def test_customer_decline_just_closes(loaded, data):
    recall = next(t["id"] for t in data["triggers"].values()
                  if t["kind"] == "recall_due" and t.get("customer_id") == "c_001_priya_for_m001")
    action = plan(loaded, "2026-04-26T10:35:00Z", [recall])[0]
    move = respond(loaded, action["conversation_id"], "nahi", MEERA, 2, from_role="customer")
    assert move["action"] == "end"
    assert not loaded.is_opted_out(MEERA)           # a customer's no never mutes the merchant


def test_artefact_matches_the_advice_given(loaded, data):
    """Weekend IPL: the advice was 'skip the promo, push delivery' — the draft must agree."""
    ipl = next(t["id"] for t in data["triggers"].values() if t["kind"] == "ipl_match_today")
    action = plan(loaded, "2026-04-26T10:35:00Z", [ipl])[0]
    move = respond(loaded, action["conversation_id"], "ok do it", action["merchant_id"], 2)
    assert "delivery" in move["body"].lower()
    assert "Buy 1 Pizza" not in move["body"]


@pytest.mark.parametrize("key, expected", [
    ("sk-ant-abc", "anthropic"), ("AIzaSyXYZ", "gemini"), ("AQ.Ab8xyz", "gemini"),
    ("sk-proj-123", "openai")])
def test_llm_provider_follows_the_key(monkeypatch, key, expected):
    from vera import llm
    monkeypatch.setenv("VERA_LLM_API_KEY", key)
    monkeypatch.delenv("VERA_LLM_MODEL", raising=False)
    assert llm.provider() == expected
    assert llm.model() == llm.DEFAULT_MODELS[expected]


def test_llm_breaker_trips_then_recovers_after_cooldown(monkeypatch):
    from vera import llm
    monkeypatch.setenv("VERA_LLM_API_KEY", "AIzaTEST")
    monkeypatch.setattr(llm, "_openai_compatible", lambda prompt, timeout: None)
    monkeypatch.setattr(llm, "_failures", 0)
    for i in range(llm.MAX_CONSECUTIVE_FAILURES):
        assert llm.polish(f"draft {i}?", "peer") is None
    assert llm.enabled() is False                     # tripped
    monkeypatch.setattr(llm, "_tripped_at", llm._tripped_at - llm.COOLDOWN_S - 1)
    assert llm.enabled() is True                      # cooldown over: retries
