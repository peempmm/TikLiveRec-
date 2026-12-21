"""Static configuration and paths for the TikTok Live Recorder bot."""

from __future__ import annotations

import re
from pathlib import Path

# Project root (the folder that contains main.py) and the asset folder that
# holds config, watchlist, cookies, recordings, sessions and logs.
ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT  # backwards-compatible alias
ASSET = ROOT / "asset"

CONFIG_FILE = ASSET / "config.json"
WATCHLIST_FILE = ASSET / "watchlist.json"
COOKIE_FILE = ASSET / "cookies.txt"
COOKIE_JSON = ASSET / "cookies.json"
RECORDINGS = ASSET / "recordings"
STATE = ASSET / "state"
LOGS = ASSET / "logs"

LIVE_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# Collage configuration constants.
ALBUM_MAX = 10
COLLAGE_CELL_SCALE = (
    "scale=360:480:force_original_aspect_ratio=increase,crop=360:480"
)
PREVIEW_FRAME_SCALE = COLLAGE_CELL_SCALE

# Standard HTTP headers that mimic a real browser session.
LIVE_HEADERS = {
    "User-Agent": LIVE_UA,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.tiktok.com/",
    "Origin": "https://www.tiktok.com",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Upgrade-Insecure-Requests": "1",
}

# Whether to delete recording files after sending to Telegram.
DELETE_AFTER_SEND = True

HELP_TEXT = (
    "📖 All commands\n"
    "/rec @username — record the current live\n"
    "/stop @username — stop recording\n"
    "/snap — choose a recording user to snapshot (or /snap @username)\n"
    "/watchlist — show the watchlist\n"
    "/addwatch @username — add a user to the watchlist\n"
    "/removewatch @username — remove a user from the watchlist\n"
    "/status — show status 🟢 recording / 🔴 not recording\n"
    "/help — show this message"
)

ARG_PROMPTS = {
    "rec": "Send the TikTok username to record (e.g. @username)",
    "stop": "Send the TikTok username to stop recording",
    "snap": "Send the TikTok username to snapshot",
    "watch": "Send the TikTok username to add to the watchlist (e.g. @username)",
    "addwatch": "Send the TikTok username to add to the watchlist (e.g. @username)",
    "removewatch": "Send the TikTok username to remove from the watchlist (e.g. @username)",
}

USER_RE = re.compile(r"[A-Za-z0-9_.\-]{2,40}")

# RESTRICTED hint for cookie-required lives
RESTRICTED_HINT = (
    "TikTok does not allow viewing this live without login (status_code 4003110) "
    "— pass -cookies '/path/cookies.txt' or -cookies 'sessionid=...; msToken=...' "
    "from a logged-in browser"
)
