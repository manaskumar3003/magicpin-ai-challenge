"""In-memory state: versioned contexts, live conversations, suppression ledgers."""

from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

SCOPES = ("category", "merchant", "customer", "trigger")
DAY = 86_400


@dataclass
class Versioned:
    """One context object at one version."""

    version: int
    payload: dict[str, Any]


@dataclass
class Conversation:
    """A thread with one merchant (or one of their customers)."""

    conversation_id: str
    merchant_id: str
    trigger_id: str
    trigger_kind: str
    send_as: str
    customer_id: str | None = None
    bodies: list[str] = field(default_factory=list)
    turns: list[dict[str, Any]] = field(default_factory=list)
    mode: str = "pitch"  # pitch -> action; closed is terminal
    closed: bool = False
    nudges_unanswered: int = 0


def fingerprint(message: str) -> str:
    """Whitespace/case-insensitive signature, for matching canned auto-replies."""
    normalised = re.sub(r"[^a-z0-9]+", " ", message.lower()).strip()
    return hashlib.md5(normalised.encode()).hexdigest()


class Store:
    """The bot's whole world: contexts pushed, conversations open, who to leave alone."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.started_at = time.time()
        self.contexts: dict[tuple[str, str], Versioned] = {}
        self.conversations: dict[str, Conversation] = {}
        self.sent_suppression: dict[str, str] = {}
        self.merchant_optout_until: dict[str, float] = {}
        self.autoreply_strikes: dict[str, dict[str, int]] = {}
        self.message_counts: dict[str, dict[str, int]] = {}
        self.merchant_backoff_until: dict[str, float] = {}

    # ---------------------------------------------------------------- contexts

    def put_context(self, scope: str, context_id: str, version: int,
                    payload: dict[str, Any]) -> tuple[bool, int | None]:
        """Store a push. Equal/lower version is rejected (409); higher replaces atomically."""
        with self._lock:
            key = (scope, context_id)
            current = self.contexts.get(key)
            if current is not None and current.version >= version:
                return False, current.version
            self.contexts[key] = Versioned(version=version, payload=payload)
            return True, None

    def get(self, scope: str, context_id: str | None) -> dict[str, Any] | None:
        if not context_id:
            return None
        with self._lock:
            entry = self.contexts.get((scope, context_id))
            return entry.payload if entry else None

    def counts(self) -> dict[str, int]:
        """Unique contexts held per scope — what the warmup gate checks."""
        with self._lock:
            counts = {scope: 0 for scope in SCOPES}
            for scope, _ in self.contexts:
                counts[scope] = counts.get(scope, 0) + 1
            return counts

    # ----------------------------------------------------------- conversations

    def open_conversation(self, conv: Conversation) -> None:
        with self._lock:
            self.conversations[conv.conversation_id] = conv

    def conversation(self, conversation_id: str) -> Conversation | None:
        with self._lock:
            return self.conversations.get(conversation_id)

    def live_conversations(self, merchant_id: str) -> list[Conversation]:
        with self._lock:
            return [c for c in self.conversations.values()
                    if c.merchant_id == merchant_id and not c.closed]

    def already_said(self, conversation_id: str, body: str) -> bool:
        """True if this exact body already went out on this thread (-2 if repeated)."""
        conv = self.conversation(conversation_id)
        return bool(conv and body.strip() in {b.strip() for b in conv.bodies})

    # ------------------------------------------------------------- suppression

    def mark_sent(self, suppression_key: str, conversation_id: str) -> None:
        with self._lock:
            if suppression_key:
                self.sent_suppression[suppression_key] = conversation_id

    def is_suppressed(self, suppression_key: str) -> bool:
        with self._lock:
            return bool(suppression_key) and suppression_key in self.sent_suppression

    def opt_out(self, merchant_id: str, days: int = 30) -> None:
        """Stop contacting this merchant entirely — survives new conversation ids."""
        with self._lock:
            self.merchant_optout_until[merchant_id] = time.time() + days * DAY

    def is_opted_out(self, merchant_id: str) -> bool:
        with self._lock:
            return time.time() < self.merchant_optout_until.get(merchant_id, 0.0)

    def back_off(self, merchant_id: str, seconds: int) -> None:
        with self._lock:
            self.merchant_backoff_until[merchant_id] = time.time() + seconds

    def is_backed_off(self, merchant_id: str) -> bool:
        with self._lock:
            return time.time() < self.merchant_backoff_until.get(merchant_id, 0.0)

    # ------------------------------------------------------------- auto-replies

    def record_autoreply(self, merchant_id: str, message: str) -> int:
        """Strike count for this canned text, keyed by merchant — the harness rotates conversation ids."""
        with self._lock:
            per_merchant = self.autoreply_strikes.setdefault(merchant_id, {})
            key = fingerprint(message)
            per_merchant[key] = per_merchant.get(key, 0) + 1
            return per_merchant[key]

    def count_message(self, merchant_id: str, message: str) -> int:
        """How many times this merchant has sent this exact text (repeat = machine)."""
        with self._lock:
            per_merchant = self.message_counts.setdefault(merchant_id, {})
            key = fingerprint(message)
            per_merchant[key] = per_merchant.get(key, 0) + 1
            return per_merchant[key]

    def reset(self) -> None:
        """Wipe all state (POST /v1/teardown)."""
        with self._lock:
            self.contexts.clear()
            self.conversations.clear()
            self.sent_suppression.clear()
            self.merchant_optout_until.clear()
            self.autoreply_strikes.clear()
            self.message_counts.clear()
            self.merchant_backoff_until.clear()
