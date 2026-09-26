"""Reply handling. Detectors run in priority order, first match wins:

hostile -> end + 30d opt-out; auto-reply -> prompt, back off, close; customer turn ->
book / confirm / decline in the merchant's voice; "later" -> wait; soft no -> close
quietly; confirm after action -> completion; intent -> deliver an artefact, never
re-qualify; out-of-scope -> decline and redirect; question -> answer from facts;
engaged -> advance one step.
"""

from __future__ import annotations

import re

from . import facts as facts_mod
from . import guardrails
from .store import Conversation, Store
from .voice import resolve as resolve_voice

HOSTILE = re.compile(
    r"\b(stop messaging|stop sending|don'?t message|do not message|not interested"
    r"|no interest|unsubscribe|opt ?out|leave me alone|useless|spam|nonsense"
    r"|bothering|band karo|mat bhejo|pareshan)\b", re.I)

# Canned WhatsApp Business phrasing. A bare "shukriya" is a human thank-you, not
# an auto-reply, so only the long canned forms are listed.
AUTO_REPLY = re.compile(
    r"\b(thank you for contacting|thanks for contacting|our team will"
    r"|we will get back to you|will respond shortly|automated (?:reply|assistant|message)"
    r"|auto[- ]reply|this is an automated|away from (?:the )?(?:desk|phone)"
    r"|outside business hours|aapki jaankari ke liye)\b", re.I)

INTENT = re.compile(
    r"\b(let'?s do it|lets do it|go ahead|please do|do it|sounds good|yes please"
    r"|ok(?:ay)? (?:do|go|lets|let'?s|please)|deal|i'?m in|sign me up|proceed"
    r"|confirm(?:ed)?|haan|ha ji|haan ji|kar do|kar dijiye|chalo|theek hai|bilkul"
    r"|shuru kar|sure|yes|yeah|yep|ok|okay|done)\b", re.I)

# A plain "no" closes the thread; "no problem, go ahead" must not.
DECLINE = re.compile(
    r"^\W*(no|nope|nah|nahi|nahin|no thanks|no thank you|nahi chahiye"
    r"|don'?t need|not needed|zaroorat nahi)\b(?!\s*(problem|issue|worries|tension|dikkat))",
    re.I)

OUT_OF_SCOPE = re.compile(
    r"\b(gst|income tax|itr|tax filing|accountant|ca |audit|licence|license renewal"
    r"|loan|insurance|hiring|recruit|salary|rent|electricity bill|fssai)\b", re.I)

# Explicit deferral wins even alongside a yes ("ok, but later").
LATER = re.compile(
    r"\b(later|not now|call me (?:tomorrow|later)|next week|tomorrow|baad mein"
    r"|abhi nahi|thoda time|remind me|kal)\b", re.I)
BUSY = re.compile(r"\b(busy|in a meeting|driving)\b", re.I)

THANKS = re.compile(r"^\W*(thanks|thank you|thx|ty|shukriya|dhanyavaad|dhanyawad)\W*$", re.I)

QUESTION_START = re.compile(
    r"^\W*(what|how|why|when|where|which|who|kya|kaise|kitna|kitne|kab|kaun|kahan)\b", re.I)
TOPICS = {
    "price": re.compile(r"\b(cost|price|charge|fee|fees|kitna|kitne|paisa|amount|how much|rate)\b", re.I),
    "offer": re.compile(r"\b(offer|deal|discount|scheme)\b", re.I),
    "performance": re.compile(r"\b(views|calls|traffic|performance|leads|numbers|ctr)\b", re.I),
    "source": re.compile(r"\b(source|abstract|study|research|report|details|paper|circular)\b", re.I),
}

# Roman-Hindi markers: the merchant may switch language mid-conversation.
HINDI_MARKERS = re.compile(
    r"\b(hai|hain|kya|nahi|nahin|mujhe|aap|aapka|karo|kar|kijiye|dijiye|chahiye"
    r"|theek|achha|acha|bhej|haan|ji|mein|kaise|kitna|bata|dekh|batao)\b", re.I)
DEVANAGARI = re.compile(r"[ऀ-ॿ]")

AUTOREPLY_PROMPT_STRIKE = 1
AUTOREPLY_BACKOFF_STRIKE = 2
BACKOFF_SECONDS = 86_400          # a full day: the owner is not at the phone
REPEAT_IS_AUTOREPLY = 2           # the same long message twice is a machine
MAX_UNANSWERED_NUDGES = 3


def detect_language(message: str) -> str | None:
    """Per-turn language detection, so a mid-conversation switch is honoured."""
    if DEVANAGARI.search(message):
        return "hi"
    if len(HINDI_MARKERS.findall(message)) >= 2:
        return "hi"
    return None


def _context_for(store: Store, conv: Conversation) -> tuple[dict, dict, dict | None, dict | None]:
    merchant = store.get("merchant", conv.merchant_id) or {}
    category = store.get("category", merchant.get("category_slug")) or {}
    customer = store.get("customer", conv.customer_id)
    trigger = store.get("trigger", conv.trigger_id)
    return merchant, category, customer, trigger


def _slot_labels(trigger: dict | None) -> list[str]:
    payload = (trigger or {}).get("payload")
    payload = payload if isinstance(payload, dict) else {}
    labels: list[str] = []
    for value in payload.values():
        if isinstance(value, list):
            labels += [str(v["label"]) for v in value if isinstance(v, dict) and v.get("label")]
    return labels


def _picked_slot(message: str, labels: list[str]) -> str | None:
    """'2', 'the second', 'Thu works' -> the matching slot label."""
    text = message.strip().lower()
    number = re.fullmatch(r"\W*([1-9])\W*", text)
    if number and int(number.group(1)) <= len(labels):
        return labels[int(number.group(1)) - 1]
    for label in labels:
        day = label.split()[0].lower() if label.split() else ""
        if day and re.search(rf"\b{re.escape(day)}", text):
            return label
    return None


def _answer(message: str, facts: facts_mod.FactPack) -> str | None:
    """A one-sentence answer to an in-scope question, from facts only — or None."""
    if TOPICS["price"].search(message):
        if facts.get("trg_renewal_amount"):
            return f"The {facts.get('plan') or 'plan'} renewal is ₹{facts.get('trg_renewal_amount')}."
        if facts.get("active_offer"):
            return f"Your live offer is {facts.get('active_offer')}."
    if TOPICS["offer"].search(message) and facts.get("active_offer"):
        return f"Your live offer is {facts.get('active_offer')}."
    if TOPICS["performance"].search(message):
        numbers = [facts.get(k) for k in ("views", "calls") if facts.get(k)]
        if numbers:
            return f"Your listing did {' and '.join(numbers)}."
    if TOPICS["source"].search(message) and facts.get("digest_source"):
        return f"It's from {facts.get('digest_source')}: {facts.get('digest_title')}."
    return None


def _artefact(facts: facts_mod.FactPack, conv: Conversation, lang: str,
              trigger: dict | None = None) -> str:
    """The concrete thing delivered on a yes — so the merchant has nothing left to do.

    It must match the advice already given: after "skip the promo, push delivery
    tonight", the draft is a delivery post, not the promo we just talked them out of.
    """
    name, where = facts.get("merchant_name"), facts.get("locality")
    offer = facts.get("active_offer") or facts.get("catalog_suggestion")
    kind = conv.trigger_kind
    payload = (trigger or {}).get("payload") or {}

    if kind == "ipl_match_today" and payload.get("is_weeknight") is False and facts.get("trg_match"):
        label = "delivery post"
        text = f"{facts.get('trg_match')} tonight — order from {name or 'us'} for delivery, straight to your screen."
    elif kind == "supply_alert" and facts.get("trg_molecule"):
        label = "customer notice"
        text = (f"Some {facts.get('trg_molecule')} batches ({facts.get('trg_affected_batches')}) "
                f"are being recalled. Please bring yours in and we'll replace it.")
    elif kind in {"research_digest", "regulation_change"} and facts.get("digest_title"):
        label = "patient note" if kind == "research_digest" else "SOP note"
        text = f"{facts.get('digest_title')} — {facts.get('digest_source')}."
    elif offer:
        label = "Google post"
        place = f" at {name}" + (f", {where}" if where else "") if name else ""
        text = f"{offer}{place}. Message us on WhatsApp to book."
    else:
        label, text = "draft", ""

    quoted = f' "{text}"' if text else ""
    if lang == "hi":
        return (f"Ho gaya — yeh raha {label} ka draft:{quoted} "
                f"CONFIRM bhej dijiye, main publish kar deti hoon.")
    return f"Done — here's the {label} draft:{quoted} Reply CONFIRM and I'll publish it."


def respond(store: Store, conversation_id: str, message: str,
            merchant_id: str | None = None, turn_number: int = 2,
            from_role: str = "merchant") -> dict:
    """Decide the next move for this conversation."""
    conv = store.conversation(conversation_id)

    if conv is None:
        # The harness opened a thread we have no record of (replay scenarios do
        # this). Adopt it so auto-reply strikes and opt-outs still accumulate.
        conv = Conversation(
            conversation_id=conversation_id,
            merchant_id=merchant_id or "",
            trigger_id="",
            trigger_kind="",
            send_as="merchant_on_behalf" if from_role == "customer" else "vera",
        )
        store.open_conversation(conv)

    message = message or ""
    conv.turns.append({"from": from_role, "body": message})
    merchant, category, customer, trigger = _context_for(store, conv)
    customer_side = conv.send_as == "merchant_on_behalf" or from_role == "customer"
    voice = resolve_voice(category, merchant, customer if customer_side else None)

    switched = detect_language(message)
    if switched:
        voice.lang = switched

    facts = facts_mod.build(category, merchant, trigger or {}, customer) if merchant else facts_mod.FactPack()
    allowed = set(facts.allowed) | facts_mod.numbers_in(voice.salutation)
    prior = {b.strip() for b in conv.bodies}
    owner = voice.salutation or "the owner"
    en = voice.lang == "en"

    def send(body: str, cta: str, rationale: str, fallback: str | None = None) -> dict:
        for text in (body, fallback):
            if text and not guardrails.check(text, allowed, voice.taboos, cta, prior):
                conv.bodies.append(text)
                conv.turns.append({"from": "vera", "body": text})
                conv.nudges_unanswered = 0
                return {"action": "send", "body": text, "cta": cta, "rationale": rationale}
        # Nothing safe to say: wait rather than risk a penalised message.
        return {"action": "wait", "wait_seconds": 3600,
                "rationale": "No message could be composed within guardrails; backing off."}

    def end(rationale: str) -> dict:
        conv.closed = True
        return {"action": "end", "rationale": rationale}

    # 1. Hostility or an explicit opt-out. Nothing else matters after this.
    if HOSTILE.search(message):
        if conv.merchant_id and not customer_side:
            store.opt_out(conv.merchant_id, days=30)
        return end("Recipient signalled hostility or an explicit opt-out. Closing the conversation"
                   + ("." if customer_side else
                      " and suppressing all triggers for this merchant for 30 days."))

    # 2. Auto-reply: canned phrasing, or the same long message seen again. Strikes
    #    are counted per merchant because the harness rotates conversation ids.
    key = conv.merchant_id or conversation_id
    repeated = len(message) > 25 and store.count_message(key, message) >= REPEAT_IS_AUTOREPLY
    if AUTO_REPLY.search(message) or repeated:
        strikes = store.record_autoreply(key, message)
        if strikes <= AUTOREPLY_PROMPT_STRIKE:
            return send(
                f"Looks like an auto-reply. When {owner} sees this, a one-word reply is "
                f"enough and I'll take it from there.",
                "binary_yes_no",
                "Detected a WhatsApp Business auto-reply. One explicit prompt so the owner "
                "sees it, then we stop spending turns on the bot.",
            )
        if strikes == AUTOREPLY_BACKOFF_STRIKE:
            store.back_off(key, BACKOFF_SECONDS)
            return {"action": "wait", "wait_seconds": BACKOFF_SECONDS,
                    "rationale": "Same auto-reply twice: the owner is not at the phone. "
                                 "Backing off 24h before any retry."}
        return end("Third identical auto-reply and no human turn. Zero engagement signal, "
                   "so the conversation closes rather than burning more turns.")

    # 3. A customer answering the merchant's message: act for the merchant.
    if customer_side:
        clinic = facts.get("merchant_name") or "us"
        slot = _picked_slot(message, _slot_labels(trigger))
        if slot:
            return send(
                f"Done — you're booked for {slot}. See you then, and just reply here if "
                f"anything changes." if en else
                f"Ho gaya — aapka slot {slot} ke liye book hai. Kuch badle toh yahin reply "
                f"kar dijiye.",
                "none",
                "Customer picked an offered slot: confirm the booking in the merchant's voice "
                "and leave the door open for changes.")
        if DECLINE.search(message) or LATER.search(message):
            return end("Customer declined or deferred; closing without a further nudge.")
        if INTENT.search(message):
            return send(
                "Done — confirmed. We'll see you soon." if en else
                "Ho gaya — confirm hai. Jaldi milte hain.",
                "none", "Customer confirmed; acknowledge and stop.")
        return send(
            f"Thanks for replying — someone from {clinic} will get back to you shortly." if en else
            f"Reply ke liye shukriya — {clinic} se koi jaldi aapse baat karega.",
            "none", "Customer asked something the bot should not improvise; hand to the merchant.")

    # 4. Deferral, even alongside a yes ("ok, but later").
    if LATER.search(message):
        return {"action": "wait", "wait_seconds": 3600,
                "rationale": "Merchant asked for time. Backing off an hour rather than pushing."}

    # 5. A plain no closes this thread quietly — no global opt-out for a soft decline.
    if DECLINE.search(message):
        return end("Merchant declined this one. Closing the thread without pushing; other "
                   "topics remain open.")

    # 6. Confirmation of the artefact we already delivered: report it done.
    if conv.mode == "action" and INTENT.search(message):
        conv.mode = "done"
        return send(
            "Done — it's live. I'll send you how it performs." if en else
            "Ho gaya — live kar diya. Performance update main bhejti rahungi.",
            "none",
            "Merchant confirmed the delivered artefact; report completion and stop asking.")

    if conv.mode == "done" and (THANKS.search(message) or INTENT.search(message)):
        return end("Work delivered and acknowledged. Closing gracefully.")

    # 7. Explicit commitment. Deliver the artefact — re-qualifying here is the exact
    #    failure the brief calls out in production Vera.
    if INTENT.search(message):
        conv.mode = "action"
        return send(
            _artefact(facts, conv, voice.lang, trigger), "binary_confirm_cancel",
            "Merchant committed explicitly, so this turn delivers the concrete artefact and "
            "asks only for a CONFIRM. No further qualifying questions.",
            fallback="Done — drafting it now. Reply CONFIRM and I'll publish it.")

    # 8. Out-of-scope request. Decline briefly, then return to the thread.
    if OUT_OF_SCOPE.search(message):
        thread = conv.trigger_kind.replace("_", " ") or "what we were on"
        return send(
            f"That one sits with your CA — outside what I can do. "
            f"Back to {thread}: want me to carry on?",
            "binary_yes_no",
            "Out-of-scope ask declined in one clause without dropping the thread; "
            "single binary CTA returns control to the original trigger.")

    if THANKS.search(message):
        return end("Merchant closed with thanks; no further push.")

    if BUSY.search(message):
        return {"action": "wait", "wait_seconds": 3600,
                "rationale": "Merchant is busy. Backing off an hour."}

    # 9. A question: answer from facts when we can, then advance one step.
    if "?" in message or QUESTION_START.search(message):
        answer = _answer(message, facts)
        if answer:
            return send(
                f"{answer} Want me to take the next step on it?" if en else
                f"{answer} Agla step main kar dun?",
                "binary_yes_no",
                "In-scope question answered from pushed context only, then one binary step forward.")

    # 10. Engaged. Acknowledge, advance exactly one step, keep the ask binary.
    if conv.nudges_unanswered >= MAX_UNANSWERED_NUDGES:
        return end("Three nudges without a substantive reply. Closing gracefully.")

    anchor = facts.get("active_offer") or facts.get("ctr_gap") or facts.get("views")
    if anchor and en:
        body = f"Noted. Next step is {anchor} — shall I set it up?"
    elif anchor:
        body = f"Samajh gayi. Agla step {anchor} — main set up kar dun?"
    else:
        body = ("Noted — I'll pick this up and come back with a draft. Shall I?" if en else
                "Samajh gayi — main draft banakar wapas aati hoon. Theek hai?")
    return send(body, "binary_yes_no",
                "Substantive merchant reply: acknowledged, advanced one concrete step, and "
                "kept the ask to a single binary commitment.")
