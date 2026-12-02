# Adapted from Polymarket-5min-Crypto-Bot bot/recorder.py (RedactingFormatter, setup_logging; copied 2026-12-02)
"""Console logging with secret scrubbing.

:func:`setup_logging` is the FIRST thing ``python -m view`` does, before config or the
key are loaded, so no log line can ever be written through an unscrubbed handler. The
markets-WebSocket connector's ``redact`` is added to :attr:`RedactingFormatter.redactors`
as soon as the key is loaded. Times on the console are LOCAL (display only; everything
internal is UTC epoch milliseconds).
"""

from __future__ import annotations

import logging
from collections.abc import Callable

FORMAT = "%(asctime)s.%(msecs)03d %(levelname)-5s %(message)s"
DATEFMT = "%H:%M:%S"
NOISY = ("websockets", "httpx", "httpcore")     # websockets logs handshake headers at DEBUG


class RedactingFormatter(logging.Formatter):
    """Formats a record, then masks secrets in the WHOLE output, including exception
    tracebacks and chained exceptions (a logging.Filter would not see the traceback)."""

    def __init__(self, fmt: str = FORMAT, datefmt: str = DATEFMT) -> None:
        super().__init__(fmt, datefmt)
        self.redactors: list[Callable[[str], str]] = []

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for redact in self.redactors:
            text = redact(text)
        return text


def setup_logging(level: int = logging.INFO) -> RedactingFormatter:
    """Console handler on the root logger with a :class:`RedactingFormatter`. Replaces
    any existing root handlers, so every record goes through the scrubbing formatter."""
    fmt = RedactingFormatter()
    handler = logging.StreamHandler()
    handler.setFormatter(fmt)
    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(level)
    for noisy in NOISY:
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return fmt
