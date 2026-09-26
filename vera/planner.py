"""Tick planning: who to message, who to leave alone. Gates on expiry, suppression, opt-out, consent, open threads."""

from __future__ import annotations

import hashlib
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

from .compose import compose, suppression_key_for
from .store import Conversation, Store

MAX_ACTIONS_PER_TICK = 20

# The harness allows 30s per tick and retries nothing. Composition runs in
# parallel against a deadline well inside that: whatever is ready is sent, the
# rest is dropped and picked up next tick. A late response is a lost tick.
TICK_BUDGET_S = float(os.getenv("VERA_TICK_BUDGET_S", "8"))
MAX_COMPOSE_WORKERS = 8

# Service messages (their own booking/recall/refill) need any standing consent.
# Marketing creates new demand, so it needs explicit promotional consent.
SERVICE_KINDS = frozenset({
    "recall_due", "appointment_tomorrow", "chronic_refill_due", "trial_followup",
})
MARKETING_CONSENT: dict[str, tuple[str, ...]] = {
    "customer_lapsed_soft": ("promotional_offers", "winback_offers"),
    "customer_lapsed_hard": ("promotional_offers", "winback_offers"),
    "wedding_package_followup": ("bridal_package_followup", "promotional_offers"),
}

# Trigger kinds that a merchant signal makes more relevant than usual.
SIGNAL_AFFINITY: dict[str, tuple[str, ...]] = {
    "perf_dip": ("ctr_below_peer_median",),
    "research_digest": ("cohort",),
    "gbp_unverified": ("unverified",),
    "dormant_with_vera": ("dormant",),
    "review_theme_emerged": ("review",),
}


def _parse(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        parsed = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def consent_ok(kind: str, customer: dict | None) -> bool:
    """Whether this customer consented to this kind. Empty consent scope always blocks."""
    if customer is None:
        return False
    consent = customer.get("consent") or {}
    scopes = {str(s) for s in consent.get("scope") or []}
    if not scopes:
        return False
    opted_in = (customer.get("preferences") or {}).get("reminder_opt_in")

    if kind in SERVICE_KINDS:
        return opted_in is not False

    accepted = MARKETING_CONSENT.get(kind)
    if accepted is None:
        return True  # unmapped customer kind: any standing consent is enough
    return bool(scopes & set(accepted))


def conversation_id(merchant_id: str, trigger: dict, suppression_key: str) -> str:
    """Stable, unique per (merchant, trigger intent) so reruns do not fork threads."""
    digest = hashlib.sha1(suppression_key.encode()).hexdigest()[:8]
    return f"conv_{merchant_id}_{trigger.get('kind', 'generic')}_{digest}"


def score(trigger: dict, merchant: dict, customer: dict | None) -> float:
    """Rank candidates: urgency first, then how well the trigger fits this merchant."""
    points = float(trigger.get("urgency") or 1) * 10.0
    signals = " ".join(merchant.get("signals") or [])
    for token in SIGNAL_AFFINITY.get(trigger.get("kind", ""), ()):
        if token in signals:
            points += 3.0
    payload = trigger.get("payload") or {}
    if payload and not payload.get("placeholder"):
        points += 2.0  # a real payload beats a bare kind
    if "engaged_in_last_48h" in signals:
        points += 2.0  # inside the 24h window, free-form replies land better
    if customer and str(customer.get("state", "")).startswith("lapsed"):
        points += 2.0
    return points


def plan(store: Store, now: str, available: list[str]) -> list[dict]:
    """Choose this tick's sends. May legitimately return an empty list."""
    # If `now` is unparseable we cannot judge expiry, so we do not drop on it.
    reference = _parse(now)
    candidates: list[tuple[float, dict, dict, dict, dict | None]] = []

    for trigger_id in available:
        trigger = store.get("trigger", trigger_id)
        if not trigger:
            continue

        expiry = _parse(trigger.get("expires_at"))
        if reference and expiry and expiry < reference:
            continue

        merchant = store.get("merchant", trigger.get("merchant_id"))
        if not merchant:
            continue
        merchant_id = merchant.get("merchant_id", "")
        if store.is_opted_out(merchant_id) or store.is_backed_off(merchant_id):
            continue

        category = store.get("category", merchant.get("category_slug"))
        if not category:
            continue

        customer = store.get("customer", trigger.get("customer_id"))
        if trigger.get("scope") == "customer":
            if not customer or not consent_ok(trigger.get("kind", ""), customer):
                continue

        candidates.append((score(trigger, merchant, customer),
                           trigger, merchant, category, customer))

    candidates.sort(key=lambda row: row[0], reverse=True)

    # Select before composing: dedupe by recipient, drop spent suppression keys
    # and already-open threads. All of that is cheap, so only the work that can
    # actually be sent pays for an LLM call.
    selected: list[tuple[dict, dict, dict, dict | None, str, str]] = []
    used_recipients: set[str] = set()
    for _, trigger, merchant, category, customer in candidates:
        if len(selected) >= MAX_ACTIONS_PER_TICK:
            break
        merchant_id = merchant.get("merchant_id", "")
        # One message per *recipient* per tick. A customer-facing send goes to the
        # customer's phone, so it does not crowd the merchant's thread.
        recipient = (customer.get("customer_id") if trigger.get("scope") == "customer"
                     and customer else merchant_id)
        if recipient in used_recipients:
            continue
        key = suppression_key_for(trigger, merchant_id, now)
        if store.is_suppressed(key):
            continue
        conv_id = conversation_id(merchant_id, trigger, key)
        existing = store.conversation(conv_id)
        if existing and not existing.closed:
            continue  # thread already open; continue it via /v1/reply
        used_recipients.add(recipient)
        selected.append((trigger, merchant, category, customer, recipient, conv_id))

    if not selected:
        return []

    # Compose in parallel under a wall-clock deadline.
    composed: dict[int, object] = {}
    deadline = time.monotonic() + TICK_BUDGET_S
    with ThreadPoolExecutor(max_workers=min(MAX_COMPOSE_WORKERS, len(selected))) as pool:
        pending = {
            pool.submit(compose, category, merchant, trigger, customer, now=now): index
            for index, (trigger, merchant, category, customer, _, _) in enumerate(selected)
        }
        try:
            for future in as_completed(pending, timeout=max(0.05, deadline - time.monotonic())):
                index = pending[future]
                try:
                    composed[index] = future.result()
                except Exception:
                    composed[index] = None  # a broken composition costs one action, not the tick
        except TimeoutError:
            for future in pending:
                future.cancel()

    actions: list[dict] = []
    for index, (trigger, merchant, category, customer, _, conv_id) in enumerate(selected):
        message = composed.get(index)
        if message is None:
            continue
        merchant_id = merchant.get("merchant_id", "")
        if store.is_suppressed(message.suppression_key):
            continue
        if store.already_said(conv_id, message.body):
            continue

        conversation = Conversation(
            conversation_id=conv_id,
            merchant_id=merchant_id,
            customer_id=customer.get("customer_id") if customer else None,
            trigger_id=trigger.get("id", ""),
            trigger_kind=trigger.get("kind", ""),
            send_as=message.send_as,
        )
        conversation.bodies.append(message.body)
        conversation.turns.append({"from": "vera", "body": message.body, "at": now})
        store.open_conversation(conversation)
        store.mark_sent(message.suppression_key, conv_id)

        actions.append({
            "conversation_id": conv_id,
            "merchant_id": merchant_id,
            "customer_id": conversation.customer_id,
            "send_as": message.send_as,
            "trigger_id": trigger.get("id", ""),
            "template_name": message.template_name,
            "template_params": message.template_params,
            "body": message.body,
            "cta": message.cta,
            "suppression_key": message.suppression_key,
            "rationale": message.rationale,
        })

    return actions
