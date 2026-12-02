# Adapted from Polymarket-5min-Crypto-Bot bot/timeutil.py (copied 2026-12-02)
"""UTC time helpers. Every internal timestamp is integer epoch milliseconds (`_ms`)."""

from __future__ import annotations

import calendar
import re
import time

MS_PER_S = 1000
WINDOW_MS = 300 * MS_PER_S  # 5-minute windows (market-rules.md section 2)

_ISO_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d{1,9}))?"
    r"(Z|[+-]\d{2}:?\d{2})$"
)


def now_ms() -> int:
    """Current wall-clock time, UTC epoch milliseconds."""
    return time.time_ns() // 1_000_000


def iso_to_ms(text: str) -> int:
    """Parse an RFC 3339 / ISO-8601 timestamp into UTC epoch milliseconds.

    Accepts the exchange's nanosecond timestamps (``2026-11-20T21:24:00.843972729Z``)
    and numeric offsets. Sub-millisecond digits are truncated (floored), never rounded,
    so a time is never moved into the next millisecond.
    """
    m = _ISO_RE.match(text.strip()) if isinstance(text, str) else None
    if not m:
        raise ValueError(f"not an ISO-8601 UTC timestamp: {text!r}")
    year, month, day, hh, mm, ss, frac, tz = m.groups()
    secs = calendar.timegm((int(year), int(month), int(day), int(hh), int(mm), int(ss), 0, 0, 0))
    millis = int((frac or "0").ljust(3, "0")[:3])
    if tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        digits = tz[1:].replace(":", "")
        secs -= sign * (int(digits[:2]) * 3600 + int(digits[2:]) * 60)
    return secs * MS_PER_S + millis


def ms_to_iso(ms: int) -> str:
    """Format UTC epoch milliseconds as ``YYYY-MM-DDTHH:MM:SS.mmmZ``."""
    secs, millis = divmod(int(ms), MS_PER_S)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(secs)) + f".{millis:03d}Z"


def floor_window(ms: int, window_ms: int = WINDOW_MS) -> int:
    """Start of the window containing ``ms`` (windows are on the UTC 5-minute grid)."""
    return ms - (ms % window_ms)


def window_bounds(ms: int, window_ms: int = WINDOW_MS) -> tuple[int, int]:
    """(open_ms, close_ms) of the window containing ``ms``; open inclusive, close exclusive."""
    start = floor_window(ms, window_ms)
    return start, start + window_ms


def is_on_grid(ms: int, window_ms: int = WINDOW_MS) -> bool:
    return ms % window_ms == 0
