"""Assemble, polish, validate. The one path every outbound message takes."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import facts as facts_mod
from . import guardrails, llm, voice as voice_mod
from .strategies import Bundle, for_kind, generic


@dataclass
class Composed:
    """A validated message, ready to hand to the harness."""

    body: str
    cta: str
    send_as: str
    suppression_key: str
    rationale: str
    template_name: str
    template_params: list[str]
    levers: list[str] = field(default_factory=list)
    polished: bool = False


# Lowercased after the salutation ("Dr. Bharat, your calls are -50%"); proper nouns keep their capital.
LOWERCASE_AFTER_SALUTATION = {
    "your", "you", "you're", "you've", "it's", "we", "quick", "good", "reminder",
    "picking", "since", "last", "compliance", "action", "on", "worth", "there's",
}


def _join_salutation(salutation: str, hook: str) -> str:
    first, _, rest = hook.partition(" ")
    if first.lower().strip(",") in LOWERCASE_AFTER_SALUTATION:
        hook = f"{first[0].lower()}{first[1:]} {rest}".rstrip()
    return f"{salutation}, {hook}".strip()


def suppression_key_for(trigger: dict, merchant_id: str, now: str) -> str:
    existing = trigger.get("suppression_key")
    if existing:
        return existing
    return f"{trigger.get('kind', 'generic')}:{merchant_id}:{now[:10]}"


def _template_name(trigger: dict, send_as: str) -> str:
    prefix = "merchant" if send_as == "merchant_on_behalf" else "vera"
    return f"{prefix}_{trigger.get('kind', 'generic')}_v1"


def compose(category: dict, merchant: dict, trigger: dict,
            customer: dict | None = None, now: str | None = None,
            prior_bodies: set[str] | None = None,
            use_llm: bool = True) -> Composed | None:
    """Compose the next message, or None to send nothing — silence beats filler."""
    now = now or datetime.now(timezone.utc).isoformat()
    scope = trigger.get("scope", "merchant")
    customer_facing = scope == "customer" and customer is not None
    send_as = "merchant_on_behalf" if customer_facing else "vera"

    voice = voice_mod.resolve(category, merchant, customer if customer_facing else None)
    facts = facts_mod.build(category, merchant, trigger, customer)
    bundle = Bundle(category=category, merchant=merchant, trigger=trigger,
                    customer=customer, facts=facts, voice=voice)

    draft = for_kind(trigger.get("kind", ""))(bundle)
    if draft is None:
        # The kind's own strategy found nothing to stand on. Try the grounded
        # catch-all before giving up, so a thin payload still yields a specific
        # message when the merchant's own data is rich.
        draft = generic(bundle)
    if draft is None:
        return None

    # Numbers the fixed scaffolding prints (e.g. "Studio11") are legitimate.
    allowed = set(facts.allowed)
    for extra in draft.allow:          # strategies may pass "7:30pm", not just "7"
        allowed |= facts_mod.numbers_in(extra)
    allowed |= facts_mod.numbers_in(voice.salutation)
    allowed |= facts_mod.numbers_in(facts.get("merchant_name"))

    ask = draft.ask_override or voice.ask(draft.cta_kind)
    allowed |= facts_mod.numbers_in(ask)  # our own fixed copy ("5-minute job")

    if customer_facing:
        clinic = facts.get("merchant_name")
        body = f"{voice.greeting} {voice.salutation}, {clinic} here. {draft.hook}".strip()
    else:
        salutation = voice.salutation or facts.get("merchant_name")
        body = _join_salutation(salutation, draft.hook)

    if ask:
        body = f"{body} {ask}".strip()

    taboos = voice.taboos
    problems = guardrails.check(body, allowed, taboos, draft.cta_label, prior_bodies)
    if problems:
        # The deterministic path produced something unsafe: do not send at all.
        # Better a missed tick than a penalised message.
        return None

    polished_body = None
    if use_llm and llm.enabled():
        candidate = llm.polish(body, voice.register)
        reference = body + " " + " ".join(facts.items.values())
        if (candidate
                and not guardrails.check(candidate, allowed, taboos,
                                         draft.cta_label, prior_bodies)
                and not guardrails.unsupported_terms(candidate, reference)):
            polished_body = candidate

    final = polished_body or body
    return Composed(
        body=final,
        cta=draft.cta_label,
        send_as=send_as,
        suppression_key=suppression_key_for(trigger, merchant.get("merchant_id", ""), now),
        rationale=f"{draft.rationale} Levers: {', '.join(draft.levers)}.",
        template_name=_template_name(trigger, send_as),
        template_params=[voice.salutation, draft.hook, ask or ""],
        levers=draft.levers,
        polished=bool(polished_body),
    )
