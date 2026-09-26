"""Category voice and language. Facts stay English, the ask switches; never fake an unwritable language."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Per-vertical register: dentists read clinical-peer, gyms read like a coach.
REGISTER = {
    "dentists": "clinical peer, source-cited, no hype",
    "salons": "warm and practical, stylist-to-owner",
    "restaurants": "operator-to-operator, brisk",
    "gyms": "coach-like, direct, momentum-focused",
    "pharmacies": "precise and trustworthy, compliance-first",
}

# Customer-facing asks go from the merchant's own number, so they say "we", never "I".
ASKS_CUSTOMER = {
    "binary_yes_no": {
        "en": "Shall we book you in?",
        "hi": "Book kar dein?",
    },
    "binary_confirm_cancel": {
        "en": "Reply CONFIRM and we'll keep it, or tell us a better time.",
        "hi": "CONFIRM bhej dijiye, ya behtar time bata dijiye.",
    },
    "no_pressure_hold": {
        "en": "Reply YES and we'll hold a spot for you — no commitment.",
        "hi": "YES bhejiye, hum aapke liye spot hold kar lenge — koi commitment nahi.",
    },
    "open_ended": {
        "en": "Works for you?",
        "hi": "Theek rahega?",
    },
    "none": {"en": "", "hi": ""},
}

ASKS = {
    "binary_yes_no": {
        "en": "Want me to set it up?",
        "hi": "Main set up kar dun?",
    },
    "binary_confirm_cancel": {
        "en": "Reply CONFIRM and I'll run it.",
        "hi": "CONFIRM bhej dijiye, main chala deti hoon.",
    },
    "open_ended": {
        "en": "Worth a look?",
        "hi": "Dekhna chahenge?",
    },
    "draft_offer": {
        "en": "It's a 5-minute job on my side — want me to draft it?",
        "hi": "Mere liye 5 minute ka kaam hai — main draft kar dun?",
    },
    "ask_merchant": {
        "en": "What's been busiest for you this week?",
        "hi": "Is hafte aapke yahan kya sabse zyada chal raha hai?",
    },
    "none": {"en": "", "hi": ""},
}


@dataclass
class Voice:
    """Resolved voice for one composition."""

    slug: str
    tone: str
    register: str
    taboos: list[str] = field(default_factory=list)
    vocab: list[str] = field(default_factory=list)
    lang: str = "en"          # "en" or "hi" — which language the *ask* uses
    salutation: str = ""
    greeting: str = "Hi"
    facing: str = "merchant"  # "merchant" (from Vera) or "customer" (from the merchant)

    @property
    def code_mixed(self) -> bool:
        return self.lang == "hi"

    def ask(self, kind: str) -> str:
        """The closing call-to-action sentence for this CTA shape."""
        table = ASKS_CUSTOMER if self.facing == "customer" else ASKS
        fallback = table["open_ended"]
        return table.get(kind, fallback).get(self.lang, "")


def _wants_hindi(preference: str | None, languages: list[str]) -> bool:
    """Only code-mix when Hindi is genuinely the audience's language."""
    if preference:
        normalised = str(preference).lower()
        if normalised in {"en", "english"}:
            return False
        # "hi", "hi-en mix" -> yes. "ta-en mix", "kn-en mix" -> English, because
        # we cannot write those well and a bad transliteration reads worse.
        return normalised.startswith("hi")
    return "hi" in [str(l).lower() for l in languages or []]


def resolve(category: dict, merchant: dict, customer: dict | None = None) -> Voice:
    """Build the voice for this message: register from category, language from audience."""
    slug = category.get("slug", "")
    category_voice = category.get("voice") or {}
    identity = merchant.get("identity") or {}
    greeting = "Hi"

    if customer:
        c_identity = customer.get("identity")
        c_identity = c_identity if isinstance(c_identity, dict) else {}
        preference = c_identity.get("language_pref")
        languages: list[str] = []
        name = str(c_identity.get("name") or "")
        # Names may carry a parenthetical ("Karthik (parent: Sumitra)") — greet the person.
        salutation = re.sub(r"\s*\(.*?\)", "", name).strip()
        # Seniors get the respectful form: "Namaste Sharma ji".
        age_band = str(c_identity.get("age_band") or "")
        if c_identity.get("senior_citizen") or age_band.startswith(("60", "65", "70", "75")):
            surname = re.sub(r"^(mr|mrs|ms|dr)\.?\s+", "", salutation, flags=re.I)
            salutation, greeting = f"{surname} ji", "Namaste"
    else:
        preference = None
        languages = identity.get("languages") or []
        owner = identity.get("owner_first_name") or ""
        # Dentists get the honorific — the rubric calls it out explicitly.
        salutation = f"Dr. {owner}" if slug == "dentists" and owner else owner

    return Voice(
        slug=slug,
        tone=category_voice.get("tone", ""),
        register=REGISTER.get(slug, "peer, practical"),
        taboos=[str(t) for t in category_voice.get("vocab_taboo") or []],
        vocab=[str(v) for v in category_voice.get("vocab_allowed") or []],
        lang="hi" if _wants_hindi(preference, languages) else "en",
        salutation=salutation,
        greeting=greeting,
        facing="customer" if customer else "merchant",
    )
