"""The page's snapshot: everything the browser shows, built from plain inputs.

:func:`build_snapshot` is pure (no I/O, no clock reads). Its result contains only JSON
types, and EVERY price is an exact decimal STRING ("0.91", "58211.20"): floats exist
only in the browser, for display (CLAUDE.md hard rule 5). Credentials never reach this
module: it is handed prices and statuses, nothing else.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from view.alerts import SIDES, level_label
from view.config import Config
from view.exchange import BookTop
from view.markets import Window, book_sides
from view.risk import Risk, risk_pct
from view.strategy import Assessment, z_text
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
    risk: Risk | None = None         # risk indicator for this window (view/risk.py)
    strategy: Assessment | None = None   # strategy indicator for this window (view/strategy.py)


@dataclass(frozen=True)
class AlertLine:
    """One ANNOUNCED alert (silent baseline fires never become an AlertLine)."""

    t_ms: int
    kind: str                        # "price" (level), "go", "fading" or "clock"
    text: str                        # full console text, e.g. "SOL Up 91 (ask 0.92)"
    window_open_ms: int | None = None   # the window it fired in
    coin: str | None = None          # price alerts
    side: str | None = None
    level: Decimal | None = None
    ask: Decimal | None = None
    at_s: int | None = None          # clock alerts: seconds into the window
    z: Decimal | None = None         # go / fading alerts: that side's z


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


def cents(value: str | Decimal | None) -> str | None:
    """A 0-1 price as cents text, exactly: "0.52" -> "52", "0.525" -> "52.5", "0.5" -> "50"."""
    if value is None:
        return None
    return level_label(value if isinstance(value, Decimal) else to_decimal(value))


def lead_side(spot: str | None, price_to_beat: str | None) -> str | None:
    """"Up" if the spot proxy is at or above the price to beat (ties go Up), else "Down".
    Compared on the EXACT values, before any rounding for display."""
    if spot is None or price_to_beat is None:
        return None
    return "Up" if to_decimal(spot) >= to_decimal(price_to_beat) else "Down"


def _side_view(bid: str | None, ask: str | None) -> dict:
    return {"bid": bid, "ask": ask, "bid_c": cents(bid), "ask_c": cents(ask)}


def alert_view(a: AlertLine) -> dict:
    out: dict = {"t_ms": a.t_ms, "kind": a.kind, "text": a.text, "window_open_ms": a.window_open_ms,
                 "z": None if a.z is None else z_text(a.z)}
    if a.kind in ("price", "go", "fading"):
        out.update(coin=a.coin, side=a.side,
                   level=None if a.level is None else format(a.level, "f"),
                   label=None if a.level is None else level_label(a.level),
                   ask=None if a.ask is None else format(a.ask, "f"), ask_c=cents(a.ask))
    else:
        out["at_s"] = a.at_s
    return out


def latest_price_view(a: AlertLine | None, levels: Sequence[Decimal], open_ms: int) -> dict | None:
    """The latest ANNOUNCED level or GO alert, with the next level up for that side (None at
    the top level, and for a GO) and whether it fired in the window that is open now."""
    if a is None:
        return None
    nxt = next((lv for lv in sorted(levels) if a.level is not None and lv > a.level), None)
    return {**alert_view(a),
            "next_level": None if nxt is None else format(nxt, "f"),
            "next_label": None if nxt is None else level_label(nxt),
            "in_current_window": a.window_open_ms == open_ms}


def _bps_text(v: Decimal | None) -> str | None:
    return None if v is None else format(quantize(v, 2), "f")


def strategy_view(a: Assessment | None) -> dict | None:
    """The coin card's strategy badge: text and plain JSON only (z cut to 1 decimal)."""
    if a is None:
        return None
    return {"state": a.state, "side": a.side, "z": None if a.z is None else z_text(a.z), "trend": a.trend,
            "reason": a.reason, "dont_add": a.dont_add, "ask_c": cents(a.ask), "lead_bps": _bps_text(a.lead_bps),
            "sigma_bps": _bps_text(a.sigma_bps), "history_s": a.history_s}


def slot_view(slot: Mapping | None) -> dict:
    """view/strategy.slot_summary with its exact z values turned into text."""
    slot = slot or {"go": [], "same_direction": []}
    return {"go": [{**g, "z": z_text(g["z"])} for g in slot["go"]],
            "same_direction": [{**s, "best_z": z_text(s["best_z"])} for s in slot["same_direction"]]}


def coin_view(c: CoinInput, now_ms: int, book_state: str) -> dict:
    w = c.window
    d = w.price_decimals if w is not None else None
    out: dict = {
        "coin": c.coin,
        "slug": w.slug if w else None,
        "window_open_ms": w.open_ms if w else None,
        "up": _side_view(None, None), "down": _side_view(None, None), "leader": None,
        "lead_side": lead_side(c.spot, w.price_to_beat) if w is not None else None,
        "price_to_beat": w.price_to_beat if w else None,
        "ptb_state": "none" if w is None else "ok" if w.price_to_beat else "given_up" if c.ptb_given_up else "waiting",
        "spot": None if c.spot is None or d is None else _shown(c.spot, d),
        "spot_venues": c.spot_venues,
        "spot_age_ms": None if c.spot_recv_ms is None else max(0, now_ms - c.spot_recv_ms),
        "lead": None,
        "book_age_ms": None if c.book_recv_ms is None else max(0, now_ms - c.book_recv_ms),
        "risk": {"level": c.risk.level if c.risk and w else None,
                 "risk_pct": risk_pct(c.risk.risk) if c.risk and w else None,
                 "samples": c.risk.samples if c.risk and w else 0},
        "strategy": strategy_view(c.strategy) if w is not None else None,
    }
    if c.book is not None and w is not None:              # no window: never show prices, whatever arrived
        s = book_sides(c.book)
        out["up"] = _side_view(s.up_bid, s.up_ask)
        out["down"] = _side_view(s.down_bid, s.down_ask)
        out["leader"] = leader(s.up_bid, s.up_ask)
    if c.spot is not None and w is not None and w.price_to_beat is not None:
        shown = quantize(to_decimal(c.spot) - to_decimal(w.price_to_beat), w.price_decimals)
        out["lead"] = format(abs(shown) if shown == 0 else shown, "f")   # never "-0.00"; the sign is lead_side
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
                   spot_connected: dict[str, bool], clock: ClockInfo, alerts: Iterable[AlertLine],
                   levels_hit: Mapping[str, Mapping[str, Iterable[Decimal]]] | None = None,
                   latest_price: AlertLine | None = None, voice_on: bool = False,
                   slot: Mapping | None = None) -> dict:
    """``levels_hit``: per coin and side, the levels done in the CURRENT window, read from the
    alert rules' own state (silent baseline fires included). ``latest_price``: the latest
    ANNOUNCED price alert (never a clock alert, never a silent baseline). ``slot``: the
    strategy slot summary (view/strategy.slot_summary)."""
    open_ms = now_ms - now_ms % WINDOW_MS
    off = clock.offset_ms
    limit_ms = int(cfg.book_ws.max_clock_offset_s * 1000)
    level_prices = [lv.price for lv in cfg.alerts.levels]
    hit = levels_hit or {}
    sc = cfg.strategy
    return {
        "levels": [{"price": format(p, "f"), "label": level_label(p)} for p in level_prices],
        "levels_hit": {coin: {side: sorted(format(p, "f") for p in hit.get(coin, {}).get(side, ()))
                              for side in SIDES}
                       for coin in cfg.assets},
        "latest_price_alert": latest_price_view(latest_price, level_prices, open_ms),
        "voice_on": voice_on,
        "now_ms": now_ms,
        "window": {"open_ms": open_ms, "close_ms": open_ms + WINDOW_MS},
        "phases": {"risk_s": cfg.phases.risk_s, "safe_s": cfg.phases.safe_s, "last_call_s": cfg.phases.last_call_s,
                   "averaging_s": cfg.phases.averaging_s, "window_s": cfg.settlement.window_seconds},
        "coins": [coin_view(c, now_ms, book_state) for c in coins],
        "feeds": {"book": book_state, "spot": dict(spot_connected)},
        "clock": {"offset_ms": off, "rtt_ms": clock.rtt_ms, "approx_ms": CLOCK_APPROX_MS,
                  "show": off is not None and abs(off) >= CLOCK_SHOW_MIN_MS,
                  "skew": off is not None and abs(off) > limit_ms},
        "alerts": [alert_view(a) for a in list(alerts)[-MAX_ALERTS:]][::-1],
        "slot": slot_view(slot),
        "strategy_cfg": {"z_go": format(sc.z_go, "f"), "z_hold": format(sc.z_hold, "f"),
                         "z_watch": format(sc.z_watch, "f"), "ask_min_c": cents(sc.ask_min),
                         "ask_max_c": cents(sc.ask_max), "stake_usd": format(sc.stake_usd, "f")},
    }
