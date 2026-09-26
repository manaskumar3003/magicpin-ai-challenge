"""Optional LLM polish: rewords a grounded draft, must clear the same fence, else the draft ships.

Enable with VERA_LLM_API_KEY (an Anthropic key). Cached by prompt hash so a
repeated composition returns byte-identical text.

Note on determinism: current Claude models reject `temperature`/`top_p` (400),
so sampling cannot be pinned. The cache holds output stable within a process
run, but the deterministic composer — not this stage — is what makes the bot
reproducible. Leave polish off when byte-exact replay matters.
"""

from __future__ import annotations

import hashlib
import os

import anthropic

SYSTEM = (
    "You rewrite WhatsApp messages for Indian local-business owners. You are Vera, "
    "a colleague — never a marketer.\n"
    "RULES, all mandatory:\n"
    "- Use ONLY the facts given. Never add a number, date, name or citation.\n"
    "- Keep every number exactly as written.\n"
    "- No URLs. No emoji beyond one, if it already fits.\n"
    "- Exactly one question, and it must be the final sentence.\n"
    "- No preamble ('I hope you're doing well'), no re-introduction.\n"
    "- Keep the draft's language mix as-is (Hindi-English stays mixed).\n"
    "- Tighten wording only. Return the message text alone, nothing else."
)

DEFAULT_MODEL = "claude-opus-5"

# A dead key, exhausted quota or unreachable endpoint must not cost latency on
# every action for the rest of the test window.
MAX_CONSECUTIVE_FAILURES = 3

_cache: dict[str, str] = {}
_failures = 0
_client: anthropic.Anthropic | None = None


def _api_key() -> str:
    return os.getenv("VERA_LLM_API_KEY") or os.getenv("ANTHROPIC_API_KEY") or ""


def enabled() -> bool:
    return bool(_api_key()) and _failures < MAX_CONSECUTIVE_FAILURES


def _get_client(timeout: float) -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=_api_key(), max_retries=1)
    return _client.with_options(timeout=timeout)


def _request(prompt: str, timeout: float) -> str | None:
    """One rewrite call. Returns None on any failure — the caller falls back."""
    try:
        response = _get_client(timeout).messages.create(
            model=os.getenv("VERA_LLM_MODEL", DEFAULT_MODEL),
            max_tokens=2000,
            system=SYSTEM,
            # No temperature/top_p: removed on current Claude models (400).
            # Low effort keeps a one-line rewrite cheap and fast.
            output_config={"effort": "low"},
            messages=[{"role": "user", "content": prompt}],
        )
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError,
            anthropic.NotFoundError, anthropic.BadRequestError,
            anthropic.RateLimitError, anthropic.APIStatusError,
            anthropic.APIConnectionError, anthropic.APITimeoutError):
        return None

    if response.stop_reason == "refusal":
        return None
    text = "".join(b.text for b in response.content if b.type == "text").strip()
    return text or None


def polish(draft_body: str, fact_lines: list[str], register: str,
           timeout: float | None = None) -> str | None:
    """Reword `draft_body` within the facts. Returns None if unavailable."""
    if not enabled():
        return None
    budget = timeout if timeout is not None else float(os.getenv("VERA_LLM_BUDGET_S", "8"))
    prompt = (
        f"Register: {register}\n\nFACTS YOU MAY USE (nothing else):\n"
        + "\n".join(f"- {line}" for line in fact_lines)
        + f"\n\nDRAFT TO TIGHTEN:\n{draft_body}\n\nRewritten message:"
    )
    key = hashlib.sha256(prompt.encode()).hexdigest()
    if key in _cache:
        return _cache[key]

    global _failures
    result = _request(prompt, budget)
    if result:
        _failures = 0
        _cache[key] = result
    else:
        _failures += 1
    return result
