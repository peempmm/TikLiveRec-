"""Telegram bot application and entry-point wiring."""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import os
import signal
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Optional

from telethon import Button, TelegramClient, events, functions, helpers, types

from .config import (
    ALBUM_MAX,
    ARG_PROMPTS,
    ASSET,
    BASE,
    COOKIE_FILE,
    CONFIG_FILE,
    DELETE_AFTER_SEND,
    HELP_TEXT,
    LIVE_HEADERS,
    LIVE_UA,
    LOGS,
    RECORDINGS,
    STATE,
    WATCHLIST_FILE,
)
from .log import LOG, setup_logging
from .models import (
    CapInfo,
    LiveInfo,
    OutItem,
    Peer,
    RecordDone,
    Running,
    Stream,
    UserInfo,
    Watchlist,
    peer_from_entity,
)
from .record import (
    Recorder,
    caption,
    drop_local,
    finalize_stream,
    file_exists,
    file_size,
    fmt_dur,
    human_size,
    is_disk_full,
    is_expired_stream,
    is_video_file,
    make_collage,
    part_limit,
    probe_dims,
    probe_duration,
    split_video,
)
from .TikTok import (
    TikTokClient,
    TikTokRestricted,
    default_cookie_source,
    load_cookies,
    master_variants,
    parse_live_api,
    parse_live_html,
    parse_stream_data,
    pick_flv,
)
from .util import allow_set, norm_user, parse_command

__all__ = [
    "ALBUM_MAX", "ARG_PROMPTS", "ASSET", "BASE", "COOKIE_FILE", "CONFIG_FILE",
    "CapInfo", "DELETE_AFTER_SEND", "HELP_TEXT", "LIVE_HEADERS", "LIVE_UA",
    "LOGS", "LiveInfo", "LOG", "OutItem", "Peer", "RECORDINGS", "RecordDone",
    "Recorder", "Running", "STATE", "Stream", "TikTokClient",
    "TikTokRestricted", "UserInfo", "WATCHLIST_FILE", "Watchlist", "caption",
    "default_cookie_source", "drop_local", "finalize_stream", "file_exists",
    "file_size", "fmt_dur", "human_size", "is_disk_full", "is_expired_stream",
    "is_video_file", "load_cookies", "make_collage", "master_variants",
    "norm_user", "parse_command", "parse_live_api", "parse_live_html",
    "parse_stream_data", "part_limit", "peer_from_entity", "pick_flv",
    "probe_dims", "probe_duration", "setup_logging", "split_video",
]


class App:
    def __init__(
        self,
        client: TelegramClient,
        tiktok: TikTokClient,
        recorder: Recorder,
        watchlist: Watchlist,
        allow: set[int],
        max_part: int,
    ) -> None:
        self.client = client
        self.tiktok = tiktok
        self.rec = recorder
        self.watch = watchlist
        self.allow = allow
        self.max_part = max_part
        self.mu = threading.Lock()
        self.pending: dict[tuple[str, int], tuple[str, float]] = {}
        self.confirms: dict[str, float] = {}
        self.background: set[asyncio.Task] = set()

    # -- registration / helpers ------------------------------------------------

    def register(self) -> None:
        @self.client.on(events.NewMessage(incoming=True))
        async def on_message(event: events.NewMessage.Event) -> None:
            await self.on_message(event)

        @self.client.on(events.CallbackQuery())
        async def on_callback(event: events.CallbackQuery.Event) -> None:
            await self.on_callback(event)

    def spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self.background.add(task)
        task.add_done_callback(self._spawn_done)

    def _spawn_done(self, task: asyncio.Task) -> None:
        self.background.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            LOG.error("background task failed: %s", exc, exc_info=exc)

    def allowed(self, sender_id: Optional[int]) -> bool:
        return not self.allow or (sender_id is not None and sender_id in self.allow)

    @staticmethod
    def peer_from_input(ip: Any) -> Peer:
        if isinstance(ip, types.InputPeerUser):
            return Peer("user", ip.user_id, int(ip.access_hash or 0))
        if isinstance(ip, types.InputPeerChannel):
            return Peer("channel", ip.channel_id, int(ip.access_hash or 0))
        if isinstance(ip, types.InputPeerChat):
            return Peer("chat", ip.chat_id, 0)
        return Peer("", 0, 0)

    async def callback_peer(self, event: events.CallbackQuery.Event) -> Peer:
        try:
            chat = await event.get_chat()
        except Exception:  # noqa: BLE001
            chat = None
        peer = peer_from_entity(chat)
        if peer.input_peer() is not None:
            return peer
        try:
            sender = await event.get_input_sender()
        except Exception:  # noqa: BLE001
            return Peer("", 0, 0)
        return self.peer_from_input(sender)

    async def say(self, peer: Peer, text: str, parse_mode: Optional[str] = None) -> None:
        ip = peer.input_peer()
        if ip is None:
            return
        try:
            await self.client.send_message(ip, text, parse_mode=parse_mode)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("send message to %s: %s", peer.id, exc)

    async def send_markup(self, peer: Peer, text: str, buttons: Any,
                          edit: Optional[events.CallbackQuery.Event] = None) -> None:
        kwargs = dict(buttons=buttons, parse_mode=None)
        try:
            if edit is not None:
                await edit.edit(text, **kwargs)
            else:
                ip = peer.input_peer()
                if ip is not None:
                    await self.client.send_message(ip, text, **kwargs)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("send markup: %s", exc)

    def take_pending(self, peer: Peer) -> Optional[str]:
        key = (peer.kind, peer.id)
        with self.mu:
            value = self.pending.pop(key, None)
        if value is None:
            return None
        cmd, at = value
        if time.monotonic() - at > 600:
            return None
        return cmd

    def clear_pending(self, peer: Peer) -> None:
        with self.mu:
            self.pending.pop((peer.kind, peer.id), None)

    # -- message handlers ------------------------------------------------------

    async def on_message(self, event: events.NewMessage.Event) -> None:
        if not self.allowed(event.sender_id):
            return
        LOG.info("message: from=%s chat=%s text=%r", event.sender_id,
                 event.chat_id, event.message.message)
        text = (event.message.message or "").strip()
        if not text:
            return
        try:
            chat = await event.get_chat()
        except Exception as exc:  # noqa: BLE001
            LOG.warning("get_chat failed: %s", exc)
            return
        peer = peer_from_entity(chat)
        if peer.input_peer() is None:
            return
        if not text.startswith("/"):
            cmd = self.take_pending(peer)
            if cmd:
                self.spawn(self.handle_arg(peer, cmd, text))
            return
        self.clear_pending(peer)
        self.spawn(self.handle(peer, text))

    async def handle(self, peer: Peer, text: str) -> None:
        cmd, arg = parse_command(text)
        if cmd in ("/start", "/help"):
            await self.say(peer, HELP_TEXT)
        elif cmd in ("/rec", "/stop", "/watch", "/addwatch", "/removewatch"):
            name = cmd[1:]
            if not arg:
                await self.ask_arg(peer, name)
            else:
                await self.handle_arg(peer, name, arg)
        elif cmd == "/snap":
            await self.cmd_snap(peer, arg)
        elif cmd == "/watchlist":
            await self.cmd_watchlist(peer)
        elif cmd == "/status":
            await self.cmd_status(peer)
        else:
            await self.say(peer, "Unknown command. Send /help for the list.")

    async def ask_arg(self, peer: Peer, cmd: str) -> None:
        with self.mu:
            self.pending[(peer.kind, peer.id)] = (cmd, time.monotonic())
        ip = peer.input_peer()
        if ip is None:
            return
        prompt = ARG_PROMPTS.get(cmd, "Send a username")
        # Button.force_reply() is already a ReplyKeyboardForceReply markup;
        # wrapping it in a row makes Telethon drop it. If Telegram still
        # rejects the markup, fall back to a plain prompt so the user knows
        # they can just type the username.
        for buttons in (Button.force_reply(), None):
            try:
                await self.client.send_message(ip, prompt, buttons=buttons, parse_mode=None)
                return
            except Exception as exc:  # noqa: BLE001
                LOG.warning("ask_arg markup failed: %s", exc)
        LOG.warning("ask_arg: could not send prompt to %s", peer.id)

    async def handle_arg(self, peer: Peer, cmd: str, arg: str) -> None:
        if cmd == "rec":
            await self.cmd_rec(peer, arg)
        elif cmd in ("watch", "addwatch"):
            await self.cmd_watch(peer, arg)
        elif cmd == "removewatch":
            await self.cmd_removewatch(peer, arg)
        elif cmd == "stop":
            await self.cmd_stop(peer, arg)
        elif cmd == "snap":
            await self.cmd_snap(peer, arg)

    async def cmd_status(self, peer: Peer) -> None:
        active = self.rec.active_users()
        entries = [("🟢", u) for u, _ in active]
        if not entries:
            await self.say(peer, "—")
            return
        width = max(len(u) for _, u in entries)
        cols = max(1, min(3, 40 // (width + 4)))
        rows = [
            "  ".join(
                (emoji + u).ljust(width + 3)
                for emoji, u in entries[i:i + cols]
            ).rstrip()
            for i in range(0, len(entries), cols)
        ]
        await self.say(peer, "<pre>" + "\n".join(rows) + "</pre>", parse_mode="html")

    async def cmd_rec(self, peer: Peer, arg: str) -> None:
        user = norm_user(arg)
        if user is None:
            await self.say(peer, "Usage: /rec @username")
            return
        if self.rec.is_busy(user):
            await self.say(peer, f"⚠️ @{user} is already recording.")
            return
        try:
            result = await asyncio.wait_for(self._cmd_rec(peer, user), timeout=40)
        except asyncio.TimeoutError:
            await self.say(peer, f"❌ Checking @{user} took too long, please try again")
            return
        if not result:
            await self.say(
                peer, f"⏺ @{user} is already recording (auto-watch) — no need to send /rec again"
            )

    async def _cmd_rec(self, peer: Peer, user: str) -> bool:
        try:
            info_user = await self.tiktok.check_user(user)
        except Exception as exc:  # noqa: BLE001
            await self.say(peer, f"❌ Could not check @{user}: {exc}")
            return True
        if not info_user.exists:
            await self.say(peer, f"❌ @{user} does not exist.")
            return True
        try:
            info = await self.tiktok.check_live(user)
        except Exception as exc:  # noqa: BLE001
            if self.rec.is_recording(user):
                return False
            await self.say(peer, f"❌ Could not check whether @{user} is live: {exc}")
            return True
        if not info.live:
            await self.say(peer, f"💤 @{user} is not live right now.")
            return True
        try:
            stream, _title = await asyncio.wait_for(
                self.tiktok.get_stream(info.room_id), timeout=30
            )
        except TikTokRestricted as exc:
            await self.say(peer, f"❌ @{user}: {exc}")
            return True
        except Exception as exc:  # noqa: BLE001
            if self.rec.is_recording(user):
                return False
            await self.say(peer, f"❌ @{user} is live but no stream URL was found ({exc}).")
            return True
        if stream is None:
            await self.say(peer, f"❌ @{user} is live but no stream URL was found.")
            return True
        error = await self.rec.start(user, stream, peer)
        if error:
            await self.say(peer, "❌ " + error)
            return True
        await self.say(
            peer, f"⏺ Recording @{user} now. I will send the video here when it ends."
        )
        return True

    async def cmd_watch(self, peer: Peer, arg: str) -> None:
        user = norm_user(arg)
        if user is None:
            await self.say(peer, "Usage: /addwatch @username")
            return
        self.watch.add(user, peer)
        await self.say(
            peer, f"👀 Watching @{user}. I will record and send it here when live."
        )

    async def cmd_removewatch(self, peer: Peer, arg: str) -> None:
        user = norm_user(arg)
        if user is None:
            await self.say(peer, "Usage: /removewatch @username")
            return
        if not self.watch.has(user):
            await self.say(peer, f"ℹ️ @{user} is not in the watchlist.")
            return
        self.watch.remove(user)
        await self.say(peer, f"🗑 Removed @{user} from the watchlist.")

    async def cmd_watchlist(self, peer: Peer) -> None:
        users = self.watch.list()
        if not users:
            await self.say(peer, "📋 Watchlist is empty")
            return
        entries = ["@" + u for u in users]
        width = max(len(x) for x in entries)
        cols = max(1, min(3, 40 // (width + 2)))
        rows = [
            "  ".join(x.ljust(width) for x in entries[i:i + cols]).rstrip()
            for i in range(0, len(entries), cols)
        ]
        await self.say(peer, "<pre>" + "\n".join(rows) + "</pre>", parse_mode="html")

    async def cmd_stop(self, peer: Peer, arg: str) -> None:
        user = norm_user(arg)
        if user is None:
            await self.say(peer, "Usage: /stop @username")
            return
        if not self.rec.stop(user):
            await self.say(peer, f"ℹ️ @{user} is not recording.")
            return
        await self.say(peer, f"⏹ Stopping @{user}. The partial video will be sent.")

    async def cmd_snap(self, peer: Peer, arg: str) -> None:
        if not arg.strip():
            active = self.rec.active_users()
            if not active:
                await self.say(peer, "ℹ️ Nobody is recording right now")
                return
            rows = [
                [Button.inline(f"📸 @{u}", data=f"snap:{u}".encode())]
                for u, _started in active
            ]
            await self.send_markup(
                peer, "📸 Choose a recording user to snapshot:", rows
            )
            return
        user = norm_user(arg)
        if user is None:
            await self.say(peer, "Usage: /snap @username")
            return
        await self.send_snap(peer, user)

    async def send_snap(self, peer: Peer, user: str) -> None:
        snap = await asyncio.to_thread(self.rec.snapshot, user)
        if snap is None:
            await self.say(peer, f"ℹ️ @{user} is not recording right now.")
            return
        await self.say(peer, f"📸 Preparing snapshot of @{user}…")
        file = snap
        try:
            file = await asyncio.to_thread(finalize_stream, snap)
        except Exception as exc:  # noqa: BLE001 - send raw snapshot if finalize fails
            LOG.warning("finalize_stream failed for snap of %s: %s", user, exc)
            file = snap
        ip = peer.input_peer()
        if ip is None:
            return
        # Verify the file exists before probing/sending
        if not file_exists(file):
            await self.say(peer, f"❌ Snapshot file not found for @{user}.")
            # Clean up the snapshot we created
            try:
                os.remove(snap)
            except OSError:
                pass
            return
        try:
            dur = await asyncio.to_thread(probe_duration, file)
        except Exception:  # noqa: BLE001
            dur = 0
        w, h = await asyncio.to_thread(probe_dims, file)
        length = f" ({int(dur // 60)}:{int(dur % 60):02d})" if dur > 0 else ""
        try:
            await self.client.send_file(
                ip, file,
                caption=f"📸 Snapshot of @{user} while recording{length}",
                parse_mode=None,
                mime_type="video/mp4",
                supports_streaming=True,
                attributes=[
                    types.DocumentAttributeVideo(
                        duration=int(dur),
                        w=int(w) or 1,
                        h=int(h) or 1,
                        supports_streaming=True,
                    )
                ],
            )
        except Exception as exc:  # noqa: BLE001
            LOG.warning("snap send failed for %s: %s", user, exc)
            await self.say(peer, f"❌ Failed to send snapshot of @{user}: {exc}")
        finally:
            # Snapshots are temp copies of the live raw file, so always clean
            # up both the .ts copy and the finalized .mp4 copy after sending.
            for p in {snap, file}:
                if p:
                    try:
                        os.remove(p)
                    except OSError:
                        pass

    # -- keyboards ------------------------------------------------------------

    # -- callbacks -------------------------------------------------------------

    async def on_callback(self, event: events.CallbackQuery.Event) -> None:
        if not self.allowed(event.sender_id):
            return
        LOG.info("callback: from=%s data=%r msg_id=%s", event.sender_id,
                 event.data, event.message_id)
        raw = event.data
        data = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
        action, _, user = data.partition(":")

        if action == "snap":
            peer = await self.callback_peer(event)
            if peer.input_peer() is None:
                return
            u = norm_user(user)
            if u is None:
                await event.answer("⚠️ Invalid user")
                return
            await event.answer("📸 Sending snapshot…")
            self.spawn(self.send_snap(peer, u))
            return

        if action == "stopc":
            key = "stop:" + user
            now = time.monotonic()
            with self.mu:
                first = key not in self.confirms or now - self.confirms[key] > 60
                if first:
                    self.confirms[key] = now
                else:
                    self.confirms.pop(key, None)
            if first:
                await event.answer(f"⚠️ Press again to confirm stopping @{user}")
                return
            if self.rec.stop(user):
                await event.answer(f"🛑 Stopped @{user}")
            else:
                await event.answer(f"ℹ️ @{user} was not recording")

    async def set_commands(self) -> None:
        try:
            await self.client(
                functions.bots.SetBotCommandsRequest(
                    scope=types.BotCommandScopeDefault(),
                    lang_code="",
                    commands=[
                        types.BotCommand("rec", "📼 Record current live"),
                        types.BotCommand("stop", "🛑 Stop recording"),
                        types.BotCommand("snap", "📸 Snapshot a recording"),
                        types.BotCommand("watchlist", "📋 Show the watchlist"),
                        types.BotCommand("addwatch", "➕ Add a user to the watchlist"),
                        types.BotCommand("removewatch", "🗑 Remove a user from the watchlist"),
                        types.BotCommand("status", "📡 Recording status"),
                        types.BotCommand("help", "❓ All commands"),
                    ],
                )
            )
        except Exception as exc:  # noqa: BLE001
            LOG.warning("set bot commands: %s", exc)

    # -- background loops ------------------------------------------------------

    async def _check_watchlist_once(self) -> list[str]:
        """One pass over the watchlist; returns usernames whose recording started."""
        started: list[str] = []
        blocked = 0
        checked = 0
        for user in self.watch.list():
            peer = self.watch.peer(user)
            if (
                peer is None
                or peer.input_peer() is None
                or self.rec.is_busy(user)
                or self.rec.cooling_down(user)
            ):
                continue
            if checked:
                # Space requests out; firing 16 checks back-to-back gets the
                # IP rate-limited (http 403) by TikTok.
                await asyncio.sleep(2.0)
            checked += 1
            try:
                info = await asyncio.wait_for(self.tiktok.check_live(user), timeout=30)
                blocked = 0
                if info.live:
                    stream, _title = await asyncio.wait_for(
                        self.tiktok.get_stream(info.room_id), timeout=30
                    )
                    if stream is not None:
                        error = await self.rec.start(user, stream, peer)
                        if error is None:
                            started.append(user)
                            await self.say(
                                peer, f"⏺ @{user} is live — recording started."
                            )
                        else:
                            LOG.warning("watch start %s: %s", user, error)
            except TikTokRestricted as exc:
                blocked = 0
                LOG.warning("watch check %s: %s", user, exc)
            except Exception as exc:  # noqa: BLE001 - keep the poller alive
                text = str(exc)
                if "403" in text or "429" in text:
                    blocked += 1
                    if blocked >= 2:
                        LOG.warning(
                            "watch check: TikTok rate-limited (403) — stopping this pass, will retry next round"
                        )
                        break
                else:
                    blocked = 0
                LOG.warning("watch check %s: %s", user, exc)
        return started

    async def poll_watchlist(self, interval: int) -> None:
        while True:
            await self._check_watchlist_once()
            await asyncio.sleep(max(1, interval))

    async def deliver_loop(self) -> None:
        while True:
            done = await self.rec.done.get()
            self.spawn(self.deliver(done))

    async def deliver(self, done: RecordDone) -> None:
        peer = done.peer
        if peer.input_peer() is None:
            LOG.warning("%s: no delivery chat stored; run /watch again", done.user)
            return
        if not file_exists(done.file) or file_size(done.file) == 0:
            LOG.info("%s: nothing recorded%s", done.user,
                     f" ({done.error})" if done.error else "")
            if done.error is not None and is_disk_full(-1, str(done.error)):
                await self.say(
                    peer, f"⚠️ @{done.user} recording stopped because the disk is full"
                )
            drop_local([done.file])
            return
        if done.error is not None and not done.stopped and is_disk_full(-1, str(done.error)):
            await self.say(
                peer,
                f"⚠️ @{done.user} recording stopped because the disk is full — sending the partial video now",
            )

        dur = done.dur
        try:
            probe = await asyncio.to_thread(probe_duration, done.file)
            if probe > 0:
                dur = probe
        except Exception:  # noqa: BLE001
            pass
        size = file_size(done.file)
        video = is_video_file(done.file)
        parts: list[str] = [done.file]
        if video:
            try:
                parts = await asyncio.to_thread(split_video, done.file, self.max_part)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("%s: split failed, sending whole file: %s", done.user, exc)

        items: list[OutItem] = []
        for part in parts:
            try:
                p_dur = await asyncio.to_thread(probe_duration, part)
            except Exception:  # noqa: BLE001
                p_dur = 0.0
            w, h = await asyncio.to_thread(probe_dims, part)
            items.append(OutItem(path=part, dur=p_dur, w=w, h=h, doc=not video))
        preview = ""
        if video:
            # Split parts are remuxed with zero-based timestamps, while the
            # original long capture can have broken ones. Seeking in that file
            # produced blank collage frames; prefer a playable part.
            preview_source = parts[0] if len(parts) > 1 else done.file
            try:
                preview = await asyncio.to_thread(make_collage, preview_source)
                items.append(OutItem(path=preview, photo=True))
            except Exception as exc:  # noqa: BLE001
                LOG.warning("%s: preview failed: %s", done.user, exc)
                preview = ""

        info = CapInfo(user=done.user, size=size, dur=dur, parts=len(parts))
        try:
            await self.send_items(peer, items, info)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("%s: delivery failed: %s", done.user, exc)
            await self.say(peer, f"❌ Upload failed for #{done.user}: {exc}")
            return
        # Delete files after sending based on config (default: don't delete)
        if DELETE_AFTER_SEND:
            drop_local([done.file, *parts, preview])

    async def upload_big_parallel(
        self, path: str, part_size: int = 512 * 1024, workers: int = 2
    ) -> Any:
        """Stream a big file to Telegram with two parallel 512 KB workers.

        Mirrors the Go bot's uploader.WithThreads(2) without holding more than
        a few chunks in RAM.
        """
        size = file_size(path)
        file_id = helpers.generate_random_long()
        part_count = (size + part_size - 1) // part_size
        name = os.path.basename(path)
        indexes = itertools.count()

        def read_part(handle: Any, index: int) -> bytes:
            handle.seek(index * part_size)
            return handle.read(part_size)

        async def worker(handle: Any) -> None:
            while True:
                index = next(indexes)
                if index >= part_count:
                    return
                chunk = await asyncio.to_thread(read_part, handle, index)
                request = functions.upload.SaveBigFilePartRequest(
                    file_id, index, part_count, chunk
                )
                for attempt in range(2):
                    try:
                        await self.client(request)
                        break
                    except Exception:  # noqa: BLE001 - retry one part
                        if attempt == 1:
                            raise
                        await asyncio.sleep(1)

        handles = [open(path, "rb") for _ in range(max(1, workers))]
        try:
            await asyncio.gather(*(worker(handle) for handle in handles))
        finally:
            for handle in handles:
                handle.close()
        return types.InputFileBig(file_id, part_count, name)

    async def upload_with_retry(self, path: str) -> Any:
        last: Optional[BaseException] = None
        # Telegram treats >10 MB as a "big" upload (no MD5 needed), so those
        # can be split across workers. Smaller files use Telethon's uploader.
        big = file_size(path) > 10 * 1024 * 1024
        for _ in range(2):
            try:
                if big:
                    return await self.upload_big_parallel(path)
                return await self.client.upload_file(path, part_size_kb=512)
            except Exception as exc:  # noqa: BLE001
                last = exc
                await asyncio.sleep(3)
        raise RuntimeError(str(last))

    @staticmethod
    def media_for(item: OutItem, uploaded: Any) -> Any:
        if item.photo:
            return types.InputMediaUploadedPhoto(uploaded)
        filename = os.path.basename(item.path)
        if item.doc:
            return types.InputMediaUploadedDocument(
                file=uploaded,
                mime_type="application/octet-stream",
                attributes=[types.DocumentAttributeFilename(filename)],
                force_file=True,
            )
        return types.InputMediaUploadedDocument(
            file=uploaded,
            mime_type="video/mp4",
            attributes=[
                types.DocumentAttributeVideo(
                    duration=item.dur, w=item.w, h=item.h, supports_streaming=True
                ),
                types.DocumentAttributeFilename(filename),
            ],
        )

    async def send_items(self, peer: Peer, items: list[OutItem], info: CapInfo) -> None:
        ip = peer.input_peer()
        if ip is None:
            raise RuntimeError("no valid delivery chat")
        # The caption belongs to the first video only. If the preview lands in
        # its own album (more than 9 parts), it must not get "Part N/N".
        first_video = next((i for i, item in enumerate(items) if not item.photo), -1)
        for start in range(0, len(items), ALBUM_MAX):
            chunk = items[start:start + ALBUM_MAX]
            part_no = 1 + sum(1 for item in items[:start] if not item.photo)
            media: list[Any] = []
            captions: list[str] = []
            for i, item in enumerate(chunk):
                uploaded = await self.upload_with_retry(item.path)
                cap = (
                    caption(info.user, info.size, info.dur, part_no, info.parts)
                    if start + i == first_video else ""
                )
                media.append(self.media_for(item, uploaded))
                captions.append(cap)
            last: Optional[BaseException] = None
            for _ in range(2):
                try:
                    await self.client.send_file(
                        ip, media, caption=captions, parse_mode=None
                    )
                    last = None
                    break
                except Exception as exc:  # noqa: BLE001
                    last = exc
                    await asyncio.sleep(3)
            if last is not None:
                raise RuntimeError(str(last))



def load_api(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError) as exc:
        LOG.warning("config: %s", exc)
        return {}


def env_or(key: str, fallback: str) -> str:
    return os.environ.get(key) or fallback


def parse_args(cfg: dict) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="TikTok Live Recorder (Telethon port)")
    p.add_argument("-token", "--token", default=env_or("TELEGRAM_BOT_TOKEN", str(cfg.get("token") or "")))
    p.add_argument("-apiid", "--apiid", type=int,
                   default=int(env_or("TELEGRAM_API_ID", str(cfg.get("api_id") or 0)) or 0))
    p.add_argument("-apihash", "--apihash",
                   default=env_or("TELEGRAM_API_HASH", str(cfg.get("api_hash") or "")))
    p.add_argument("-dir", "--dir", default=str(RECORDINGS))
    p.add_argument("-state", "--state", default=str(WATCHLIST_FILE))
    p.add_argument("-statedir", "--statedir", default=str(STATE),
                   help="Telethon session directory (separate from the Go bot)")
    p.add_argument("-sessionid", "--sessionid", default="")
    p.add_argument("-cookies", "--cookies",
                   default=env_or("TIKTOK_COOKIES", ""),
                   help="Cookie header, Netscape cookies.txt or cookies.json "
                        "(default: ./cookies.json when present; needed for "
                        "login/age-restricted lives)")
    p.add_argument("-interval", "--interval", type=int, default=180)
    p.add_argument("-partmb", "--partmb", type=int, default=0)
    p.add_argument("-allow", "--allow", default="")
    args = p.parse_args()
    try:
        args.apiid = int(args.apiid)
    except (TypeError, ValueError):
        args.apiid = 0
    return args


async def run(args: argparse.Namespace) -> None:
    if not args.token or not args.apiid or not args.apihash:
        raise SystemExit(
            "missing Telegram credentials: put token, api_id, api_hash in "
            + str(CONFIG_FILE)
        )
    Path(args.dir).mkdir(parents=True, exist_ok=True)
    Path(args.statedir).mkdir(parents=True, exist_ok=True)

    tiktok = TikTokClient(args.sessionid, args.cookies or default_cookie_source())
    await tiktok.start()
    recorder = Recorder(args.dir, headers=tiktok.stream_headers())
    watch = Watchlist(args.state)
    client = TelegramClient(
        str(Path(args.statedir) / "tiktok"), args.apiid, args.apihash
    )
    app = App(
        client=client,
        tiktok=tiktok,
        recorder=recorder,
        watchlist=watch,
        allow=allow_set(args.allow),
        max_part=part_limit(args.partmb),
    )
    app.register()

    await client.start(bot_token=args.token)
    for session_file in Path(args.statedir).glob("tiktok.session*"):
        try:
            session_file.chmod(0o600)
        except OSError:
            pass
    me = await client.get_me()
    LOG.info(
        "bot @%s running — recordings in %s, %d watchlist user(s)",
        getattr(me, "username", None), args.dir, len(watch.list()),
    )
    await app.set_commands()
    await asyncio.to_thread(recorder.recover_stale, timedelta(minutes=2))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError, ValueError):
            pass
    tasks = [
        asyncio.create_task(app.deliver_loop()),
        asyncio.create_task(app.poll_watchlist(args.interval)),
        asyncio.create_task(client.run_until_disconnected()),
        asyncio.create_task(stop.wait()),
    ]
    try:
        await asyncio.wait(tasks[2:], return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await recorder.cancel_all()
        for task in list(app.background):
            task.cancel()
        await tiktok.close()
        await client.disconnect()


def main() -> None:
    setup_logging()
    cfg = load_api(CONFIG_FILE)
    asyncio.run(run(parse_args(cfg)))


if __name__ == "__main__":
    main()