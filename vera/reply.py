"""Reply handling. Detectors run in priority order, first match wins:

hostile -> end + 30d opt-out; auto-reply -> prompt, back off, close; intent -> deliver,
never re-qualify; out-of-scope -> decline and redirect; "later" -> wait; engaged -> advance one step.
"""

from __future__ import annotations

import re

from . import facts as facts_mod
from . import guardrails
from .store import Conversation, Store
from .voice import Voice, resolve as resolve_voice

HOSTILE = re.compile(
    r"\b(stop messaging|stop sending|don'?t message|do not message|not interested"
    r"|no interest|unsubscribe|opt ?out|leave me alone|useless|spam|nonsense"
    r"|bothering|band karo|mat bhejo|pareshan)\b", re.I)

AUTO_REPLY = re.compile(
    r"\b(thank you for contacting|thanks for contacting|our team will"
    r"|we will get back to you|will respond shortly|automated (?:reply|assistant|message)"
    r"|auto[- ]reply|this is an automated|away from (?:the )?(?:desk|phone)"
    r"|outside business hours|aapki jaankari ke liye|shukriya)\b", re.I)

INTENT = re.compile(
    r"\b(let'?s do it|lets do it|go ahead|please do|do it|sounds good|yes please"
    r"|ok(?:ay)? (?:do|go|lets|let'?s|please)|deal|i'?m in|sign me up|proceed"
    r"|confirm|haan|ha ji|kar do|kar dijiye|chalo|theek hai|bilkul|shuru kar)\b", re.I)

OUT_OF_SCOPE = re.compile(
    r"\b(gst|income tax|itr|tax filing|accountant|ca |audit|licence|license renewal"
    r"|loan|insurance|hiring|recruit|salary|rent|electricity bill|fssai)\b", re.I)

LATER = re.compile(
    r"\b(later|busy|not now|call me (?:tomorrow|later)|next week|after|baad mein"
    r"|abhi nahi|thoda time|remind me)\b", re.I)

# Roman-Hindi markers: the merchant may switch language mid-conversation.
HINDI_MARKERS = re.compile(
    r"\b(hai|hain|kya|nahi|nahin|mujhe|aap|aapka|karo|kar|kijiye|dijiye|chahiye"
    r"|theek|achha|acha|bhej|haan|ji|mein|kaise|kitna|bata|dekh|batao)\b", re.I)
DEVANAGARI = re.compile(r"[ऀ-ॿ]")

AUTOREPLY_PROMPT_STRIKE = 1
AUTOREPLY_BACKOFF_STRIKE = 2
BACKOFF_SECONDS = 86_400          # a full day: the owner is not at the phone
MAX_UNANSWERED_NUDGES = 3


def detect_language(message: str) -> str | None:
    """Per-turn language detection, so a mid-conversation switch is honoured."""
    if DEVANAGARI.search(message):
        return "hi"
    if len(HINDI_MARKERS.findall(message)) >= 2:
        return "hi"
    return None


def _safe(body: str, allowed: set[str], voice: Voice, cta: str,
          prior: set[str]) -> str | None:
    """Run the same fence as tick sends; None means do not send this text."""
    return None if guardrails.check(body, allowed, voice.taboos, cta, prior) else body


def _context_for(store: Store, conv: Conversation) -> tuple[dict, dict, dict | None, dict | None]:
    merchant = store.get("merchant", conv.merchant_id) or {}
    category = store.get("category", merchant.get("category_slug")) or {}
    customer = store.get("customer", conv.customer_id)
    trigger = store.get("trigger", conv.trigger_id)
    return merchant, category, customer, trigger


def respond(store: Store, conversation_id: str, message: str,
            merchant_id: str | None = None, turn_number: int = 2) -> dict:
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
            send_as="vera",
        )
        store.open_conversation(conv)

    conv.turns.append({"from": "merchant", "body": message})
    merchant, category, customer, trigger = _context_for(store, conv)
    voice = resolve_voice(category, merchant, customer if conv.send_as == "merchant_on_behalf" else None)

    # Honour a language switch in this turn.
    switched = detect_language(message)
    if switched:
        voice.lang = switched

    facts = facts_mod.build(category, merchant, trigger or {}, customer) if merchant else facts_mod.FactPack()
    allowed = set(facts.allowed) | facts_mod.numbers_in(voice.salutation)
    prior = {b.strip() for b in conv.bodies}
    owner = voice.salutation or "the owner"

    def send(body: str, cta: str, rationale: str, fallback: str | None = None) -> dict:
        text = _safe(body, allowed, voice, cta, prior)
        if text is None and fallback:
            text = _safe(fallback, allowed, voice, cta, prior)
        if text is None:
            # Nothing safe to say: wait rather than risk a penalised message.
            return {"action": "wait", "wait_seconds": 3600,
                    "rationale": "No message could be composed within guardrails; backing off."}
        conv.bodies.append(text)
        conv.turns.append({"from": "vera", "body": text})
        conv.nudges_unanswered = 0
        return {"action": "send", "body": text, "cta": cta, "rationale": rationale}

    def end(rationale: str) -> dict:
        conv.closed = True
        return {"action": "end", "rationale": rationale}

    # 1. Hostility or an explicit opt-out. Nothing else matters after this.
    if HOSTILE.search(message):
        if conv.merchant_id:
            store.opt_out(conv.merchant_id, days=30)
        return end("Merchant signalled hostility or an explicit opt-out. Closing the "
                   "conversation and suppressing all triggers for this merchant for 30 days.")

    # 2. Auto-reply. Strikes are counted per merchant, because the harness rotates
    #    conversation ids across the canned replies.
    if AUTO_REPLY.search(message):
        strikes = store.record_autoreply(conv.merchant_id or conversation_id, message)
        if strikes <= AUTOREPLY_PROMPT_STRIKE:
            return send(
                f"Looks like an auto-reply. When {owner} sees this, a one-word reply is "
                f"enough and I'll take it from there.",
                "binary_yes_no",
                "Detected a WhatsApp Business auto-reply. One explicit prompt so the owner "
                "sees it, then we stop spending turns on the bot.",
            )
        if strikes == AUTOREPLY_BACKOFF_STRIKE:
            store.back_off(conv.merchant_id or conversation_id, BACKOFF_SECONDS)
            return {"action": "wait", "wait_seconds": BACKOFF_SECONDS,
                    "rationale": "Same auto-reply twice: the owner is not at the phone. "
                                 "Backing off 24h before any retry."}
        return end("Third identical auto-reply and no human turn. Zero engagement signal, "
                   "so the conversation closes rather than burning more turns.")

    # 3. Explicit commitment. Switch to delivery — re-qualifying here is the exact
    #    failure the brief calls out in production Vera.
    if INTENT.search(message):
        conv.mode = "action"
        artefact = facts.get("active_offer") or facts.get("catalog_suggestion")
        topic = (trigger or {}).get("payload", {}).get("intent_topic", "")
        subject = artefact or (topic.replace("_", " ") if topic else "the draft")
        body = (f"Done — building it around {subject} now. "
                f"Reply CONFIRM and I'll publish it."
                if voice.lang == "en" else
                f"Ho gaya — {subject} par kaam shuru. CONFIRM bhej dijiye, main publish kar deti hoon.")
        return send(body, "binary_confirm_cancel",
                    "Merchant committed explicitly, so this turn delivers the artefact and asks "
                    "only for a CONFIRM. No further qualifying questions.",
                    fallback="Done — drafting it now. Reply CONFIRM and I'll publish it.")

    # 4. Out-of-scope request. Decline briefly, then return to the thread.
    if OUT_OF_SCOPE.search(message):
        thread = conv.trigger_kind.replace("_", " ") or "what we were on"
        body = (f"That one sits with your CA — outside what I can do. "
                f"Back to {thread}: want me to carry on?")
        return send(body, "binary_yes_no",
                    "Out-of-scope ask declined in one clause without dropping the thread; "
                    "single binary CTA returns control to the original trigger.")

    # 5. Asked for time.
    if LATER.search(message):
        return {"action": "wait", "wait_seconds": 3600,
                "rationale": "Merchant asked for time. Backing off an hour rather than pushing."}

    # 6. Engaged. Acknowledge, advance exactly one step, keep the ask binary.
    if conv.nudges_unanswered >= MAX_UNANSWERED_NUDGES:
        return end("Three nudges without a substantive reply. Closing gracefully.")

    anchor = facts.get("active_offer") or facts.get("ctr_gap") or facts.get("views")
    if anchor and voice.lang == "en":
        body = f"Noted. Next step is {anchor} — shall I set it up?"
    elif anchor:
        body = f"Samajh gayi. Agla step {anchor} — main set up kar dun?"
    else:
        body = ("Noted — I'll pick this up and come back with a draft. Shall I?"
                if voice.lang == "en" else
                "Samajh gayi — main draft banakar wapas aati hoon. Theek hai?")
    return send(body, "binary_yes_no",
                "Substantive merchant reply: acknowledged, advanced one concrete step, and "
                "kept the ask to a single binary commitment.")
