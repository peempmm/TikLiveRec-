"""Recorder (ffmpeg capture) and media helpers."""

from __future__ import annotations

import asyncio
import glob
import math
import os
import shutil
import subprocess
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Iterable, Optional

import aiohttp

from .config import (
    COLLAGE_CELL_SCALE,
    LIVE_HEADERS,
    LIVE_UA,
    PREVIEW_FRAME_SCALE,
)
from .log import LOG
from .models import Peer, RecordDone, Running, Stream
from .TikTok import master_variants
from .util import norm_user

# Do not start a new capture when less than this much space is free.
MIN_FREE_BYTES = 50 * 1024 * 1024


def is_disk_full(rc: int, detail: str = "") -> bool:
    # ffmpeg exits with -ENOSPC, which the shell reports as 256 - 28 = 228.
    return (rc == 228 or "No space left on device" in detail
            or "disk full" in detail.lower())


def is_expired_stream(text: str) -> bool:
    return "404" in text or "Not Found" in text


def file_exists(path: str) -> bool:
    return os.path.isfile(path)


def file_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def ext_of(path: str) -> str:
    return os.path.splitext(path)[1].lower()


def media_output(raw: str) -> str:
    return raw[: -len(ext_of(raw))] + ".mp4" if ext_of(raw) else raw + ".mp4"


def is_video_file(path: str) -> bool:
    return ext_of(path) in (".mp4", ".mov", ".m4v")


def ffprobe_run(args: list[str], timeout: int = 30) -> str:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("ffprobe not found in PATH")
    result = subprocess.run(
        [ffprobe, *args], capture_output=True, text=True, timeout=timeout, check=True
    )
    return result.stdout.strip()


def probe_duration(path: str) -> float:
    out = ffprobe_run(["-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path])
    return float(out)


def probe_video_codec(path: str) -> str:
    try:
        return ffprobe_run(
            ["-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=codec_name", "-of", "csv=p=0", path]
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


def probe_dims(path: str) -> tuple[int, int]:
    try:
        out = ffprobe_run(
            ["-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height", "-of", "csv=p=0:s=x", path]
        )
        w, h = out.splitlines()[0].split("x", 1)
        return int(w), int(h)
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0, 0


def ffmpeg_run(args: list[str], timeout: int = 60) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH")
    subprocess.run([ffmpeg, *args], capture_output=True, timeout=timeout, check=True)


def finalize_stream(src: str) -> str:
    """Remux/finish a video file so it can be safely delivered.

    If an .mp4 output already exists and is newer than src, return it.
    Otherwise use ffmpeg to copy-stream remux with faststart.
    """
    ffmpeg = shutil.which("ffmpeg")
    out = media_output(src)
    if file_exists(out):
        try:
            # If the output is newer or same age as source, keep it.
            if os.path.getmtime(out) >= os.path.getmtime(src):
                return out
        except OSError:
            pass
    if not ffmpeg:
        # No ffmpeg available – return the source as-is; caller must handle.
        return src
    # Remuxing duplicates the file; skip instead of filling the disk.
    try:
        free = shutil.disk_usage(os.path.dirname(out) or ".").free
        if free < os.path.getsize(src) + MIN_FREE_BYTES:
            LOG.warning("finalize skipped, low disk space: %s", src)
            return src
    except OSError:
        return src
    hvc = ["-tag:v", "hvc1"] if probe_video_codec(src) == "hevc" else []
    copy_args = ["-y", "-loglevel", "error", "-i", src, "-c", "copy",
                 "-movflags", "+faststart", "-avoid_negative_ts", "make_zero",
                 *hvc]
    audio_args = ["-y", "-loglevel", "error", "-i", src,
                  "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy",
                  "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                  "-avoid_negative_ts", "make_zero", *hvc]
    tmp = out + ".finishing"
    ok = False
    attempts = [
        (copy_args, 300),
        (["-fflags", "+genpts", "-err_detect", "ignore_err",
          *copy_args], 300),
        # Corrupt ADTS audio frames break stream-copy; re-encode audio only.
        (audio_args, 1200),
    ]
    for run_args, timeout in attempts:
        try:
            ffmpeg_run([*run_args, "-f", "mp4", tmp], timeout=timeout)
            ok = True
            break
        except (OSError, subprocess.SubprocessError) as exc:
            LOG.warning("finalize attempt failed for %s: %s", src, exc)
            if file_exists(tmp):
                os.remove(tmp)
    if not ok:
        return src
    # Atomically replace the original file.
    try:
        os.replace(tmp, out)
    except OSError:
        pass
    return out


def human_size(n: int) -> str:
    k = 1024
    if n >= k * k * k:
        return f"{n / k / k / k:.2f} GB"
    if n >= k * k:
        return f"{n / k / k:.1f} MB"
    if n >= k:
        return f"{n / k:.0f} KB"
    return f"{n} B"

def drop_local(paths: Iterable[str]) -> None:
    for path in set(paths):
        if path and file_exists(path):
            try:
                os.remove(path)
            except OSError as exc:
                LOG.warning("remove delivered file %s: %s", path, exc)


def fmt_dur(dur: float) -> str:
    total = int(round(dur))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m {s:02d}s"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def caption(user: str, size: int, dur: float, part: int, parts: int) -> str:
    text = (
        f"🎥 #{user} — Live Recording\n"
        f"⏱ Time: {fmt_dur(dur)}\n"
        f"📦 Size: {human_size(size)}"
    )
    if parts > 1:
        text += f"\n📎 Part {part}/{parts}"
    return text


def part_limit(mb: int) -> int:
    return (mb << 20) if mb > 0 else (1900 << 20)



class Recorder:
    def __init__(self, directory: str, headers: Optional[dict[str, str]] = None):
        self.dir = directory
        self.ffmpeg = shutil.which("ffmpeg")
        self.headers = dict(headers) if headers else LIVE_HEADERS.copy()
        self.done: asyncio.Queue[RecordDone] = asyncio.Queue(maxsize=32)
        self.mu = threading.Lock()
        self.active: dict[str, Running] = {}
        self.starting: set[str] = set()
        self.last_base: dict[str, float] = {}
        self.watchers: set[asyncio.Task] = set()

    def is_recording(self, user: str) -> bool:
        with self.mu:
            return user in self.active

    def is_busy(self, user: str) -> bool:
        """Recording or currently waiting for the stream to become ready."""
        with self.mu:
            return user in self.active or user in self.starting

    def active_users(self) -> list[tuple[str, float]]:
        """Return (user, wall-clock start time) for the status display."""
        with self.mu:
            out = [(u, r.wall or r.started) for u, r in self.active.items()]
        return sorted(out)

    def cooling_down(self, user: str) -> bool:
        with self.mu:
            last = self.last_base.get(user)
        return last is not None and (time.monotonic() - last) < 20

    def snapshot(self, user: str) -> Optional[str]:
        """Copy the in-progress raw file so it can be finalized and sent."""
        with self.mu:
            run = self.active.get(user)
            if run is None:
                return None
            raw = run.raw
        stem, ext = os.path.splitext(raw)
        tmp = f"{stem}-snap-{time.strftime('%H%M%S')}{ext}"
        try:
            shutil.copyfile(raw, tmp)
        except OSError:
            return None
        return tmp

    async def _wait_playlist(self, url: str, timeout: float = 25.0) -> None:
        """The HLS playlist 404s for a while right after a room goes live."""
        deadline = time.monotonic() + timeout
        delay = 0.5
        status: Any = "error"
        async with aiohttp.ClientSession(headers=self.headers) as session:
            while True:
                try:
                    async with session.get(
                        url, timeout=aiohttp.ClientTimeout(total=5)
                    ) as resp:
                        status = resp.status
                        if status == 200:
                            text = await resp.text(errors="replace")
                            # Verify that a variant playlist is already served,
                            # otherwise ffmpeg will die with 404 right after starting.
                            if await self._playlist_ready(session, url, text):
                                return
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    status = "error"
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"stream not ready after {int(timeout)}s (http {status})"
                    )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 3.0)

    @staticmethod
    async def _playlist_ready(
        session: aiohttp.ClientSession, base_url: str, master_text: str
    ) -> bool:
        """Check that a variant of an HLS master playlist is already served.

        The master can answer 200 while the variant still 404s; ffmpeg then
        dies with "Server returned 404 Not Found" right after starting.
        """
        from urllib.parse import urljoin

        variants = master_variants(master_text)
        if not variants:
            # No EXT-X-STREAM-INF -> it's a media playlist; assume ready.
            return True
        for variant in variants[:8]:
            try:
                full = urljoin(base_url, variant)
                async with session.get(
                    full, timeout=aiohttp.ClientTimeout(total=5)
                ) as resp:
                    if resp.status == 200:
                        return True
            except (aiohttp.ClientError, asyncio.TimeoutError):
                continue
        return False

    async def start(self, user: str, stream: Stream, peer: Peer) -> Optional[str]:
        if not self.ffmpeg:
            return "ffmpeg not found in PATH"
        with self.mu:
            if user in self.active or user in self.starting:
                return f"{user} is already recording"
            self.starting.add(user)
            self.last_base[user] = time.monotonic()
        try:
            if ".m3u8" in stream.url:
                try:
                    await self._wait_playlist(stream.url)
                except RuntimeError as exc:
                    LOG.warning("wait playlist timeout for %s: %s — continuing to start ffmpeg anyway", user, exc)
            os.makedirs(self.dir, exist_ok=True)
            free = shutil.disk_usage(self.dir).free
            if free < MIN_FREE_BYTES:
                return (f"disk is full ({free >> 20} MB free) — "
                        "remove old files in asset/recordings")
            ext = "flv" if stream.ext == "flv" else "ts"
            raw = os.path.join(
                self.dir, user,
                f"{user}-{time.strftime('%Y%m%d-%H%M%S')}.{ext}",
            )
            os.makedirs(os.path.dirname(raw), exist_ok=True)
            args = ["-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                    "-user_agent", LIVE_UA,
                    "-reconnect", "1", "-reconnect_streamed", "1",
                    "-reconnect_on_http_error", "403,404,502,503,504",
                    "-reconnect_delay_max", "5",
                    "-i", stream.url, "-c", "copy"]
            args += ["-f", "mpegts", raw] if ext == "ts" else ["-f", "flv", raw]
            try:
                errf = open(raw + ".ffmpeg.log", "wb")
            except OSError:
                errf = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    self.ffmpeg, *args,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=errf if errf is not None else asyncio.subprocess.DEVNULL,
                )
            except OSError as exc:
                if errf is not None:
                    errf.close()
                return str(exc)
            run = Running(
                proc=proc, started=time.monotonic(), raw=raw, peer=peer,
                wall=time.time(), errf=errf,
            )
            with self.mu:
                self.active[user] = run
            task = asyncio.create_task(self._watch(user, run))
            self.watchers.add(task)
            task.add_done_callback(self.watchers.discard)
            return None
        finally:
            with self.mu:
                self.starting.discard(user)

    async def _watch(self, user: str, run: Running) -> None:
        try:
            rc = await run.proc.wait()
        except Exception as exc:  # noqa: BLE001
            rc = -1
            LOG.warning("%s: ffmpeg wait failed: %s", user, exc)
        if run.errf is not None:
            run.errf.close()
            run.errf = None
        with self.mu:
            current = self.active.pop(user, None)
        if current is None:
            return
        error: Optional[BaseException] = None
        if rc != 0 and not run.stopped:
            detail = ""
            try:
                text = Path(run.raw + ".ffmpeg.log").read_text(
                    encoding="utf-8", errors="replace"
                )
                lines = [ln for ln in text.splitlines() if ln.strip()]
                detail = " | ".join(lines[-3:])
            except OSError:
                pass
            if is_disk_full(rc, detail):
                error = RuntimeError("disk full (no space left on device)")
            else:
                error = RuntimeError(
                    f"ffmpeg exited with {rc}" + (f": {detail}" if detail else "")
                )
        try:
            os.remove(run.raw + ".ffmpeg.log")
        except OSError:
            pass
        if error:
            LOG.warning("%s: ffmpeg stopped by error: %s", user, error)
        dur = time.monotonic() - run.started
        try:
            file = await asyncio.to_thread(finalize_stream, run.raw)
        except Exception as exc:  # noqa: BLE001 - deliver the raw file instead
            LOG.warning("%s: finalize failed: %s", user, exc)
            file = run.raw
        if file != run.raw:
            try:
                os.remove(run.raw)
            except OSError:
                pass
        await self.done.put(
            RecordDone(user=user, peer=run.peer, file=file, dur=dur,
                       error=error, stopped=run.stopped)
        )

    def stop(self, user: str) -> bool:
        with self.mu:
            run = self.active.get(user)
            if run is None:
                return False
            run.stopped = True
        try:
            run.proc.terminate()
        except ProcessLookupError:
            pass
        return True

    async def cancel_all(self) -> None:
        with self.mu:
            runs = list(self.active.values())
            watchers = list(self.watchers)
        for run in runs:
            run.stopped = True
            try:
                run.proc.terminate()
            except ProcessLookupError:
                pass
        # Let the watchers finalize the partial files instead of leaving raw
        # .ts/.flv orphans behind.
        if watchers:
            await asyncio.gather(
                *(asyncio.wait_for(task, timeout=8) for task in watchers),
                return_exceptions=True,
            )

    def recover_stale(self, min_age: timedelta) -> None:
        try:
            entries = list(os.scandir(self.dir))
        except OSError:
            return
        now = time.time()
        for entry in entries:
            if not entry.is_dir() or norm_user(entry.name) is None:
                continue
            try:
                files = list(os.scandir(entry.path))
            except OSError:
                continue
            for f in files:
                raw = f.path
                if ext_of(raw) not in (".ts", ".flv"):
                    continue
                try:
                    age = now - f.stat().st_mtime
                except OSError:
                    continue
                if age > min_age.total_seconds():
                    try:
                        out = finalize_stream(raw)
                    except Exception as exc:  # noqa: BLE001
                        LOG.warning("recover %s: %s", raw, exc)
                        continue
                    if out != raw:
                        try:
                            os.remove(raw)
                        except OSError:
                            pass




def collage_frames(ffmpeg: str, video: str, out: str, dur: float) -> None:
    directory = out + ".frames"
    os.makedirs(directory, exist_ok=True)
    try:
        cells = 12
        for i in range(cells):
            ts = dur * (i + 0.5) / cells
            dst = os.path.join(directory, f"{i}.jpg")
            ffmpeg_run(
                ["-hide_banner", "-loglevel", "error", "-y",
                 "-ss", f"{ts:.3f}", "-i", video, "-frames:v", "1",
                 "-vf", COLLAGE_CELL_SCALE, "-q:v", "3", "-threads", "1", dst],
                timeout=60,
            )
        ffmpeg_run(
            ["-hide_banner", "-loglevel", "error", "-y",
             "-pattern_type", "glob", "-i", os.path.join(directory, "*.jpg"),
             "-vf", "tile=3x4:margin=4:padding=4,scale=1080:1920",
             "-frames:v", "1", "-q:v", "3", "-threads", "1", out],
            timeout=60,
        )
    finally:
        shutil.rmtree(directory, ignore_errors=True)


# ---------------------------------------------------------------------------
# Media helper: split video
# ---------------------------------------------------------------------------

def make_collage(video: str) -> str:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH")
    out = os.path.splitext(video)[0] + ".preview.jpg"
    if file_exists(out):
        return out
    try:
        dur = probe_duration(video)
        if dur > 0:
            collage_frames(ffmpeg, video, out, dur)
            if file_exists(out):
                return out
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    if file_exists(out):
        os.remove(out)
    try:
        ffmpeg_run(
            ["-hide_banner", "-loglevel", "error", "-y", "-ss", "1",
             "-i", video, "-frames:v", "1", "-vf", PREVIEW_FRAME_SCALE,
             "-q:v", "3", "-threads", "1", out],
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        if file_exists(out):
            os.remove(out)
        raise RuntimeError(f"could not make a preview for {os.path.basename(video)}")
    if not file_exists(out):
        raise RuntimeError(f"could not make a preview for {os.path.basename(video)}")
    return out


def split_video(src: str, max_bytes: int, depth: int = 0) -> list[str]:
    st = os.stat(src)
    if st.st_size <= max_bytes:
        return [src]
    if depth >= 3:
        raise ValueError(
            f"{os.path.basename(src)} is still larger than "
            f"{human_size(max_bytes)} after {depth} splits"
        )
    try:
        dur = probe_duration(src)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ValueError(f"need ffprobe duration to split: {exc}") from None
    if dur <= 0:
        raise ValueError("need ffprobe duration to split")
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not found in PATH")
    parts = max(2, math.ceil(st.st_size / (max_bytes * 0.9)))
    seg = dur / parts
    directory = os.path.dirname(src)
    base = os.path.splitext(os.path.basename(src))[0]
    pattern = os.path.join(directory, base + ".part%03d.mp4")
    try:
        ffmpeg_run(
            ["-hide_banner", "-loglevel", "error", "-y", "-i", src,
             "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-f", "segment",
             "-threads", "1", "-segment_time", f"{seg:.3f}",
             "-reset_timestamps", "1", pattern],
            timeout=600,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"ffmpeg split failed: {exc}") from exc
    produced = sorted(glob.glob(os.path.join(directory, base + ".part*.mp4")))
    if not produced:
        raise RuntimeError(f"ffmpeg produced no parts for {os.path.basename(src)}")
    out: list[str] = []
    for p in produced:
        if file_size(p) > max_bytes:
            try:
                subs = split_video(p, max_bytes, depth + 1)
            except Exception:  # noqa: BLE001 - send the oversize part rather than losing it
                subs = []
            if subs:
                os.remove(p)
                out.extend(subs)
                continue
        out.append(p)
    return out
