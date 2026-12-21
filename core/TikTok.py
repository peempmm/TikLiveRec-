"""TikTok web API client and response parsers."""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any, Iterable, Optional

import aiohttp

from .config import ASSET, LIVE_HEADERS, RESTRICTED_HINT
from .log import LOG
from .models import LiveInfo, Stream, UserInfo


def _cookies_from_netscape(text: str) -> dict[str, str]:
    """Parse a Netscape / curl cookie jar.

    HttpOnly cookies are written as '#HttpOnly_' comment lines by curl and
    browser extensions, and sessionid is usually HttpOnly, so those lines must
    be kept instead of skipped like normal comments.
    """
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.rstrip("\r")
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#") or not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) >= 7 and parts[5]:
            out[parts[5]] = parts[6]
    return out


def _cookies_from_json(text: str) -> dict[str, str]:
    """Parse cookies.json.

    Accepts {"name": "value"}, {"cookies": {...}} and browser-extension
    exports shaped like [{"name": ..., "value": ...}, ...].
    """
    try:
        doc = json.loads(text)
    except ValueError:
        return {}
    out: dict[str, str] = {}
    if isinstance(doc, dict):
        # Look for a "cookies" key first; fall back to the dict itself.
        source = doc.get("cookies") if isinstance(doc.get("cookies"), dict) else doc
        for name, value in source.items():
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                out[str(name)] = str(value)
    elif isinstance(doc, list):
        for item in doc:
            if not isinstance(item, dict):
                continue
            name, value = item.get("name"), item.get("value")
            if name and value is not None:
                out[str(name)] = str(value)
    return out


def _cookies_from_header(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in text.split(";"):
        if "=" in part:
            name, _, value = part.strip().partition("=")
            if name:
                out[name] = value.strip()
    return out


def load_cookies(raw: str) -> dict[str, str]:
    """Accept a raw Cookie header, a Netscape jar or a JSON cookie file.

    TikTok returns 4003110 for rooms that require login / age verification.
    Passing the whole browser cookie set fixes it; -sessionid alone often does
    not, because msToken/tt-target-idc/etc. are checked as well.

    Supported formats:
      - Raw header: "sessionid=...; msToken=...; tt-target-idc=..."
      - Netscape file (.txt, .cookie): domain\tflag\tpath\tsecure\texpiry\tname\tvalue
      - JSON file (cookies.json): {"sessionid": "...", "msToken": "..."}
      - JSON with "cookies" key: {"cookies": {"sessionid": "..."}}
      - Extension export: [{"name": "sessionid", "value": "..."}, ...]
    """
    raw = (raw or "").strip()
    if not raw:
        return {}
    text = raw
    if os.path.isfile(raw):
        try:
            text = Path(raw).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            LOG.warning("cookie file: %s", exc)
            return {}
    if text.lstrip().startswith(("{", "[")):
        return _cookies_from_json(text)
    if "\t" in text:
        # Netscape / curl cookie jar
        return _cookies_from_netscape(text)
    return _cookies_from_header(text)


def default_cookie_source() -> str:
    """First cookie source found: $TIKTOK_COOKIES, cookies.json, cookies.txt."""
    env = os.environ.get("TIKTOK_COOKIES", "").strip()
    if env:
        return env
    for name in ("cookies.json", "cookies.txt"):
        path = ASSET / name
        if path.is_file():
            return str(path)
    return ""


# ---------------------------------------------------------------------------
# TikTok HTTP client
# ---------------------------------------------------------------------------


class TikTokClient:
    def __init__(self, session_id: str = "", cookies: str = ""):
        self.session_id = session_id
        self.cookies = load_cookies(cookies or default_cookie_source())
        if session_id and session_id not in self.cookies:
            self.cookies["sessionid"] = session_id
        if self.cookies:
            LOG.info("loaded %d TikTok cookie(s)", len(self.cookies))
        else:
            LOG.warning("no TikTok cookies found - restricted lives may fail")
        self.session: Optional[aiohttp.ClientSession] = None

    def cookie_header(self) -> str:
        """Cookie header string built from the current cookie jar."""
        return "; ".join(f"{name}={value}" for name, value in self.cookies.items())

    def stream_headers(self) -> dict[str, str]:
        """Headers (incl. cookies) for direct HLS/stream requests."""
        headers = LIVE_HEADERS.copy()
        if self.cookies:
            headers["Cookie"] = self.cookie_header()
        return headers

    def _sync_cookie_header(self) -> None:
        """Apply the latest rotated cookies to the aiohttp session."""
        headers = getattr(self.session, "headers", None)
        if headers is not None and self.cookies:
            headers["Cookie"] = self.cookie_header()

    async def start(self) -> None:
        headers = self.stream_headers()
        self.session = aiohttp.ClientSession(
            headers=headers, timeout=aiohttp.ClientTimeout(total=30)
        )

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None

    async def _request(self, endpoint: str) -> tuple[int, bytes]:
        """Make an HTTP GET request with retry and cookie rotation.

        Returns (status, body_bytes). On success status==200.
        Rotates cookies from response Set-Cookie headers for subsequent requests.
        """
        assert self.session is not None, "TikTokClient not started"
        delay = 0.5
        last_status = 0
        for attempt in range(4):
            try:
                async with self.session.get(endpoint) as resp:
                    last_status = resp.status
                    # Collect any new cookies set by the server
                    fresh = getattr(resp, "cookies", {}) or {}
                    changed = False
                    for name, morsel in fresh.items():
                        value = getattr(morsel, "value", morsel)
                        if value and name not in ("sessionid",):
                            # Keep refreshed cookies (msToken, ttwid, etc.)
                            new_value = str(value)
                            if self.cookies.get(str(name)) != new_value:
                                self.cookies[str(name)] = new_value
                                changed = True
                    if changed:
                        self._sync_cookie_header()
                    body = await resp.read()
                    return resp.status, body
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_status = 0
                LOG.debug("request %s attempt %d failed: %s", endpoint, attempt + 1, exc)
            # Rate-limit back-off
            if attempt < 3:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 5.0)
        return last_status, b""

    async def get(self, endpoint: str) -> bytes:
        status, body = await self._request(endpoint)
        if status == 200:
            return body
        if status in (403, 429):
            # TikTok rate-limits bursts; back off once (retrying repeatedly
            # only extends the block).
            await asyncio.sleep(2.0)
            status, body = await self._request(endpoint)
            if status == 200:
                return body
        if status != 200:
            raise RuntimeError(f"http {status}")
        return body

    @staticmethod
    def _room_endpoint(username: str) -> str:
        from urllib.parse import quote

        return (
            "https://www.tiktok.com/api-live/user/room/"
            "?aid=1988&sourceType=54&uniqueId=" + quote(username, safe="")
        )

    async def request(self, endpoint: str) -> tuple[int, bytes]:
        assert self.session is not None, "TikTokClient not started"
        async with self.session.get(endpoint) as resp:
            body = await resp.read()
            return resp.status, body

    async def check_live(self, username: str) -> LiveInfo:
        """Check if a user is live, returning LiveInfo.

        Tries the webcast API first, then falls back to scraping the live page.
        Handles 4003110 (restricted) by trying the live page scrape.
        """
        api_info: Optional[LiveInfo] = None
        api_err: Optional[BaseException] = None
        try:
            body = await self.get(self._room_endpoint(username))
            api_info = parse_live_api(body)
        except (ValueError, RuntimeError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            api_err = exc
        if api_info is not None and api_info.live:
            return api_info

        # On 403/429 (rate limit) do not fire more requests at the HTML page:
        # the extra calls only keep the block active.
        if isinstance(api_err, RuntimeError) and any(
            token in str(api_err) for token in ("403", "429")
        ):
            raise RuntimeError(f"api: {api_err}; live page: skipped (rate limited)")

        # Fallback: scrape the public live page (may work even when API returns
        # 4003110 because it doesn't require the same cookie set)
        html_info: Optional[LiveInfo] = None
        html_err: Optional[BaseException] = None
        try:
            page = await self.get(
                "https://www.tiktok.com/@" + username + "/live"
            )
            html_info = parse_live_html(page.decode("utf-8", errors="replace"))
        except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            html_err = exc
        if html_info is not None and (html_info.live or html_info.room_id):
            return html_info
        if api_info is not None:
            return api_info  # both inconclusive: trust the API's offline answer
        raise RuntimeError(f"api: {api_err}; live page: {html_err}")

    async def check_user(self, username: str) -> UserInfo:
        try:
            body = await self.get(self._room_endpoint(username))
            doc = json.loads(body)
            found = (((doc.get("data") or {}).get("user") or {}).get("uniqueId")) if isinstance(doc, dict) else None
            if found and str(found).lower() == username.lower():
                avatar = str(
                    ((doc.get("data") or {}).get("user") or {}).get("avatarMedium") or ""
                )
                return UserInfo(exists=True, avatar=avatar)
        except (ValueError, RuntimeError, aiohttp.ClientError, asyncio.TimeoutError, AttributeError):
            pass
        # Fallback: just check if the profile page exists.  Use the low-level
        # request helper because get() returns only the body, not the status.
        try:
            status, _ = await self._request("https://www.tiktok.com/@" + username)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"could not verify @{username}: {exc}") from None
        if status == 200:
            return UserInfo(exists=True)
        if status == 404:
            return UserInfo()
        raise RuntimeError(
            f"could not verify (http {status}) — try again or pass -cookies from a logged-in browser"
        )

    async def get_stream(self, room_id: int) -> tuple[Stream, str]:
        if not room_id:
            raise ValueError("missing room id")
        body = await self.get(
            "https://webcast.tiktok.com/webcast/room/info/"
            f"?aid=1988&room_id={room_id}&enter_from=web_livestream"
        )
        try:
            doc = json.loads(body)
        except ValueError:
            raise ValueError("room info is not JSON (bot check?)") from None
        data = ((doc.get("data") or {}) if isinstance(doc, dict) else {})
        if not isinstance(data, dict):
            data = {}
        title = str(data.get("title") or "")
        sdk = (((data.get("live_core_sdk_data") or {}).get("pull_data") or {}).get("stream_data") or "")
        if sdk:
            url, ext, _ = parse_stream_data(str(sdk))
            if url:
                return Stream(url, ext), title
        stream_url = data.get("stream_url") or {}
        if not isinstance(stream_url, dict):
            stream_url = {}
        if stream_url.get("hls_pull_url"):
            return Stream(str(stream_url["hls_pull_url"]), "mp4"), title
        flv = pick_flv(stream_url.get("flv_pull_url"))
        if flv:
            return Stream(flv, "flv"), title
        if stream_url.get("rtmp_pull_url"):
            return Stream(str(stream_url["rtmp_pull_url"]), "flv"), title
        if is_restricted(doc):
            raise TikTokRestricted(RESTRICTED_HINT)
        raise ValueError(f"no stream url for room {room_id}")

    @staticmethod
    def get_stream_headers() -> dict[str, str]:
        """Return HTTP headers used for direct stream requests."""
        return LIVE_HEADERS.copy()



def first_digits(values: Iterable[Any]) -> str:
    for raw in values:
        if raw is None:
            continue
        text = raw if isinstance(raw, str) else json.dumps(raw)
        m = re.search(r"\d+", text)
        if m:
            return m.group(0)
    return ""


def sdk_vcodec(s: str) -> str:
    if not s:
        return ""
    try:
        doc = json.loads(s)
    except ValueError:
        return ""
    return str(doc.get("VCodec") or "") if isinstance(doc, dict) else ""


def parse_stream_data(encoded: str) -> tuple[str, str, int]:
    """Parse the stream_data JSON from a webcast room info response.

    Returns (url, ext, room_id). Falls back to empty strings/0 when data is
    missing or malformed.
    """
    if not encoded:
        return "", "", 0
    try:
        doc = json.loads(encoded)
    except ValueError:
        return "", "", 0
    if not isinstance(doc, dict):
        return "", "", 0
    common = doc.get("common") or {}
    try:
        room_id = int(common.get("room_id") or 0)
    except (TypeError, ValueError):
        room_id = 0
    data = doc.get("data") or {}
    if not isinstance(data, dict):
        return "", "", room_id

    def collect() -> list[dict]:
        out: list[dict] = []
        for quality in ("origin", "hd", "sd"):
            variants = data.get(quality) or {}
            if not isinstance(variants, dict):
                continue
            for variant in ("main", "dtsc"):
                p = variants.get(variant) or {}
                if isinstance(p, dict) and (p.get("hls") or p.get("flv")):
                    out.append(p)
        for variants in data.values():
            if not isinstance(variants, dict):
                continue
            for p in variants.values():
                if isinstance(p, dict) and (p.get("hls") or p.get("flv")):
                    out.append(p)
        return out

    def pick_from(want_h264: bool) -> tuple[str, str]:
        for p in collect():
            # Use sdk_params VCodec to filter; if not present, accept anything.
            codec_str = sdk_vcodec(str(p.get("sdk_params") or "")).lower()
            if want_h264 and codec_str and codec_str != "h264":
                continue
            if p.get("hls"):
                return str(p["hls"]), "mp4"
            if p.get("flv"):
                return str(p["flv"]), "flv"
        return "", ""

    url, ext = pick_from(True)
    if not url:
        url, ext = pick_from(False)
    return url, ext, room_id


def pick_flv(raw: Any) -> str:
    if isinstance(raw, str):
        if raw.startswith('"'):
            try:
                decoded = json.loads(raw)
                if isinstance(decoded, str):
                    return decoded
            except ValueError:
                pass
        return raw
    if isinstance(raw, dict):
        if raw.get("DEFAULT"):
            return str(raw["DEFAULT"])
        for value in raw.values():
            if value:
                return str(value)
    return ""


# ---------------------------------------------------------------------------
# Live info parsing
# ---------------------------------------------------------------------------


def parse_live_api(body: bytes | str) -> LiveInfo:
    try:
        doc = json.loads(body)
    except (ValueError, TypeError):
        raise ValueError("response is not JSON (bot check?)") from None
    data = (doc.get("data") or {}) if isinstance(doc, dict) else {}
    if not isinstance(data, dict):
        data = {}
    live_room = data.get("liveRoom") or {}
    user = data.get("user") or {}
    if not isinstance(live_room, dict):
        live_room = {}
    if not isinstance(user, dict):
        user = {}

    def as_int(value: Any) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    info = LiveInfo()
    # status == 2 means live; the Go version uses the same convention.
    info.live = as_int(data.get("status")) == 2 or as_int(live_room.get("status")) == 2
    digits = first_digits([
        data.get("room_id"), live_room.get("roomId"), user.get("roomId")
    ])
    if digits:
        info.room_id = int(digits)
    info.title = str(live_room.get("title") or data.get("title") or "")
    info.avatar = str(user.get("avatarMedium") or user.get("avatarLarger") or "")

    stream_data_doc = live_room.get("streamData")
    pull_data = stream_data_doc.get("pull_data") if isinstance(stream_data_doc, dict) else None
    stream_data = pull_data.get("stream_data") if isinstance(pull_data, dict) else ""
    info.stream_url, info.stream_ext, stream_room = parse_stream_data(str(stream_data or ""))
    if info.room_id == 0:
        info.room_id = stream_room
    if info.live and info.room_id == 0 and not info.stream_url:
        raise ValueError("live but no room id or stream url")
    return info


def parse_live_html(page: str) -> LiveInfo:
    info = LiveInfo()
    ROOM_ID_RE = re.compile(r'"(?:roomId|room_id)"\s*:\s*"?(\d{6,})"')
    LIVE_ROOM_STATUS_RE = re.compile(r'"liveRoomStatus"\s*:\s*(\d+)')
    PAGE_TITLE_RE = re.compile(r'"title":"((?:[^"\\]|\\.)*)"')

    m = ROOM_ID_RE.search(page)
    if m is None:
        return info  # no room id -> offline
    try:
        info.room_id = int(m.group(1))
    except ValueError:
        pass
    t = LIVE_ROOM_STATUS_RE.search(page)
    if t:
        info.live = int(t.group(1)) == 2
    title = PAGE_TITLE_RE.search(page)
    if title:
        raw = title.group(1)
        try:
            info.title = json.loads('"' + raw + '"')
        except ValueError:
            info.title = raw
    return info


# ---------------------------------------------------------------------------
# HLS master playlist variant extraction
# ---------------------------------------------------------------------------


def master_variants(text: str) -> list[str]:
    """Return variant playlist URLs listed in an HLS master playlist.

    Looks for #EXT-X-STREAM-INF lines and returns the next non-comment line.
    """
    lines = text.splitlines()
    out: list[str] = []
    for i, line in enumerate(lines):
        if not line.strip().startswith("#EXT-X-STREAM-INF"):
            continue
        for nxt in lines[i + 1:]:
            nxt = nxt.strip()
            if not nxt or nxt.startswith("#"):
                continue
            out.append(nxt)
            break
    return out


# ---------------------------------------------------------------------------
# RESTRICTED error and helpers
# ---------------------------------------------------------------------------


class TikTokRestricted(RuntimeError):
    """TikTok answered status_code 4003110: the room needs browser cookies."""

    RESTRICTED_HINT = RESTRICTED_HINT


def is_restricted(doc: Any) -> bool:
    if not isinstance(doc, dict):
        return False
    try:
        return int(doc.get("status_code") or 0) == 4003110
    except (TypeError, ValueError):
        return False
