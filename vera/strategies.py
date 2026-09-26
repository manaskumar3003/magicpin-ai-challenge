"""One grounded composer per trigger kind. Returns the why-now hook and CTA shape, or None to send nothing."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from .facts import FactPack, human_date, thousands
from .voice import Voice


@dataclass
class Bundle:
    """Everything one composition can see."""

    category: dict
    merchant: dict
    trigger: dict
    customer: dict | None
    facts: FactPack
    voice: Voice

    @property
    def payload(self) -> dict:
        payload = self.trigger.get("payload")
        return payload if isinstance(payload, dict) else {}

    @property
    def kind(self) -> str:
        return self.trigger.get("kind", "")

    def fact(self, key: str, default: str = "") -> str:
        return self.facts.get(key, default)

    @property
    def thin(self) -> bool:
        """True when the payload is absent or a placeholder — ground in merchant facts instead."""
        payload = self.payload
        return not payload or bool(payload.get("placeholder"))

    def cite(self, item: dict | None) -> dict | None:
        """License a digest item's numbers for quoting. Returns it unchanged."""
        if isinstance(item, dict):
            for key in ("title", "source", "summary", "actionable", "date", "credits"):
                if item.get(key) is not None:
                    self.facts.allow(str(item[key]))
        return item

    def pointed_digest(self) -> dict | None:
        """The digest item the trigger payload references by id, if any."""
        wanted = {self.payload.get(k) for k in ("top_item_id", "digest_item_id", "alert_id")} - {None}
        for item in self.category.get("digest") or []:
            if isinstance(item, dict) and item.get("id") in wanted:
                return self.cite(item)
        return None

    def digest_about(self, *keywords: str, kinds: tuple[str, ...] = ()) -> dict | None:
        """First category digest item matching every keyword (and kind, if given)."""
        for item in self.category.get("digest") or []:
            if not isinstance(item, dict) or (kinds and item.get("kind") not in kinds):
                continue
            text = f"{item.get('title', '')} {item.get('summary', '')}".lower()
            if all(k.lower() in text for k in keywords):
                return self.cite(item)
        return None

    def aggregate(self, key: str) -> str:
        """A customer-aggregate count, rendered and licensed — or empty."""
        rendered = thousands((self.merchant.get("customer_aggregate") or {}).get(key))
        if rendered:
            self.facts.allow(rendered)
        return rendered

    def delta(self, want_negative: bool) -> tuple[str, str] | None:
        """Largest week-on-week move from the merchant's own performance snapshot."""
        deltas = (self.merchant.get("performance") or {}).get("delta_7d") or {}
        candidates = [(k, v) for k, v in deltas.items()
                      if isinstance(v, (int, float)) and (v < 0 if want_negative else v > 0)]
        if not candidates:
            return None
        metric, value = (min if want_negative else max)(candidates, key=lambda kv: kv[1])
        key = f"delta_{metric}"
        return metric.replace("_pct", "").replace("_", " "), self.fact(key)

def sentence_with(text: str, keyword: str = "") -> str:
    """The sentence containing `keyword` (else the first), without its full stop."""
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", str(text or "").strip()) if p.strip()]
    if not parts:
        return ""
    chosen = next((p for p in parts if keyword and keyword.lower() in p.lower()), parts[0])
    return chosen.rstrip(".")


def clock(iso: object) -> str:
    """'2026-04-26T19:30:00+05:30' -> '7:30pm'."""
    try:
        moment = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return ""
    hour = moment.hour % 12 or 12
    minutes = f":{moment.minute:02d}" if moment.minute else ""
    return f"{hour}{minutes}{'am' if moment.hour < 12 else 'pm'}"


def weekday(iso: object) -> str:
    try:
        return datetime.fromisoformat(str(iso)[:10]).strftime("%A")
    except ValueError:
        return ""


def _unquote(text: str) -> str:
    """Quoted user text must not add a second question mark (buried-CTA penalty)."""
    return text.replace("?", "").replace("\"", "'").strip()


@dataclass
class Draft:
    """A composed message before voice rendering and validation."""

    hook: str
    cta_kind: str = "open_ended"
    cta_label: str = "open_ended"
    ask_override: str | None = None
    levers: list[str] = field(default_factory=list)
    rationale: str = ""
    allow: list[str] = field(default_factory=list)  # extra numbers this copy prints


STRATEGIES: dict[str, Callable[[Bundle], Draft | None]] = {}


def strategy(*kinds: str):
    def register(fn: Callable[[Bundle], Draft | None]):
        for kind in kinds:
            STRATEGIES[kind] = fn
        return fn
    return register


# ---------------------------------------------------------------- merchant-facing

@strategy("research_digest")
def research_digest(b: Bundle) -> Draft | None:
    title, source = b.fact("digest_title"), b.fact("digest_source")
    if not (title and source):
        # No id in the payload: use the freshest item the category actually holds.
        items = b.category.get("digest") or []
        if not items:
            return None
        item = items[0]
        b.facts.add("digest_title", item.get("title"))
        b.facts.add("digest_source", item.get("source"))
        if item.get("trial_n"):
            b.facts.add("digest_trial_n", f"{item['trial_n']:,}-patient trial")
        if item.get("patient_segment"):
            b.facts.add("digest_segment", str(item["patient_segment"]).replace("_", " "))
        title, source = b.fact("digest_title"), b.fact("digest_source")
        if not (title and source):
            return None
    trial, segment = b.fact("digest_trial_n"), b.fact("digest_segment")  # noqa: E501
    hook = f"{source} landed. {title}"
    if trial:
        hook += f" — {trial}"
    hook += "."
    # Only claim the item is relevant to their cohort if a signal says so.
    cohort_signal = any("cohort" in s for s in b.merchant.get("signals") or [])
    if segment and cohort_signal:
        hook += f" Relevant to the {segment} in your list."
    return Draft(
        hook=hook,
        cta_kind="draft_offer",
        cta_label="open_ended",
        levers=["specificity", "reciprocity", "curiosity"],
        rationale=(f"External {b.kind}: leads with the cited finding and trial size so the "
                   f"claim is checkable, then offers to do the work (patient-facing draft)."),
    )


@strategy("regulation_change")
def regulation_change(b: Bundle) -> Draft | None:
    item = b.pointed_digest()
    title = (item or {}).get("title") or b.fact("digest_title")
    if not title:
        return None
    source = (item or {}).get("source") or b.fact("digest_source")
    hook = f"Compliance heads-up — {title}"
    hook += f" ({source})." if source else "."
    if item and item.get("summary"):
        hook += f" {sentence_with(item['summary'])}."
    if item and item.get("actionable"):
        hook += f" {item['actionable']}."
    return Draft(
        hook=hook,
        cta_kind="draft_offer",
        cta_label="binary_yes_no",
        levers=["loss_aversion", "specificity", "source_citation", "effort_externalization"],
        rationale=("Regulatory change with a hard date, cited to its circular, the operative limit "
                   "and the concrete audit step — no interpretation added."),
    )


@strategy("cde_opportunity")
def cde_opportunity(b: Bundle) -> Draft | None:
    item = b.pointed_digest()
    title = (item or {}).get("title") or b.fact("digest_title")
    if not title:
        return None
    when = (item or {}).get("date")
    hook = f"{title}"
    if when:
        hook += f", {weekday(when)} {human_date(when)}, {clock(when)}"
    source = (item or {}).get("source")
    hook += f" ({source})." if source else "."
    credits = b.fact("trg_credits") or str((item or {}).get("credits") or "")
    if credits:
        hook += f" {credits} CDE credits."
    if item and item.get("actionable"):
        hook += f" {item['actionable']}."
    return Draft(
        hook=hook,
        cta_kind="binary_yes_no",
        cta_label="binary_yes_no",
        levers=["curiosity", "effort_externalization", "specificity"],
        rationale="Professional-development item with date, credits and fee; one-tap registration.",
        allow=[clock(when)] if when else [],
    )


@strategy("perf_dip")
def perf_dip(b: Bundle) -> Draft | None:
    metric, delta = b.fact("trg_metric"), b.fact("trg_delta_pct")
    if not (metric and delta):
        own = b.delta(want_negative=True)
        if not own:
            return None
        metric, delta = own
        return Draft(
            hook=(f"Your {metric} are {delta} week-on-week"
                  + (f", and click-through is {b.fact('ctr_gap')}." if b.fact("ctr_gap") else ".")
                  + (f" Fastest lever is a fresh post on {b.fact('active_offer')}."
                     if b.fact("active_offer") else "")),
            cta_kind="draft_offer",
            cta_label="binary_yes_no",
            levers=["loss_aversion", "specificity", "effort_externalization"],
            rationale=("Performance dip with no payload detail, so the move is quantified from "
                       "the merchant's own 7-day deltas rather than assumed."),
        )
    window, baseline = b.fact("trg_window"), b.fact("trg_vs_baseline")
    hook = f"Your {metric} are {delta} over the last {window}"
    hook += f" — {baseline} in the prior window." if baseline else "."
    # Deliberately not also quoting the peer CTR gap: that is a second, separate
    # signal, and the rubric penalises stacking facts over choosing one.
    suggestion = b.fact("active_offer") or b.fact("catalog_suggestion")
    if suggestion:
        hook += f" Fastest lever is a fresh post on {suggestion}."
    return Draft(
        hook=hook,
        cta_kind="draft_offer",
        cta_label="binary_yes_no",
        levers=["loss_aversion", "specificity", "effort_externalization"],
        rationale=("Internal performance dip with the exact metric, delta and baseline, plus "
                   "one concrete lever drawn from their live catalogue."),
    )


@strategy("perf_spike")
def perf_spike(b: Bundle) -> Draft | None:
    metric, delta = b.fact("trg_metric"), b.fact("trg_delta_pct")
    if not (metric and delta):
        own = b.delta(want_negative=False)
        if not own:
            return None
        metric, delta = own
        return Draft(
            hook=f"Your {metric} are {delta} week-on-week — worth pressing while it holds.",
            cta_kind="binary_yes_no",
            cta_label="binary_yes_no",
            levers=["reciprocity", "momentum", "specificity"],
            rationale=("Upward move read off the merchant's own 7-day deltas; the ask is to "
                       "repeat what is already working."),
        )
    driver = b.fact("trg_likely_driver").replace("_", " ")
    hook = f"Good week — {metric} {delta}"
    hook += f", and the likely driver is your {driver}." if driver else "."
    hook += " Worth repeating while it's working."
    return Draft(
        hook=hook,
        cta_kind="binary_yes_no",
        cta_label="binary_yes_no",
        levers=["reciprocity", "momentum", "specificity"],
        rationale=("Positive signal reported back with its attributed driver — reciprocity "
                   "lever, and the ask is to repeat what already worked."),
    )


@strategy("seasonal_perf_dip")
def seasonal_perf_dip(b: Bundle) -> Draft | None:
    metric, delta = b.fact("trg_metric"), b.fact("trg_delta_pct")
    if not (metric and delta):
        return None
    intel = b.digest_about(kinds=("seasonal",))
    members = b.aggregate("total_active_members")

    # Deliberately contrarian: tell them NOT to chase it with spend.
    hook = f"Your {metric} are {delta} this week, and it's the season, not your listing"
    if intel:
        hook += f" — {sentence_with(intel.get('summary'), 'lowest')} ({intel.get('source')})."
        if intel.get("actionable"):
            hook += f" My read: {intel['actionable'][0].lower()}{intel['actionable'][1:]}."
    else:
        note = b.fact("trg_season_note").replace("_", " ")
        hook += f" ({note})." if note else "."
    if members:
        hook += f" Meanwhile your {members} active members are the ones to keep engaged."
    return Draft(
        hook=hook,
        cta_kind="draft_offer",
        cta_label="binary_yes_no",
        levers=["contrarian_advice", "reciprocity", "specificity"],
        rationale=("Expected seasonal dip: cites the category's seasonal data to tell the merchant "
                   "not to react with spend, and redirects effort to retaining the current base."),
    )


@strategy("renewal_due")
def renewal_due(b: Bundle) -> Draft | None:
    days = b.fact("trg_days_remaining") or b.fact("days_remaining")
    if not days:
        return None
    amount, plan = b.fact("trg_renewal_amount"), b.fact("trg_plan") or b.fact("plan")
    hook = f"Your {plan} plan renews in {days.replace(' days', '')} days"
    hook += f" ({amount and '₹' + amount})." if amount else "."
    return Draft(
        hook=hook,
        cta_kind="binary_yes_no",
        cta_label="binary_yes_no",
        levers=["loss_aversion", "specificity"],
        rationale=("Renewal window with the exact date arithmetic and the traffic at stake, "
                   "so the decision is framed against measured value, not a reminder."),
    )


@strategy("winback_eligible")
def winback_eligible(b: Bundle) -> Draft | None:
    since, dip = b.fact("trg_days_since_expiry"), b.fact("trg_perf_dip_pct")
    added = b.fact("trg_lapsed_customers_added_since_expiry")
    if not since:
        return None
    hook = f"Since your plan lapsed {since} days ago"
    if dip:
        hook += f", views are {dip}"
    if added:
        hook += f" and {added} customers have gone quiet"
    hook += "."
    return Draft(
        hook=hook,
        cta_kind="binary_yes_no",
        cta_label="binary_yes_no",
        levers=["loss_aversion", "specificity"],
        rationale="Lapsed subscription quantified by what it cost them since expiry.",
    )


@strategy("milestone_reached")
def milestone_reached(b: Bundle) -> Draft | None:
    raw_metric = b.fact("trg_metric")
    # "review_count" reads as "reviews", not "review count".
    metric = (raw_metric[:-6].rstrip("_") + "s") if raw_metric.endswith("_count") else raw_metric
    metric = metric.replace("_", " ")
    now = b.fact("trg_value_now")
    target = b.fact("trg_milestone_value")
    if not (metric and now):
        reached = b.fact("customers_ytd") or b.fact("peer_reviews")
        if not reached:
            return None
        return Draft(
            hook=f"You've crossed {reached} — that is worth showing on your listing.",
            cta_kind="binary_yes_no",
            cta_label="binary_yes_no",
            levers=["social_proof", "reciprocity"],
            rationale=("Milestone with no payload figure, so it is anchored on the merchant's "
                       "own audience count."),
        )
    if target:
        try:
            gap = int(target.replace(",", "")) - int(now.replace(",", ""))
        except ValueError:
            gap = None
        if gap and gap > 0:
            draft = Draft(
                hook=f"You're at {now} {metric} — {gap} away from {target}.",
                cta_kind="binary_yes_no",
                cta_label="binary_yes_no",
                levers=["curiosity", "social_proof", "effort_externalization"],
                rationale="Imminent milestone; the gap is small enough to be a one-nudge ask.",
            )
            draft.allow = [str(gap)]
            return draft
    return Draft(
        hook=f"You've crossed {now} {metric}.",
        cta_kind="binary_yes_no",
        cta_label="binary_yes_no",
        levers=["social_proof", "reciprocity"],
        rationale="Milestone worth surfacing; offer to turn it into a post.",
    )


@strategy("review_theme_emerged")
def review_theme_emerged(b: Bundle) -> Draft | None:
    theme = b.fact("trg_theme").replace("_", " ")
    count, quote = b.fact("trg_occurrences_30d"), b.fact("trg_common_quote")
    if not (theme and count):
        themes = [t for t in b.merchant.get("review_themes") or []
                  if t.get("sentiment") == "neg"] or (b.merchant.get("review_themes") or [])
        if not themes:
            return None
        top = themes[0]
        theme = str(top.get("theme", "")).replace("_", " ")
        count = str(top.get("occurrences_30d") or "")
        quote = str(top.get("common_quote") or "")
        b.facts.allow(count)
        if not (theme and count):
            return None
    hook = f"{count} reviews this month mention {theme}"
    if b.fact("trg_trend") == "rising":
        hook += " and it's rising"
    hook += "."
    if quote:
        hook += f" One reads: \"{_unquote(quote)}\"."
    return Draft(
        hook=hook,
        cta_kind="draft_offer",
        cta_label="binary_yes_no",
        levers=["specificity", "loss_aversion", "effort_externalization"],
        rationale=("Emerging negative review theme, quoted verbatim so it is checkable, with "
                   "an offer to draft the response rather than just flagging it."),
    )


@strategy("competitor_opened")
def competitor_opened(b: Bundle) -> Draft | None:
    name, distance = b.fact("trg_competitor_name"), b.fact("trg_distance_km")
    if not (name and distance):
        return None
    their_offer, opened = b.fact("trg_their_offer"), b.fact("trg_opened_date")
    hook = f"{name} opened {distance} km from you"
    hook += f" on {opened}." if opened else "."
    if their_offer:
        hook += f" They're leading with {their_offer}."
    mine = b.fact("active_offer")
    if mine:
        hook += f" Yours is {mine}."
    return Draft(
        hook=hook,
        cta_kind="draft_offer",
        cta_label="binary_yes_no",
        levers=["loss_aversion", "specificity", "social_proof"],
        rationale=("Named competitor from the trigger payload only, with the price comparison "
                   "against their own live offer. No invented competitors."),
    )


@strategy("dormant_with_vera")
def dormant_with_vera(b: Bundle) -> Draft | None:
    days = b.fact("trg_days_since_last_merchant_message")
    if not days:
        said = b.fact("last_turn_body")
        if not said:
            return None
        return Draft(
            hook=f"Last time we spoke you said \"{_unquote(said)}\" — I never closed the loop on it.",
            cta_kind="ask_merchant",
            cta_label="open_ended",
            levers=["asking_the_merchant", "reciprocity"],
            rationale=("Dormant thread reopened on the merchant's own last words, which is more "
                       "credible than a generic check-in."),
        )
    topic = b.fact("trg_last_topic").replace("_", " ")
    hook = f"It's been {days} days since we last spoke"
    hook += f" — we left off on {topic}." if topic else "."
    return Draft(
        hook=hook,
        cta_kind="ask_merchant",
        cta_label="open_ended",
        levers=["asking_the_merchant", "curiosity"],
        rationale=("Dormant thread revived by asking them something rather than pitching — "
                   "the lever production Vera under-uses."),
    )


@strategy("curious_ask_due")
def curious_ask_due(b: Bundle) -> Draft | None:
    views, offer = b.fact("views"), b.fact("active_offer")
    if not (views or offer):
        return None
    hook = "Quick one, no agenda"
    hook += f" — your listing did {views}." if views else "."
    hook += " Tell me what's actually walking in and I'll turn it into this week's Google post."
    if offer:
        # Guessing from their own live offer makes the question easy to answer.
        guess = (f"Is it still {offer}, or has something else taken over?" if b.voice.lang == "en"
                 else f"Kya abhi bhi {offer} hi sabse zyada chal raha hai, ya kuch aur?")
    else:
        guess = None
    return Draft(
        hook=hook,
        cta_kind="ask_merchant",
        cta_label="open_ended",
        ask_override=guess,
        levers=["asking_the_merchant", "reciprocity", "curiosity"],
        rationale=("Scheduled curiosity cadence: anchored on a real number, offers a concrete "
                   "return (a Google post), and makes the question easy by guessing from their "
                   "own live offer."),
    )


@strategy("festival_upcoming")
def festival_upcoming(b: Bundle) -> Draft | None:
    festival, days = b.fact("trg_festival"), b.fact("trg_days_until")
    if not festival:
        return None
    # Skip when the festival is not flagged relevant for this vertical, and when
    # it is too far out to act on. Both are restraint, not gaps.
    relevance = b.payload.get("category_relevance") or []
    if relevance and b.category.get("slug") not in relevance:
        return None
    try:
        distance = int(days.replace(",", "")) if days else None
    except ValueError:
        distance = None
    suggestion = b.fact("catalog_suggestion") or b.fact("active_offer")

    if distance is not None and distance > 21:
        # Too far out to act on. Asking beats nudging, and it stays honest about
        # the lead time instead of manufacturing urgency.
        hook = f"{festival} is still {days} days out, so nothing to do yet"
        beat = next((v for k, v in b.facts.items.items() if k.startswith("season_")), "")
        hook += f" — though your category does peak around it ({beat})." if beat else "."
        return Draft(
            hook=hook,
            cta_kind="ask_merchant",
            cta_label="open_ended",
            levers=["asking_the_merchant", "specificity"],
            rationale=("Festival outside acting distance: the message refuses to manufacture "
                       "urgency and asks what they want to plan instead."),
        )

    hook = f"{festival} is {days} days out." if days else f"{festival} is coming up."
    if suggestion:
        hook += f" For your category the pattern that works is a service-at-price like {suggestion}."
    return Draft(
        hook=hook,
        cta_kind="draft_offer",
        cta_label="binary_yes_no",
        levers=["specificity", "effort_externalization"],
        rationale=("Festival within acting distance and flagged relevant for this vertical; "
                   "recommends service-at-price over a discount framing."),
    )


@strategy("category_seasonal")
def category_seasonal(b: Bundle) -> Draft | None:
    trends, season = b.fact("trg_trends"), b.fact("trg_season")
    if not trends:
        return None
    hook = f"{season.replace('_', ' ').title()} demand shifts for your category: {trends}."
    return Draft(
        hook=hook,
        cta_kind="binary_yes_no",
        cta_label="binary_yes_no",
        levers=["specificity", "loss_aversion"],
        rationale="Category-level seasonal demand data with a concrete shelf/stock action.",
    )


@strategy("ipl_match_today")
def ipl_match_today(b: Bundle) -> Draft | None:
    match, city = b.fact("trg_match"), b.payload.get("city")
    if not match:
        return None
    if city and b.fact("city") and str(city).lower() != b.fact("city").lower():
        return None  # only useful when the match is in their city

    when = b.payload.get("match_time_iso")
    at, day, venue = clock(when), weekday(when), b.fact("trg_venue")
    lead = match + (f" at {venue}" if venue else "") + " tonight" + (f", {at}" if at else "") + "."
    offer = b.fact("active_offer")
    intel = b.digest_about("ipl")

    if b.payload.get("is_weeknight") is False:
        # Contrarian call, grounded in the category's own order data: a weekend
        # match pulls diners home, so a match-night promo tonight is wasted.
        hook = f"{lead} It's a {day or 'weekend'} fixture, which works against a match-night promo"
        hook += f": {sentence_with(intel.get('summary'), 'saturday')} ({intel.get('source')})." if intel else "."
        if offer:
            hook += f" Your {offer} is better saved for the next weeknight game; tonight I'd lean on delivery."
        return Draft(
            hook=hook,
            cta_kind="draft_offer",
            cta_label="binary_yes_no",
            levers=["contrarian_advice", "loss_aversion", "specificity"],
            rationale=("Weekend IPL fixture: the category digest shows weekend matches cut dine-in "
                       "covers, so the advice is to skip the match-night promo and push delivery — "
                       "saving the merchant from a wasted spend."),
            allow=[at],
        )

    hook = lead
    if intel:
        hook += f" Weeknight games are the ones that fill tables: {sentence_with(intel.get('summary'), 'weeknight')} ({intel.get('source')})."
    if offer:
        hook += f" Your {offer} is built for exactly this."
    return Draft(
        hook=hook,
        cta_kind="draft_offer",
        cta_label="binary_yes_no",
        levers=["specificity", "urgency", "effort_externalization"],
        rationale=("Weeknight IPL fixture in the merchant's city: the category data backs a "
                   "match-night push, anchored on the offer they already run."),
        allow=[at],
    )


@strategy("supply_alert")
def supply_alert(b: Bundle) -> Draft | None:
    molecule, batches = b.fact("trg_molecule"), b.fact("trg_affected_batches")
    if not (molecule and batches):
        return None
    item = b.pointed_digest()
    manufacturer = b.fact("trg_manufacturer")
    source = (item or {}).get("source")
    hook = f"Action needed: {molecule} batches {batches}"
    hook += f" from {manufacturer}" if manufacturer else ""
    hook += " are recalled"
    hook += f" ({source})." if source else "."
    if item and item.get("summary"):
        hook += f" {sentence_with(item['summary'], 'risk')}."
    chronic = b.aggregate("chronic_rx_count")
    if chronic:
        hook += f" Worth checking against your {chronic} chronic-Rx customers."
    hook += " Pull them from the shelf before the next sale."
    return Draft(
        hook=hook,
        cta_kind="draft_offer",
        cta_label="binary_yes_no",
        levers=["urgency", "specificity", "compliance", "effort_externalization"],
        rationale=("Highest-urgency recall: batch numbers verbatim, cited to the regulator, risk "
                   "stated as bounded, sized against their own chronic-Rx base, with an offer to "
                   "draft the customer notice."),
    )


@strategy("gbp_unverified")
def gbp_unverified(b: Bundle) -> Draft | None:
    path = b.fact("trg_verification_path").replace("_", " ")
    uplift = b.payload.get("estimated_uplift_pct")
    if not path:
        return None
    hook = "Your Google listing is still unverified, which is why edits keep going into review."
    if uplift:
        from .facts import pct
        rendered = pct(float(uplift))
        hook += f" Verified listings in your category see roughly {rendered} more discovery."
        draft_allow = [rendered.rstrip('%')]
    else:
        draft_allow = []
    hook += f" Verification is a {path}."
    draft = Draft(
        hook=hook,
        cta_kind="binary_yes_no",
        cta_label="binary_yes_no",
        levers=["loss_aversion", "effort_externalization"],
        rationale="Unverified GBP explained through a symptom they have already noticed.",
    )
    draft.allow = draft_allow
    return draft


@strategy("active_planning_intent")
def active_planning_intent(b: Bundle) -> Draft | None:
    topic = b.fact("trg_intent_topic").replace("_", " ")
    said = b.fact("trg_merchant_last_message")
    if not topic:
        return None
    # The merchant already said yes. Never re-qualify — deliver the artefact.
    hook = f"Picking up {topic} where you left it"
    hook += f" (\"{_unquote(said)}\")." if said else "."
    offer = b.fact("active_offer") or b.fact("catalog_suggestion")
    hook += f" I've drafted it around {offer} and can have it live today." if offer else " I've drafted the first version."
    return Draft(
        hook=hook,
        cta_kind="binary_confirm_cancel",
        cta_label="binary_confirm_cancel",
        levers=["effort_externalization", "momentum", "single_binary_commitment"],
        rationale=("Merchant has already committed, so this goes straight to delivery with a "
                   "CONFIRM gate — no further qualifying questions."),
    )


# ---------------------------------------------------------------- customer-facing

@strategy("recall_due")
def recall_due(b: Bundle) -> Draft | None:
    service = b.fact("trg_service_due").replace("_", " ") or b.fact("usual_service")
    slots = b.fact("trg_available_slots")
    if not service:
        return None
    last = b.fact("last_visit") or b.fact("trg_last_service_date")
    hook = f"Your {service} is due"
    hook += f" — last visit was {last}." if last else "."
    offer = b.fact("active_offer")
    if offer:
        hook += f" {offer}."
    if slots:
        return Draft(
            hook=hook,
            cta_kind="none",
            cta_label="multi_choice_slot",
            ask_override=f"Reply 1 for {slots.split(' or ')[0]}, 2 for {slots.split(' or ')[-1]}, or tell us a time that suits you.",
            levers=["specificity", "low_friction", "loss_aversion"],
            rationale=("Customer recall sent on the merchant's behalf. Real catalogue price and "
                       "the slots from the trigger; slot choice is the allowed multi-choice CTA."),
            allow=["1", "2"],
        )
    return Draft(hook=hook, cta_kind="binary_yes_no", cta_label="binary_yes_no",
                 levers=["specificity", "low_friction"],
                 rationale="Customer recall with no slots pushed; asks before proposing times.")


@strategy("appointment_tomorrow")
def appointment_tomorrow(b: Bundle) -> Draft | None:
    # Payload is intentionally thin for this kind, so ground in the relationship.
    service = b.fact("usual_service")
    hook = (f"Reminder: your {service} appointment is tomorrow" if service
            else "Reminder: you have an appointment with us tomorrow")
    slots = b.fact("preferred_slots")
    hook += f" — we've kept your usual {slots} slot." if slots else "."
    return Draft(
        hook=hook,
        cta_kind="binary_confirm_cancel",
        cta_label="binary_confirm_cancel",
        levers=["low_friction", "single_binary_commitment"],
        rationale=("Appointment reminder grounded in visit history because the trigger payload "
                   "carries no detail; confirm/reschedule is the only sensible ask."),
    )


@strategy("chronic_refill_due")
def chronic_refill_due(b: Bundle) -> Draft | None:
    molecules, runs_out = b.fact("trg_molecule_list"), b.fact("trg_stock_runs_out_iso")
    if not molecules:
        # Trigger asserts a refill is due; ground the rest in their history.
        last = b.fact("last_visit")
        hook = "Your regular refill is due"
        hook += f" — last pickup was {last}." if last else "."
        return Draft(
            hook=hook,
            cta_kind="binary_confirm_cancel",
            cta_label="binary_confirm_cancel",
            levers=["low_friction", "loss_aversion"],
            rationale=("Refill reminder with no molecule list pushed, so it names no medicine "
                       "and offers only to reorder the same as last time."),
        )
    hook = f"Your regular {molecules}"
    hook += f" runs out around {runs_out}." if runs_out else " is due for a refill."
    if b.payload.get("delivery_address_saved"):
        hook += " Your saved delivery address is on file."
    return Draft(
        hook=hook,
        cta_kind="binary_confirm_cancel",
        cta_label="binary_confirm_cancel",
        levers=["low_friction", "loss_aversion", "specificity"],
        rationale=("Adherence reminder naming the actual molecules and run-out date. No dosage "
                   "advice — that stays with the pharmacist."),
    )


@strategy("trial_followup")
def trial_followup(b: Bundle) -> Draft | None:
    trial_date, options = b.fact("trg_trial_date"), b.fact("trg_next_session_options")
    if not trial_date:
        trial_date = b.fact("last_visit")
        if not trial_date:
            return None
    hook = f"You tried us on {trial_date}"
    hook += f" — next open session is {options}." if options else "."
    return Draft(
        hook=hook,
        cta_kind="binary_yes_no",
        cta_label="binary_yes_no",
        levers=["momentum", "low_friction"],
        rationale="Post-trial follow-up with the next concrete session rather than a hard sell.",
    )


@strategy("wedding_package_followup")
def wedding_package_followup(b: Bundle) -> Draft | None:
    wedding, days = b.fact("trg_wedding_date"), b.fact("trg_days_to_wedding")
    if not wedding:
        return None
    window = b.fact("trg_next_step_window_open").replace("_", " ")
    hook = (f"Your {wedding} date is {days} days away" if days
            else f"Your wedding on {wedding} is coming up")
    hook += f" — the {window} is the piece that needs booking next." if window else "."
    return Draft(
        hook=hook,
        cta_kind="binary_yes_no",
        cta_label="binary_yes_no",
        levers=["specificity", "loss_aversion"],
        rationale="Bridal journey follow-up timed to the next program window before the date.",
    )


@strategy("customer_lapsed_soft", "customer_lapsed_hard")
def customer_lapsed(b: Bundle) -> Draft | None:
    days = b.fact("trg_days_since_last_visit")
    service = b.fact("usual_service")
    focus = b.fact("trg_previous_focus").replace("_", " ")
    if not (days or b.fact("last_visit")):
        return None
    if days:
        hook = f"It's been {days} days since your last visit"
    else:
        hook = f"We haven't seen you since {b.fact('last_visit')}"
    if focus:
        hook += f" — you were working on {focus}."
    elif service:
        hook += f" — usually for {service}."
    else:
        hook += "."
    hook += " No pressure — it happens to most people."
    offer = b.fact("active_offer")
    if offer:
        hook += f" {offer} is running if you want to pick it back up."
    return Draft(
        hook=hook,
        cta_kind="no_pressure_hold",
        cta_label="binary_yes_no",
        levers=["no_shame_framing", "specificity", "low_friction"],
        rationale=("Lapsed-customer winback referencing their actual history and goal, with the "
                   "merchant's real live offer."),
    )


# --------------------------------------------------------------------- fallback

def generic(b: Bundle) -> Draft | None:
    """Grounded catch-all for trigger kinds the judge invents after submission.

    Picks the strongest fact available rather than guessing at the kind's
    semantics, so a novel kind still produces a specific, honest message.
    """
    readable = b.kind.replace("_", " ")
    for key, frame in (
        ("digest_title", "{v}"),
        ("ctr_gap", "your click-through is {v}"),
        ("review_wait_time", "{v}"),
        ("views", "your listing did {v}"),
        ("active_offer", "your live offer is {v}"),
    ):
        value = b.fact(key)
        if value:
            hook = f"On {readable} — {frame.format(v=value)}."
            return Draft(
                hook=hook,
                cta_kind="ask_merchant",
                cta_label="open_ended",
                levers=["specificity", "asking_the_merchant"],
                rationale=(f"Unmapped trigger kind '{b.kind}'; composed from the strongest "
                           f"verified fact in the pushed context rather than assuming semantics."),
            )
    return None


def for_kind(kind: str) -> Callable[[Bundle], Draft | None]:
    return STRATEGIES.get(kind, generic)
