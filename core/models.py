"""Small data containers shared across the bot."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from telethon import types

from .log import LOG
from .util import norm_user


@dataclass(frozen=True)
class Peer:
    kind: str
    id: int
    access_hash: int = 0

    def input_peer(self) -> Optional[Any]:
        """Return a Telegram InputPeer, or None when unusable."""
        if self.kind == "user":
            if self.id == 0 or self.access_hash == 0:
                return None
            return types.InputPeerUser(user_id=self.id, access_hash=self.access_hash)
        if self.kind == "channel":
            if self.id == 0 or self.access_hash == 0:
                return None
            return types.InputPeerChannel(channel_id=self.id, access_hash=self.access_hash)
        if self.kind == "chat":
            if self.id == 0:
                return None
            return types.InputPeerChat(chat_id=self.id)
        return None

    def to_dict(self) -> dict:
        d: dict[str, Any] = {"kind": self.kind, "id": self.id}
        if self.access_hash:
            d["access_hash"] = self.access_hash
        return d

    @staticmethod
    def from_dict(raw: Any) -> "Peer":
        if not isinstance(raw, dict):
            return Peer("", 0, 0)
        return Peer(
            str(raw.get("kind") or ""),
            int(raw.get("id") or 0),
            int(raw.get("access_hash") or 0),
        )


def peer_from_entity(entity: Any) -> Peer:
    if isinstance(entity, types.User):
        return Peer("user", entity.id, int(getattr(entity, "access_hash", 0) or 0))
    if isinstance(entity, types.Chat):
        return Peer("chat", entity.id, 0)
    if isinstance(entity, types.Channel):
        return Peer("channel", entity.id, int(getattr(entity, "access_hash", 0) or 0))
    return Peer("", 0, 0)


@dataclass
class LiveInfo:
    room_id: int = 0
    title: str = ""
    live: bool = False
    avatar: str = ""
    stream_url: str = ""
    stream_ext: str = ""


@dataclass
class UserInfo:
    exists: bool = False
    avatar: str = ""


@dataclass
class Stream:
    url: str
    ext: str


@dataclass
class OutItem:
    path: str
    photo: bool = False
    doc: bool = False
    dur: float = 0.0
    w: int = 0
    h: int = 0


@dataclass
class CapInfo:
    user: str
    size: int
    dur: float
    parts: int


@dataclass
class RecordDone:
    user: str
    peer: Peer
    file: str
    dur: float
    error: Optional[BaseException]
    stopped: bool


@dataclass
class Running:
    proc: asyncio.subprocess.Process
    started: float
    raw: str
    peer: Peer
    wall: float = 0.0
    stopped: bool = False
    errf: Any = None


class Watchlist:
    """username -> Telegram chat that receives the finished video."""

    def __init__(self, path: str = ""):
        self.path = path
        self.users: dict[str, Peer] = {}
        self.mu = threading.Lock()
        if path:
            self._load()

    def _load(self) -> None:
        try:
            body = Path(self.path).read_text(encoding="utf-8")
        except OSError:
            return
        try:
            doc = json.loads(body)
        except ValueError:
            return
        if isinstance(doc, dict):
            for user, value in doc.items():
                if isinstance(value, dict):
                    peer = Peer.from_dict(value)
                else:
                    # v1 {"user": chat_id}: keep the id, but there is no
                    # access hash, so it is not deliverable yet.
                    try:
                        peer = Peer("user", int(value), 0)
                    except (TypeError, ValueError):
                        continue
                u = norm_user(user)
                if u:
                    self.users[u] = peer
        if isinstance(doc, list):
            # legacy TUI format ["user", ...] has no delivery chat at all
            for user in doc:
                u = norm_user(str(user))
                if u:
                    self.users[u] = Peer("", 0, 0)

    def _persist_locked(self) -> None:
        if not self.path:
            return
        try:
            tmp = self.path + ".tmp"
            Path(tmp).write_text(
                json.dumps({u: p.to_dict() for u, p in self.users.items()},
                           ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
        except OSError as exc:
            LOG.warning("watchlist save failed: %s", exc)

    def add(self, user: str, peer: Peer) -> None:
        u = norm_user(user)
        if u is None:
            return
        with self.mu:
            self.users[u] = peer
            self._persist_locked()

    def remove(self, user: str) -> None:
        u = norm_user(user)
        with self.mu:
            if u:
                self.users.pop(u, None)
            self._persist_locked()

    def has(self, user: str) -> bool:
        with self.mu:
            return user in self.users

    def peer(self, user: str) -> Optional[Peer]:
        with self.mu:
            return self.users.get(user)

    def list(self) -> list[str]:
        with self.mu:
            return sorted(self.users)
