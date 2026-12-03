"""Strategy indicator: GO / WATCH / NO / NO DATA per coin, for its LEADING side. PURE
functions: no I/O, no clock reads (the time is passed in), Decimal throughout, never a
float (CLAUDE.md hard rule 5; z is computed exactly like the prices it comes from).

Display and alerts only: nothing here sizes, places or tracks a trade.

The statistic (the user's formula, from an analysis of 1,754 real trades):
- P0 = official price to beat, S = spot composite (a PROXY for the CF Benchmarks RTI).
- lead_bps = 10000 * (S - P0) / P0 for Up, its negative for Down. The leading side is the
  one with lead_bps >= 0, so a tie goes to Up.
- sigma = SAMPLE standard deviation (n - 1) of 1-second SIMPLE returns of the composite,
  in bps, over the last ``sigma_lookback_s`` seconds. A return is taken only between two
  samples exactly 1 s apart (gaps are skipped, never bridged). "History" = the number of
  such returns; fewer than ``min_sigma_history_s`` -> NO DATA. The spot buffer spans
  windows (it is NOT reset each window), so a new window does not start blind.
- tau = seconds left in the window.
  tau > 60:  sd = sigma * sqrt(tau - 40)
  tau <= 60: sd = sigma * sqrt(tau**3 / (3 * 3600))       (both give sigma*sqrt(20) at 60)
- z = |lead_bps| / sd for the leading side; sd == 0 -> no z (NO DATA, "no volatility").

Note (market-rules.md 4.4 Case B): inside the averaging minute the expected end value is
the blend (s * mean_observed + tau * S) / 60, not S. This module deliberately keeps lead
from the CURRENT spot, as the thresholds were calibrated that way. A blended z may be
logged next to it later, for comparison only.

States, first matching rule wins:
1. NO DATA: no price to beat, spot stale, too little sigma history, or the leading
   side's ask missing (stale or empty book). The GO latch is dropped.
2. GO (held): GO was already on for this side, and z >= z_hold, ask in [ask_min,
   ask_max], tau >= min_seconds_left (hysteresis).
3. NO: tau < min_seconds_left.
4. NO: ask in the avoid band [low, high).
5. NO DATA: sd == 0.
6. NO: z < z_watch.
7. GO: z >= z_go and ask in [ask_min, ask_max].
8. WATCH: z >= z_go but the ask is outside the band (too high / too low).
9. WATCH: z_watch <= z < z_go.
A leader flip drops the latch. Trend: z now vs the z recorded ``trend_lookback_s`` ago,
read from the CURRENT leader's side. don't_add: this side was GO earlier in this window
and z is now below its z at that first GO. Everything except the spot buffer resets at
each new window.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_FLOOR, Context, Decimal

GO, WATCH, NO, NO_DATA = "GO", "WATCH", "NO", "NO DATA"
UP, DOWN = "Up", "Down"
TREND_UP, TREND_DOWN = "up", "down"

ZERO, ONE = Decimal(0), Decimal(1)
BPS = Decimal(10_000)
_CTX = Context(prec=28)                  # fixed precision for divisions and square roots
_SIXTY, _FORTY = Decimal(60), Decimal(40)
_CASE_B_DIV = Decimal(3 * 3600)
_MS = Decimal(1000)
_TENTH = Decimal("0.1")
_HUNDRED = Decimal(100)
_HIST_SLACK_S = 5                        # z history kept a little beyond the trend lookback


# ------------------------------------------------------------------ the statistic


def returns_bps(samples: Sequence[tuple[int, Decimal]]) -> list[tuple[int, Decimal]]:
    """1-second simple returns in bps, as (end second, return). ``samples`` are
    (epoch second, composite price), oldest first. Only pairs exactly 1 s apart count;
    a non-positive price breaks the chain like a gap."""
    out = []
    for (s0, p0), (s1, p1) in zip(samples, samples[1:]):
        if s1 - s0 == 1 and p0 > 0 and p1 > 0:
            out.append((s1, _CTX.multiply(BPS, _CTX.subtract(_CTX.divide(p1, p0), ONE))))
    return out


def sample_stdev(values: Sequence[Decimal]) -> Decimal | None:
    """SAMPLE standard deviation (divides by n - 1); None with fewer than 2 values."""
    n = len(values)
    if n < 2:
        return None
    mean = _CTX.divide(sum(values, ZERO), Decimal(n))
    var = _CTX.divide(sum((_CTX.power(_CTX.subtract(v, mean), 2) for v in values), ZERO), Decimal(n - 1))
    return var.sqrt(_CTX)


def sigma_bps(samples: Sequence[tuple[int, Decimal]], *, now_s: int, lookback_s: int) -> tuple[Decimal | None, int]:
    """(sigma in bps, number of returns) over returns ending in (now_s - lookback_s, now_s]."""
    rets = [r for s, r in returns_bps(samples) if now_s - lookback_s < s <= now_s]
    return sample_stdev(rets), len(rets)


def effective_sd(sigma: Decimal, tau_s: Decimal) -> Decimal:
    """sd of the end value in bps: sigma*sqrt(tau - 40) if tau > 60, else
    sigma*sqrt(tau^3 / 10800). Zero once the window is over (tau <= 0)."""
    if tau_s <= 0:
        return ZERO
    if tau_s > _SIXTY:
        mult = _CTX.subtract(tau_s, _FORTY)
    else:
        mult = _CTX.divide(_CTX.power(tau_s, 3), _CASE_B_DIV)
    return _CTX.multiply(sigma, mult.sqrt(_CTX))


def lead_bps_up(spot: Decimal, p0: Decimal) -> Decimal:
    """Up's lead in bps: 10000 * (S - P0) / P0 (Down's is the negative)."""
    return _CTX.divide(_CTX.multiply(BPS, _CTX.subtract(spot, p0)), p0)


def leading_side(lead_up: Decimal) -> str:
    """Up if Up's lead is >= 0 (ties go to Up), else Down."""
    return UP if lead_up >= 0 else DOWN


def z_score(lead_abs: Decimal, sd: Decimal) -> Decimal | None:
    """lead / sd; None when sd is zero (no volatility: z is undefined, not infinite)."""
    if sd <= 0:
        return None
    return _CTX.divide(lead_abs, sd)


# ------------------------------------------------------------------ state machine


@dataclass(frozen=True)
class StrategyState:
    """Per coin, current window only (the spot buffer lives elsewhere and is not reset)."""

    window_open_ms: int | None = None
    go_side: str | None = None                            # side that is GO now (hysteresis latch)
    first_go_z: tuple[tuple[str, Decimal], ...] = ()      # (side, z at its first GO this window)
    z_hist: tuple[tuple[int, Decimal], ...] = ()          # (epoch second, signed z: + Up, - Down)


@dataclass(frozen=True)
class Assessment:
    state: str                       # GO / WATCH / NO / NO DATA
    reason: str                      # short text for the page, e.g. "z 2.2, need 2.5"
    side: str | None = None          # leading side
    z: Decimal | None = None
    lead_bps: Decimal | None = None  # for the leading side (>= 0)
    sigma_bps: Decimal | None = None
    sd: Decimal | None = None
    tau_s: Decimal | None = None
    ask: Decimal | None = None       # the leading side's best ask
    trend: str | None = None         # "up" / "down" / None (unknown or unchanged)
    dont_add: bool = False
    history_s: int = 0               # 1 s returns available for sigma


def z_text(z: Decimal) -> str:
    """z cut (not rounded) to 1 decimal, so 2.49 never reads as "2.5"."""
    return format(z.quantize(_TENTH, rounding=ROUND_DOWN), "f")


def cents_text(price: Decimal) -> str:
    """0.99 -> "99", 0.985 -> "98.5"."""
    return format((price * _HUNDRED).normalize(), "f")


def _valid_ask(ask: Decimal | None) -> Decimal | None:
    if ask is None or not ask.is_finite() or not ZERO < ask <= ONE:
        return None
    return ask


def _trend(hist: Sequence[tuple[int, Decimal]], *, now_s: int, lookback_s: int, side: str,
           z: Decimal) -> str | None:
    then = [zz for s, zz in hist if s <= now_s - lookback_s]
    if not then:
        return None
    z_then = then[-1] if side == UP else -then[-1]       # read from the current leader's side
    return TREND_UP if z > z_then else TREND_DOWN if z < z_then else None


def evaluate(prev: StrategyState | None, *, now_ms: int, window_open_ms: int, window_close_ms: int,
             p0: Decimal | None, spot: Decimal | None, spot_samples: Sequence[tuple[int, Decimal]],
             up_ask: Decimal | None, down_ask: Decimal | None, cfg,
             book_fresh: bool | None = None) -> tuple[StrategyState, Assessment]:
    """One evaluation for one coin. ``cfg`` is the ``strategy`` config section. Pass None
    for ``spot`` when the composite is stale, and None asks for a stale or empty book.
    ``book_fresh``: True if the book is fresh by its own timestamp; then a missing leading
    ask means nobody is offering it (NO "no ask"), not missing data (NO DATA "book stale")."""
    st = prev if prev is not None and prev.window_open_ms == window_open_ms else StrategyState(window_open_ms)
    tau = _CTX.divide(Decimal(window_close_ms - now_ms), _MS)
    now_s = now_ms // 1000
    sigma, n = sigma_bps(spot_samples, now_s=now_s, lookback_s=cfg.sigma_lookback_s)

    def no_data(reason: str, **kw) -> tuple[StrategyState, Assessment]:
        new = StrategyState(window_open_ms, None, st.first_go_z, st.z_hist)
        return new, Assessment(NO_DATA, reason, tau_s=tau, sigma_bps=sigma, history_s=n, **kw)

    if p0 is None or p0 <= 0:
        return no_data("waiting for price to beat")
    if spot is None or spot <= 0:
        return no_data("spot stale")
    lead_up = lead_bps_up(spot, p0)
    side = leading_side(lead_up)
    lead = abs(lead_up)
    if n < cfg.min_sigma_history_s:
        return no_data(f"sigma history {n}/{cfg.min_sigma_history_s} s", side=side, lead_bps=lead)
    ask = _valid_ask(up_ask if side == UP else down_ask)
    if ask is None and not book_fresh:
        return no_data("book stale", side=side, lead_bps=lead)

    sd = effective_sd(sigma, tau)
    z = z_score(lead, sd)
    hist = st.z_hist
    trend = None
    if z is not None:
        trend = _trend(hist, now_s=now_s, lookback_s=cfg.trend_lookback_s, side=side, z=z)
        signed = z if side == UP else -z
        keep = tuple(h for h in hist if h[0] >= now_s - cfg.trend_lookback_s - _HIST_SLACK_S and h[0] != now_s)
        hist = keep + ((now_s, signed),)
    first = dict(st.first_go_z)
    dont_add = z is not None and side in first and z < first[side]
    latched = st.go_side == side                           # a leader flip drops the latch

    in_band = ask is not None and cfg.ask_min <= ask <= cfg.ask_max
    low, high = cfg.avoid_band
    if ask is None:                                        # fresh book, nobody offering the leader
        state, reason = NO, "no ask"
    elif latched and z is not None and z >= cfg.z_hold and in_band and tau >= cfg.min_seconds_left:
        # GO reasons show only the ask (z is shown next to the pill). "holding" marks a GO kept
        # by hysteresis alone: z_hold <= z < z_go, where a fresh entry would not be allowed.
        state, reason = GO, f"ask {cents_text(ask)}¢" + (" · holding" if z < cfg.z_go else "")
    elif tau < cfg.min_seconds_left:
        secs = max(ZERO, tau.to_integral_value(rounding=ROUND_FLOOR))
        state, reason = NO, f"{secs} s left, need {cfg.min_seconds_left}"
    elif low <= ask < high:
        state, reason = NO, f"ask {cents_text(ask)}¢, avoid band"
    elif z is None:
        state, reason = NO_DATA, "no volatility (sd 0)"
    elif z < cfg.z_watch:
        state, reason = NO, f"z {z_text(z)}, need {cfg.z_watch}"
    elif z >= cfg.z_go and in_band:
        state, reason = GO, f"ask {cents_text(ask)}¢"
    elif z >= cfg.z_go:
        state, reason = WATCH, f"ask {cents_text(ask)}¢, too {'high' if ask > cfg.ask_max else 'low'}"
    else:
        state, reason = WATCH, f"z {z_text(z)}, need {cfg.z_go}"

    if state == GO and side not in first:
        first[side] = z
    new = StrategyState(window_open_ms, side if state == GO else None, tuple(sorted(first.items())), hist)
    return new, Assessment(state, reason, side=side, z=z, lead_bps=lead, sigma_bps=sigma, sd=sd, tau_s=tau,
                           ask=ask, trend=trend, dont_add=dont_add, history_s=n)


# ------------------------------------------------------------------ spot buffer


@dataclass(frozen=True)
class SpotBuffer:
    """1 s samples of one coin's spot composite, oldest first. Spans windows: never reset."""

    samples: tuple[tuple[int, Decimal], ...] = ()


def add_spot(buf: SpotBuffer | None, *, now_ms: int, spot: Decimal | None, keep_s: int) -> SpotBuffer:
    """Record at most one sample per epoch second (the first one seen). ``None`` (stale
    composite) records nothing: a gap. Keeps ``keep_s + 1`` seconds, so the oldest return
    inside a ``keep_s`` lookback still has its starting sample."""
    buf = buf if buf is not None else SpotBuffer()
    second = now_ms // 1000
    if spot is None or spot <= 0 or (buf.samples and buf.samples[-1][0] >= second):
        return buf
    oldest = second - keep_s - 1
    return SpotBuffer(tuple(s for s in buf.samples if s[0] >= oldest) + ((second, spot),))


# ------------------------------------------------------------------ slot summary


def slot_summary(items: Sequence[tuple[str, Assessment | None]]) -> dict:
    """Which coins are GO, and where several share a direction (one bet per direction per
    slot), the best = highest EXACT z; an exact tie goes to the earlier coin in ``items``.
    z stays Decimal here; the snapshot turns it into text."""
    go = [(coin, a) for coin, a in items if a is not None and a.state == GO and a.z is not None]
    order = {coin: i for i, (coin, _) in enumerate(items)}
    go.sort(key=lambda ca: (-ca[1].z, order[ca[0]]))
    same = []
    for side in (UP, DOWN):
        mine = [(c, a) for c, a in go if a.side == side]
        if len(mine) >= 2:
            same.append({"side": side, "count": len(mine), "best_coin": mine[0][0], "best_z": mine[0][1].z})
    return {"go": [{"coin": c, "side": a.side, "z": a.z} for c, a in go], "same_direction": same}


# ------------------------------------------------------------------ z_blend (log only)


def z_blend(a: Assessment | None, *, p0: Decimal | None, spot: Decimal | None,
            spot_samples: Sequence[tuple[int, Decimal]], window_close_ms: int, now_ms: int) -> Decimal | None:
    """COMPARISON ONLY (CSV log), never used for states, the panel or alerts. The z with
    market-rules.md 4.4 Case B's blended mean inside the averaging minute:
    tau > 60: equals z. tau <= 60: s = 60 - tau, m = mean of the 1 s composite samples from
    (close - 60 s) up to now, E = (s*m + tau*spot)/60, lead = 10000*(E - p0)/p0 signed toward
    the leader side (may be negative), divided by the same sd as z. Missing inputs: None."""
    if a is None or a.tau_s is None:
        return None
    tau = a.tau_s
    if tau > _SIXTY:
        return a.z
    if p0 is None or p0 <= 0 or spot is None or a.side is None or a.sd is None or a.sd <= 0:
        return None
    first_s, now_s = (window_close_ms - 60_000) // 1000, now_ms // 1000
    present = [p for s, p in spot_samples if first_s <= s <= now_s]
    if not present:
        return None
    tau = max(ZERO, tau)
    m = _CTX.divide(sum(present, ZERO), Decimal(len(present)))
    expected = _CTX.divide(_CTX.add(_CTX.multiply(_SIXTY - tau, m), _CTX.multiply(tau, spot)), _SIXTY)
    lead = lead_bps_up(expected, p0)
    return _CTX.divide(lead if a.side == UP else -lead, a.sd)
