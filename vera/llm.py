"""Optional LLM polish: rewords a grounded draft, must clear the same fence, else the draft ships.

Enable with VERA_LLM_API_KEY. The provider follows the key: `sk-ant-…` uses the
Anthropic SDK; anything else (a Google `AIza…` key, or an OpenAI key) goes to an
OpenAI-compatible endpoint. Cached by prompt hash so a repeated composition returns
byte-identical text.

Determinism: the OpenAI-compatible path pins `temperature: 0`. Current Claude
models reject `temperature`, so on the Anthropic path only the cache holds output
stable. Either way, the deterministic composer is what makes the bot reproducible.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.request

import anthropic

SYSTEM = (
    "You rewrite WhatsApp messages for Indian local-business owners. You are Vera, "
    "a colleague — never a marketer.\n"
    "You REWORD the draft. You never add to it.\n"
    "RULES, all mandatory:\n"
    "- Add no fact, number, date, name, source or claim that is not already in the draft.\n"
    "- Do not elaborate or explain. One signal per message — the draft already chose it.\n"
    "- Keep every number exactly as written.\n"
    "- No URLs. No emoji beyond one, if it already fits.\n"
    "- Exactly one question, and it must be the final sentence.\n"
    "- No preamble ('I hope you're doing well'), no re-introduction.\n"
    "- Keep the draft's language mix as-is (Hindi-English stays mixed).\n"
    "- Tighten wording only. Return the message text alone, nothing else."
)

DEFAULT_MODELS = {"anthropic": "claude-opus-5", "gemini": "gemini-3.5-flash", "openai": "gpt-4o-mini"}
DEFAULT_BASES = {"gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
                 "openai": "https://api.openai.com/v1"}

# A dead key, exhausted quota or unreachable endpoint must not cost latency on
# every action. After three failures polish pauses, then retries after a cooldown:
# "high demand" 503s are transient, and one bad minute should not disable it for
# the rest of the test window.
MAX_CONSECUTIVE_FAILURES = 3
COOLDOWN_S = 120

# Must stay under the planner's tick deadline, so a slow rewrite falls back to
# the deterministic draft instead of costing the whole action.
DEFAULT_TIMEOUT_S = 5.0

_cache: dict[str, str] = {}
_failures = 0
_tripped_at = 0.0
_client: anthropic.Anthropic | None = None


def _api_key() -> str:
    return os.getenv("VERA_LLM_API_KEY") or os.getenv("ANTHROPIC_API_KEY") or ""


def provider() -> str:
    key = _api_key()
    if key.startswith("sk-ant-"):
        return "anthropic"
    # Google issues both "AIza…" and newer "AQ.…" keys; a gemini-* model name also settles it.
    if key.startswith(("AIza", "AQ.")) or os.getenv("VERA_LLM_MODEL", "").startswith("gemini"):
        return "gemini"
    return "openai"


def model() -> str:
    return os.getenv("VERA_LLM_MODEL") or DEFAULT_MODELS[provider()]


def enabled() -> bool:
    global _failures
    if not _api_key():
        return False
    if _failures >= MAX_CONSECUTIVE_FAILURES:
        if time.monotonic() - _tripped_at < COOLDOWN_S:
            return False
        _failures = 0  # cooldown over: try again
    return True


def _anthropic(prompt: str, timeout: float) -> str | None:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=_api_key(), max_retries=1)
    try:
        response = _client.with_options(timeout=timeout).messages.create(
            model=model(),
            max_tokens=2000,
            system=SYSTEM,
            # No temperature/top_p: removed on current Claude models (400).
            output_config={"effort": "low"},
            messages=[{"role": "user", "content": prompt}],
        )
    except (anthropic.APIStatusError, anthropic.APIConnectionError, anthropic.APITimeoutError):
        return None
    if response.stop_reason == "refusal":
        return None
    return "".join(b.text for b in response.content if b.type == "text").strip() or None


def _openai_compatible(prompt: str, timeout: float) -> str | None:
    base = (os.getenv("VERA_LLM_BASE_URL") or DEFAULT_BASES[provider()]).rstrip("/")
    body = json.dumps({
        "model": model(),
        "temperature": 0,
        "max_tokens": 2000,
        "messages": [{"role": "system", "content": SYSTEM},
                     {"role": "user", "content": prompt}],
    }).encode()
    request = urllib.request.Request(
        f"{base}/chat/completions", data=body,
        headers={"Authorization": f"Bearer {_api_key()}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read())
        return (data["choices"][0]["message"]["content"] or "").strip() or None
    except (urllib.error.URLError, KeyError, IndexError, TypeError, ValueError, OSError):
        return None


def polish(draft_body: str, register: str, timeout: float | None = None) -> str | None:
    """Reword `draft_body`. Returns None if unavailable.

    The fact pack is deliberately not sent: the draft already selected one
    signal, and offering the rest invites the model to stack facts — which the
    rubric penalises.
    """
    if not enabled():
        return None
    budget = timeout if timeout is not None else float(os.getenv("VERA_LLM_BUDGET_S", DEFAULT_TIMEOUT_S))
    prompt = (f"Register: {register}\n\nDRAFT TO TIGHTEN:\n{draft_body}\n\n"
              f"Reworded message (same facts, same language mix, tighter):")
    key = hashlib.sha256(f"{provider()}:{model()}:{prompt}".encode()).hexdigest()
    if key in _cache:
        return _cache[key]

    global _failures, _tripped_at
    call = _anthropic if provider() == "anthropic" else _openai_compatible
    result = call(prompt, budget)
    if result:
        _failures = 0
        _cache[key] = result
    else:
        _failures += 1
        if _failures == MAX_CONSECUTIVE_FAILURES:
            _tripped_at = time.monotonic()
    return result
