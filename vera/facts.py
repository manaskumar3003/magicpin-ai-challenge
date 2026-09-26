"""Fact extraction: the only source of claims, and the number whitelist guardrails check against."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


def numbers_in(text: str) -> set[str]:
    return set(NUMBER.findall(text or ""))


def pct(value: float, digits: int = 1) -> str:
    """0.021 -> '2.1%'. Whole numbers lose the decimal: 0.3 -> '30%'."""
    scaled = value * 100
    if abs(scaled - round(scaled)) < 0.05:
        return f"{round(scaled):d}%"
    return f"{scaled:.{digits}f}%"


def signed_pct(value: float) -> str:
    """-0.5 -> '-50%', 0.18 -> '+18%'."""
    body = pct(abs(value))
    return f"{'+' if value >= 0 else '-'}{body}"


def human_date(iso: str | None) -> str:
    """'2026-05-12' -> '12 May 2026'. Keeps the same digits, so grounding holds."""
    if not iso or len(str(iso)) < 10:
        return str(iso or "")
    try:
        year, month, day = int(iso[0:4]), int(iso[5:7]), int(iso[8:10])
        names = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
                 "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
        return f"{day} {names[month - 1]} {year}"
    except (ValueError, IndexError):
        return str(iso)


def money(value: Any) -> str:
    try:
        amount = int(float(str(value).replace(",", "").replace("₹", "")))
    except (TypeError, ValueError):
        return str(value)
    return f"₹{amount:,}"


@dataclass
class FactPack:
    """Rendered facts plus the numeric tokens they license."""

    items: dict[str, str] = field(default_factory=dict)
    allowed: set[str] = field(default_factory=set)

    def add(self, key: str, text: str | None) -> None:
        if text:
            self.items[key] = text
            self.allow(text)

    def allow(self, text: str) -> None:
        """License every number in `text` without storing it as a quotable fact."""
        self.allowed |= numbers_in(text)

    def get(self, key: str, default: str = "") -> str:
        return self.items.get(key, default)

    def has(self, *keys: str) -> bool:
        return all(k in self.items for k in keys)

    def lines(self) -> list[str]:
        return [f"{k}: {v}" for k, v in self.items.items()]


def digest_item(category: dict, item_id: str | None) -> dict[str, Any] | None:
    """Resolve a digest id from a trigger payload against the live category."""
    if not item_id:
        return None
    for item in category.get("digest") or []:
        if item.get("id") == item_id:
            return item
    return None


def active_offers(merchant: dict) -> list[dict]:
    return [o for o in merchant.get("offers") or [] if o.get("status") == "active"]


def _signal_note(signal: str) -> tuple[str, str] | None:
    """Turn a raw signal token into readable copy. 'stale_posts:22d' -> 22 days."""
    name, _, detail = signal.partition(":")
    readable = {
        "stale_posts": "last Google post was {d} ago",
        "ctr_below_peer_median": "click-through is below the local peer median",
        "dormant": "no merchant reply recently",
        "high_risk_adult_cohort": "sizeable high-risk adult cohort",
        "engaged_in_last_48h": "replied to Vera in the last 48h",
    }.get(name)
    if not readable:
        return None
    if "{d}" in readable:
        days = detail.rstrip("d")
        if not days.isdigit():
            return None
        readable = readable.format(d=f"{days} days")
    return name, readable


def build(category: dict, merchant: dict, trigger: dict,
          customer: dict | None = None) -> FactPack:
    """Flatten the four contexts into quotable, number-licensed facts."""
    facts = FactPack()
    identity = merchant.get("identity") or {}
    performance = merchant.get("performance") or {}
    peers = category.get("peer_stats") or {}
    payload = trigger.get("payload") or {}

    # --- identity -----------------------------------------------------------
    facts.add("merchant_name", identity.get("name"))
    facts.add("owner_first_name", identity.get("owner_first_name"))
    facts.add("locality", identity.get("locality"))
    facts.add("city", identity.get("city"))
    facts.add("category", category.get("display_name") or category.get("slug"))
    if identity.get("verified") is False:
        facts.add("gbp_unverified", "Google listing is not yet verified")

    # --- performance, and how it reads against peers ------------------------
    window = performance.get("window_days")
    if performance.get("views") is not None:
        facts.add("views", f"{performance['views']:,} profile views in {window}d")
    if performance.get("calls") is not None:
        facts.add("calls", f"{performance['calls']} calls in {window}d")
    if performance.get("directions") is not None:
        facts.add("directions", f"{performance['directions']} direction requests in {window}d")
    if performance.get("leads") is not None:
        facts.add("leads", f"{performance['leads']} leads in {window}d")
    if performance.get("ctr") is not None:
        facts.add("ctr", pct(performance["ctr"]))
        if peers.get("avg_ctr"):
            gap = peers["avg_ctr"] - performance["ctr"]
            facts.add("peer_ctr", pct(peers["avg_ctr"]))
            if gap > 0:
                facts.add("ctr_gap", f"{pct(gap)} below the {pct(peers['avg_ctr'])} peer median")
    for metric, delta in (performance.get("delta_7d") or {}).items():
        facts.add(f"delta_{metric}", signed_pct(delta))

    if peers.get("avg_rating"):
        facts.add("peer_rating", str(peers["avg_rating"]))
    if peers.get("avg_reviews"):
        facts.add("peer_reviews", f"{peers['avg_reviews']} reviews")
    if peers.get("scope"):
        facts.add("peer_scope", str(peers["scope"]).replace("_", " "))

    # --- offers -------------------------------------------------------------
    live = active_offers(merchant)
    if live:
        facts.add("active_offer", live[0]["title"])
        facts.add("active_offer_count", str(len(live)))
    expired = [o for o in merchant.get("offers") or [] if o.get("status") == "expired"]
    if expired:
        facts.add("expired_offer", expired[0]["title"])
    catalog = category.get("offer_catalog") or []
    live_titles = {o["title"] for o in live}
    unused = [o["title"] for o in catalog if o.get("title") not in live_titles]
    if unused:
        facts.add("catalog_suggestion", unused[0])

    # --- audience -----------------------------------------------------------
    aggregate = merchant.get("customer_aggregate") or {}
    if aggregate.get("total_unique_ytd"):
        facts.add("customers_ytd", f"{aggregate['total_unique_ytd']} unique customers YTD")
    if aggregate.get("lapsed_180d_plus"):
        facts.add("lapsed", f"{aggregate['lapsed_180d_plus']} lapsed past 180 days")
    if aggregate.get("retention_6mo_pct") is not None:
        facts.add("retention", f"{pct(aggregate['retention_6mo_pct'])} 6-month retention")
    for key, value in aggregate.items():
        if key.endswith("_count") and isinstance(value, int):
            facts.add(key, f"{value} {key[:-6].replace('_', ' ')}")

    # --- subscription -------------------------------------------------------
    subscription = merchant.get("subscription") or {}
    if subscription.get("days_remaining") is not None:
        facts.add("days_remaining", f"{subscription['days_remaining']} days")
    facts.add("plan", subscription.get("plan"))
    facts.add("subscription_status", subscription.get("status"))

    # --- signals and review themes -----------------------------------------
    for signal in merchant.get("signals") or []:
        note = _signal_note(signal)
        if note:
            facts.add(f"signal_{note[0]}", note[1])
    for theme in merchant.get("review_themes") or []:
        label = str(theme.get("theme", "")).replace("_", " ")
        if theme.get("occurrences_30d"):
            facts.add(f"review_{theme['theme']}",
                      f"{theme['occurrences_30d']} reviews in 30d mention {label}")
        if theme.get("common_quote"):
            facts.add(f"quote_{theme['theme']}", theme["common_quote"])

    # --- last thing we said to them ----------------------------------------
    history = merchant.get("conversation_history") or []
    if history:
        last = history[-1]
        facts.add("last_turn_from", str(last.get("from")))
        facts.add("last_turn_body", str(last.get("body"))[:160])
        facts.add("last_turn_engagement", str(last.get("engagement")))

    # --- category knowledge -------------------------------------------------
    for beat in category.get("seasonal_beats") or []:
        facts.add(f"season_{beat.get('month_range')}", beat.get("note"))
    trends = category.get("trend_signals") or []
    if trends:
        top = trends[0]
        facts.add("trend", f"\"{top.get('query')}\" searches {signed_pct(top.get('delta_yoy', 0))} YoY")

    # --- the digest item this trigger points at ----------------------------
    item = (digest_item(category, payload.get("top_item_id"))
            or digest_item(category, payload.get("digest_item_id"))
            or digest_item(category, payload.get("alert_id")))
    if item:
        facts.add("digest_title", item.get("title"))
        facts.add("digest_source", item.get("source"))
        facts.add("digest_summary", str(item.get("summary", ""))[:240])
        if item.get("trial_n"):
            facts.add("digest_trial_n", f"{item['trial_n']:,}-patient trial")
        if item.get("patient_segment"):
            facts.add("digest_segment", str(item["patient_segment"]).replace("_", " "))
        if item.get("deadline") or item.get("effective_date"):
            facts.add("digest_deadline", human_date(str(item.get("deadline") or item.get("effective_date"))))

    # --- the trigger's own payload -----------------------------------------
    for key, value in payload.items():
        if value is None or key in {"placeholder", "top_item_id", "digest_item_id", "alert_id"}:
            continue
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            rendered = signed_pct(value) if "pct" in key and abs(value) <= 1 else f"{value:,}" if isinstance(value, int) else str(value)
            facts.add(f"trg_{key}", rendered)
        elif isinstance(value, str):
            looks_dated = key.endswith(("_date", "_iso", "_at")) or key == "date"
            facts.add(f"trg_{key}", human_date(value) if looks_dated else value)
        elif isinstance(value, list) and value and isinstance(value[0], str):
            facts.add(f"trg_{key}", ", ".join(value[:4]).replace("_", " "))
        elif isinstance(value, list) and value and isinstance(value[0], dict):
            labels = [v.get("label") for v in value if v.get("label")]
            if labels:
                facts.add(f"trg_{key}", " or ".join(labels[:2]))

    # --- the customer, when this send is on the merchant's behalf -----------
    if customer:
        c_identity = customer.get("identity") or {}
        relationship = customer.get("relationship") or {}
        facts.add("customer_name", c_identity.get("name"))
        facts.add("customer_language", c_identity.get("language_pref"))
        facts.add("customer_state", str(customer.get("state", "")).replace("_", " "))
        if relationship.get("last_visit"):
            facts.add("last_visit", human_date(relationship["last_visit"]))
        if relationship.get("visits_total"):
            facts.add("visits_total", f"{relationship['visits_total']} visits")
        received = relationship.get("services_received") or []
        if received:
            facts.add("usual_service", str(received[-1]).replace("_", " "))
        preferences = customer.get("preferences") or {}
        if preferences.get("preferred_slots"):
            facts.add("preferred_slots", str(preferences["preferred_slots"]).replace("_", " "))

    return facts
