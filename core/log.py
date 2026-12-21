"""Logging setup for the bot."""

from __future__ import annotations

import logging

LOG = logging.getLogger("tiktok-bot")


def setup_logging(level: int = logging.INFO) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
