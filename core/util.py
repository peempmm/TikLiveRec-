"""Username and command helpers shared across the bot."""

from __future__ import annotations

from typing import Optional

from .config import USER_RE
from .log import LOG


def trim_at(s: str) -> str:
    return s[1:] if s.startswith("@") else s


def norm_user(s: str) -> Optional[str]:
    s = trim_at(s.strip())
    if USER_RE.fullmatch(s) is None:
        return None
    return s


def parse_command(text: str) -> tuple[str, str]:
    parts = text.split()
    if not parts:
        return "", ""
    cmd = parts[0].lower().split("@", 1)[0]
    return cmd, parts[1] if len(parts) > 1 else ""


def allow_set(s: str) -> set[int]:
    out: set[int] = set()
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.add(int(part))
        except ValueError:
            LOG.warning("ignoring invalid user id %r", part)
    return out
