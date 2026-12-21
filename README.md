# TikLiveRec

A Python Telegram bot that watches TikTok users, records their live streams,
and delivers the finished videos to Telegram.

## Features

- Watch a list of TikTok users and automatically record when they go live
- Record manually with `/rec @username`
- Split long recordings into Telegram-friendly parts and generate a preview collage
- Send recordings as streaming MP4 videos with captions
- Snapshot an in-progress recording with `/snap`
- Delete local recordings after successful delivery

## Requirements

- Python 3.10+
- `ffmpeg` and `ffprobe` available on `PATH`
- Telegram bot token (from [@BotFather](https://t.me/BotFather))
- Telegram API ID and API hash (from [my.telegram.org](https://my.telegram.org))
- Optional TikTok cookies for login-restricted live streams

## Installation

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Configuration

Copy the example files in `asset/` and fill in your own values:

```bash
cp asset/config.example.json asset/config.json
cp asset/watchlist.example.json asset/watchlist.json
cp asset/cookies.example.json asset/cookies.json
```

### `asset/config.json`

```json
{
  "token": "YOUR_TELEGRAM_BOT_TOKEN",
  "api_id": 123456,
  "api_hash": "YOUR_TELEGRAM_API_HASH"
}
```

You can also provide credentials through environment variables:
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`.

### `asset/watchlist.json`

Maps TikTok usernames to the Telegram chat that receives the recording.
The bot manages this file via `/addwatch` and `/removewatch`.

### `asset/cookies.json`

Optional TikTok cookies for lives that require login. Supported formats:

- JSON object: `{"sessionid": "...", "msToken": "..."}`
- JSON array export: `[{"name": "sessionid", "value": "..."}]`
- Netscape cookie jar (`asset/cookies.txt`)
- A raw `Cookie` header string

You can also set `TIKTOK_COOKIES` to a cookie file path or header string.

## Run

```bash
.venv/bin/python main.py
```

Optional flags: `-cookies PATH`, `-interval SECONDS`, `-partmb MB`,
`-dir RECORDINGS_DIR`, `-state WATCHLIST_FILE`, `-allow USER_ID`.

## Telegram Commands

| Command | Description |
| --- | --- |
| `/rec @username` | Record the current live |
| `/stop @username` | Stop recording |
| `/snap` or `/snap @username` | Send a snapshot of a recording in progress |
| `/watchlist` | Show watched users |
| `/addwatch @username` | Add a user to the watchlist |
| `/removewatch @username` | Remove a user from the watchlist |
| `/status` | Show users currently recording |
| `/help` | Show all commands |

## Runtime Files

Everything the bot creates at runtime lives under `asset/`:

- `asset/config.json` — Telegram credentials
- `asset/watchlist.json` — watchlist and delivery chats
- `asset/cookies.json` / `asset/cookies.txt` — TikTok cookies
- `asset/recordings/` — temporary/in-progress recordings
- `asset/state/` — Telethon session files
- `asset/logs/` — log output

These runtime files are excluded by `.gitignore`. Never commit your real
tokens, cookies, or session files.

## Notes

- Local files are deleted after successful Telegram delivery. Set
  `DELETE_AFTER_SEND = False` in `core/config.py` to keep them.
- Recording and remuxing need free disk space. If space runs low, finalizing
  a recording may be skipped and the raw stream sent instead.
