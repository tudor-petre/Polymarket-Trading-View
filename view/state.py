"""The page's snapshot: everything the browser shows, built from plain inputs.

:func:`build_snapshot` is pure (no I/O, no clock reads). Its result contains only JSON
types, and EVERY price is an exact decimal STRING ("0.91", "58211.20"): floats exist
only in the browser, for display (CLAUDE.md hard rule 5). Credentials never reach this
module: it is handed prices and statuses, nothing else.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from view.config import Config
from view.exchange import BookTop
from view.markets import Window, book_sides
from view.numbers import quantize, to_decimal

WINDOW_MS = 300_000
CLOCK_SHOW_MIN_MS = 5_000       # the offset measurement is ~±2 s: only show it at >= 5 s (Step 2 review)
CLOCK_APPROX_MS = 2_000
MAX_ALERTS = 10
_HALF = Decimal("0.5")

# Book feed states, most severe first (the page shows one banner for it).
BOOK_KEY_REJECTED = "key_rejected"        # handshake refused repeatedly; not retrying
BOOK_CLOCK_SKEW = "clock_skew"            # local clock too far off: keyed socket not opened
BOOK_CLOCK_UNCHECKED = "clock_unchecked"  # clock not measured yet (or the check failed): not opened
BOOK_DISCONNECTED = "disconnected"
BOOK_CONNECTED = "connected"


@dataclass(frozen=True)
class CoinInput:
    coin: str
    window: Window | None            # the CURRENT window, None if none is listed (maintenance?)
    book: BookTop | None             # fresh book, or None (stale / missing)
    book_recv_ms: int | None         # when ANY book for this window last arrived (for the age)
    spot: str | None                 # composite mid of the fresh venues (proxy), exact text
    spot_venues: int                 # how many venues contributed
    spot_recv_ms: int | None         # newest venue quote time among those
    ptb_given_up: bool = False       # price to beat still missing after give_up_s


@dataclass(frozen=True)
class AlertLine:
    t_ms: int
    kind: str                        # "level" or "clock"
    text: str


@dataclass(frozen=True)
class ClockInfo:
    offset_ms: int | None            # local - exchange (biased high by ~1-2.5 s), None if unknown
    rtt_ms: int | None               # how long the measuring request took


def leader(up_bid: str | None, up_ask: str | None) -> str | None:
    """"Up" if the Up mid is above 0.5, "Down" if below, None if even or unknown."""
    if up_bid is None or up_ask is None:
        return None
    mid = (to_decimal(up_bid) + to_decimal(up_ask)) / 2
    return "Up" if mid > _HALF else "Down" if mid < _HALF else None


def _shown(value: str | None, decimals: int) -> str | None:
    """A price at the market's decimals, for display (the exact value is never altered upstream)."""
    return None if value is None else format(quantize(value, decimals), "f")


def coin_view(c: CoinInput, now_ms: int, book_state: str) -> dict:
    w = c.window
    d = w.price_decimals if w is not None else None
    out: dict = {
        "coin": c.coin,
        "slug": w.slug if w else None,
        "window_open_ms": w.open_ms if w else None,
        "up": {"bid": None, "ask": None}, "down": {"bid": None, "ask": None}, "leader": None,
        "price_to_beat": w.price_to_beat if w else None,
        "ptb_state": "none" if w is None else "ok" if w.price_to_beat else "given_up" if c.ptb_given_up else "waiting",
        "spot": None if c.spot is None or d is None else _shown(c.spot, d),
        "spot_venues": c.spot_venues,
        "spot_age_ms": None if c.spot_recv_ms is None else max(0, now_ms - c.spot_recv_ms),
        "lead": None,
        "book_age_ms": None if c.book_recv_ms is None else max(0, now_ms - c.book_recv_ms),
    }
    if c.book is not None and w is not None:              # no window: never show prices, whatever arrived
        s = book_sides(c.book)
        out["up"] = {"bid": s.up_bid, "ask": s.up_ask}
        out["down"] = {"bid": s.down_bid, "ask": s.down_ask}
        out["leader"] = leader(s.up_bid, s.up_ask)
    if c.spot is not None and w is not None and w.price_to_beat is not None:
        out["lead"] = format(quantize(to_decimal(c.spot) - to_decimal(w.price_to_beat), w.price_decimals), "f")
    if w is None:
        out["status"] = "no_window"
    elif book_state in (BOOK_KEY_REJECTED, BOOK_CLOCK_SKEW, BOOK_CLOCK_UNCHECKED, BOOK_DISCONNECTED):
        out["status"] = book_state
    elif c.book is None:
        out["status"] = "stale"
    else:
        out["status"] = "ok"
    return out


def build_snapshot(cfg: Config, *, now_ms: int, coins: Sequence[CoinInput], book_state: str,
                   spot_connected: dict[str, bool], clock: ClockInfo, alerts: Iterable[AlertLine]) -> dict:
    open_ms = now_ms - now_ms % WINDOW_MS
    off = clock.offset_ms
    limit_ms = int(cfg.book_ws.max_clock_offset_s * 1000)
    return {
        "now_ms": now_ms,
        "window": {"open_ms": open_ms, "close_ms": open_ms + WINDOW_MS},
        "phases": {"entry_s": cfg.phases.entry_s, "last_call_s": cfg.phases.last_call_s,
                   "averaging_s": cfg.phases.averaging_s, "window_s": cfg.settlement.window_seconds},
        "coins": [coin_view(c, now_ms, book_state) for c in coins],
        "feeds": {"book": book_state, "spot": dict(spot_connected)},
        "clock": {"offset_ms": off, "rtt_ms": clock.rtt_ms, "approx_ms": CLOCK_APPROX_MS,
                  "show": off is not None and abs(off) >= CLOCK_SHOW_MIN_MS,
                  "skew": off is not None and abs(off) > limit_ms},
        "alerts": [{"t_ms": a.t_ms, "kind": a.kind, "text": a.text} for a in list(alerts)[-MAX_ALERTS:]][::-1],
    }
