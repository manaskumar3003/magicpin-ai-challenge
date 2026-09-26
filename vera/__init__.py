"""Vera — merchant engagement message engine for the magicpin AI Challenge."""

from __future__ import annotations

import os
from pathlib import Path

__version__ = "1.0.0"


def load_env(path: Path | None = None) -> None:
    """Read KEY=VALUE lines from .env into the environment. Real env vars win."""
    target = path or Path(__file__).resolve().parent.parent / ".env"
    if not target.is_file():
        return
    for line in target.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


load_env()
