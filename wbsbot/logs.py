"""Logging setup and masking of tokens and long IDs."""
from __future__ import annotations

import logging
import re
import sys


_TOKEN_RE = re.compile(r"\d{5,}:[A-Za-z0-9_-]{25,}")


_LONG_ID_RE = re.compile(r"(?<!\d)\d{8,}(?!\d)")


def mask_sensitive(text) -> str:
    """Hide bot tokens and long numeric IDs in a log line."""
    text = _TOKEN_RE.sub("<token>", str(text))
    return _LONG_ID_RE.sub("<id>", text)


class MaskingFormatter(logging.Formatter):
    """Mask tokens and long IDs in log messages and in tracebacks."""

    def format(self, record):
        return mask_sensitive(super().format(record))


def setup_logging():
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(MaskingFormatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    # httpx logs every request URL at INFO, including the Telegram bot token.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
