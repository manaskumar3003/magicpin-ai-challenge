"""Optional LLM polish: rewords a grounded draft, must clear the same fence, else the draft ships.

Enable with VERA_LLM_API_KEY. Temperature 0 and cached by prompt hash for determinism.
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.request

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

_cache: dict[str, str] = {}

# A dead key, exhausted quota or unreachable endpoint must not cost latency on
# every action for the rest of the test window. After this many consecutive
# failures the polish stage switches itself off for the process.
MAX_CONSECUTIVE_FAILURES = 3
_failures = 0


def enabled() -> bool:
    return bool(os.getenv("VERA_LLM_API_KEY")) and _failures < MAX_CONSECUTIVE_FAILURES


def _request(prompt: str, timeout: float) -> str | None:
    api_key = os.getenv("VERA_LLM_API_KEY", "")
    base = os.getenv("VERA_LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    model = os.getenv("VERA_LLM_MODEL", "gpt-4o-mini")
    body = json.dumps({
        "model": model,
        "temperature": 0,
        "top_p": 1,
        "max_tokens": 400,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": prompt},
        ],
    }).encode()
    request = urllib.request.Request(
        f"{base}/chat/completions", data=body,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read())
        return data["choices"][0]["message"]["content"].strip()
    except (urllib.error.URLError, KeyError, IndexError, TimeoutError, ValueError, OSError):
        return None


def polish(draft_body: str, fact_lines: list[str], register: str,
           timeout: float | None = None) -> str | None:
    """Reword `draft_body` within the facts. Returns None if unavailable or unchanged."""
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
