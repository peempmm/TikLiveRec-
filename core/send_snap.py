"""Send a snapshot of an in-progress recording to the owner via the bot.

Usage: python3 send_snap.py <file> [caption] [chat id]
"""
import asyncio
import sys
from pathlib import Path

from telethon import TelegramClient, types

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core import bot

CHAT = 9030466109


async def main(path: str, caption: str, chat: int) -> None:
    cfg = bot.load_api(bot.CONFIG_FILE)
    client = TelegramClient(str(bot.STATE / "send_snap"), cfg["api_id"], cfg["api_hash"])
    await client.start(bot_token=cfg["token"])
    try:
        dur = bot.probe_duration(path)
        w, h = bot.probe_dims(path)
        msg = await client.send_file(
            chat, path,
            caption=caption,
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
        doc = getattr(getattr(msg, "media", None), "document", None)
        print("sent", path, f"{w}x{h}", f"{dur:.1f}s", "msg", msg.id,
              "attrs", getattr(doc, "attributes", None))
    finally:
        await client.disconnect()


asyncio.run(main(
    sys.argv[1],
    sys.argv[2] if len(sys.argv) > 2 else "",
    int(sys.argv[3]) if len(sys.argv) > 3 else CHAT,
))
