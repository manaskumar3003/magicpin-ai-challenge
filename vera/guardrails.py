"""The fence every outbound body clears: no URL, no ungrounded number, no jargon, one CTA, no repeats.

Each check maps to a harness penalty (-3 URL, -2 fabrication, -1 jargon, -2 repeat).
"""

from __future__ import annotations

import re

from .facts import numbers_in

URL = re.compile(r"https?://|www\.|\b[a-z0-9][a-z0-9-]*\.(?:com|in|org|net|io|co|gov)\b", re.I)
SNAKE_CASE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")
IDENTIFIER = re.compile(r"\b(?:m|c|trg|d|o|pc)_\d|\b(?:trg|ack)_[a-z0-9]", re.I)
INTERNAL_WORDS = re.compile(
    r"\b(?:suppression[_ ]?key|context|payload|urgency|trigger[_ ]kind|conversation[_ ]id"
    r"|merchant_on_behalf|send_as|cta|rationale|peer_stats|facts? pack)\b", re.I)

# Multi-choice slot offers are explicitly allowed to enumerate options.
MULTI_CTA_OK = {"multi_choice_slot"}

# Capitalised tokens a rewrite may use without them appearing in the draft.
REWRITE_ALLOWED = {
    "confirm", "stop", "yes", "no", "ok", "reply", "vera", "hi", "dr", "whatsapp",
    "google", "ji", "aap", "aapka", "aapke", "main", "kya", "haan",
}
CAPITALISED = re.compile(r"\b[A-Z][A-Za-z0-9&.'-]{2,}\b")


def unsupported_terms(candidate: str, reference: str) -> list[str]:
    """Capitalised terms in `candidate` that `reference` never mentions.

    Used on LLM-reworded bodies only. A rewrite may rephrase freely but must not
    introduce a name, source or acronym of its own — that is the non-numeric half
    of fabrication, which the number check cannot see. Sentence-initial words are
    skipped because ordinary words get capitalised there. A false positive only
    costs us the rewrite, so the check errs strict.
    """
    reference_lower = reference.lower()
    starts = {s.split(" ")[0] for s in sentences(candidate)}
    suspicious = []
    for token in CAPITALISED.findall(candidate):
        if token in starts or token.lower() in REWRITE_ALLOWED:
            continue
        if token.lower() in reference_lower:
            continue
        suspicious.append(token)
    return suspicious


def sentences(body: str) -> list[str]:
    parts = [s.strip() for s in re.split(r"(?<=[.!?])\s+", body.strip()) if s.strip()]
    return parts


def check(body: str, allowed_numbers: set[str], taboos: list[str],
          cta_label: str, prior_bodies: set[str] | None = None) -> list[str]:
    """Return a list of violations. Empty list means the body is safe to send."""
    problems: list[str] = []
    text = (body or "").strip()

    if not text:
        return ["empty_body"]

    if URL.search(text):
        problems.append("url_in_body")

    ungrounded = sorted(numbers_in(text) - allowed_numbers)
    if ungrounded:
        problems.append(f"ungrounded_numbers:{','.join(ungrounded)}")

    lowered = text.lower()
    for taboo in taboos:
        # Category taboos sometimes carry a parenthetical caveat; match the head.
        term = taboo.split("(")[0].strip().lower()
        if term and term in lowered:
            problems.append(f"taboo:{term}")

    if SNAKE_CASE.search(text) or IDENTIFIER.search(text) or INTERNAL_WORDS.search(text):
        problems.append("internal_jargon")

    if cta_label not in MULTI_CTA_OK:
        if text.count("?") > 1:
            problems.append("multiple_ctas")
        # The ask has to land last — a buried CTA is a named anti-pattern.
        parts = sentences(text)
        if "?" in text and parts and "?" not in parts[-1]:
            problems.append("buried_cta")

    if prior_bodies and text in {b.strip() for b in prior_bodies}:
        problems.append("repeated_body")

    return problems
