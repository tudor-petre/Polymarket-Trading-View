"""Per-coin risk indicator: how shaky the current leader has been lately. PURE functions:
no I/O, no clock reads (the time is passed in), Decimal throughout, never a float.

Method (one sample per second per coin, current window only):
- sample the Up mid m = (up_bid + up_ask) / 2, only from a FRESH book with both sides
  (stale or empty books are skipped, not counted as anything);
- express every sample from the side that leads NOW (the newest sample): q = m if Up
  leads, else 1 - m. A recent flip therefore pulls the average down;
- over the last ``lookback_s`` seconds: p_eff = mean(q) - stdev(q) (population stdev);
  risk = 1 - p_eff, clamped to [0, 1];
- level: Low if p_eff >= low_min, Medium if medium_min <= p_eff < low_min, else High;
  fewer than ``min_samples`` samples in the lookback -> no level (shown as "—").
Samples reset at each new window.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Context, Decimal

ONE, ZERO, HALF, TWO = Decimal(1), Decimal(0), Decimal("0.5"), Decimal(2)
_CTX = Context(prec=28)                 # fixed precision for the mean/variance/sqrt (no float anywhere)

LOW, MEDIUM, HIGH = "Low", "Medium", "High"


@dataclass(frozen=True)
class RiskState:
    window_open_ms: int | None = None
    samples: tuple[tuple[int, Decimal], ...] = ()   # (sample time ms, Up mid), oldest first
    last_second: int | None = None                   # epoch second of the newest sample


@dataclass(frozen=True)
class Risk:
    level: str | None            # "Low" / "Medium" / "High", or None with too few samples
    risk: Decimal | None         # 1 - p_eff, in [0, 1]
    p_eff: Decimal | None        # mean(q) - stdev(q)
    samples: int                 # samples inside the lookback


def add_sample(state: RiskState | None, *, now_ms: int, window_open_ms: int,
               up_bid: Decimal | None, up_ask: Decimal | None) -> RiskState:
    """Record at most one sample per second. A new window starts an empty series. Pass
    ``None`` bid/ask for a stale or empty book: it is skipped (nothing is recorded)."""
    if state is None or state.window_open_ms != window_open_ms:
        state = RiskState(window_open_ms)
    if up_bid is None or up_ask is None:
        return state
    second = now_ms // 1000
    if state.last_second == second:
        return state
    mid = _CTX.divide(_CTX.add(up_bid, up_ask), TWO)
    return RiskState(window_open_ms, state.samples + ((now_ms, mid),), second)


def mean_and_pstdev(values: list[Decimal]) -> tuple[Decimal, Decimal]:
    """Mean and POPULATION standard deviation, in Decimal (Decimal.sqrt, fixed context)."""
    n = Decimal(len(values))
    mean = _CTX.divide(sum(values, ZERO), n)
    var = _CTX.divide(sum((_CTX.power(_CTX.subtract(v, mean), 2) for v in values), ZERO), n)
    return mean, var.sqrt(_CTX)


def assess(state: RiskState | None, *, now_ms: int, lookback_s: int, low_min: Decimal, medium_min: Decimal,
           min_samples: int) -> Risk:
    """The risk over the last ``lookback_s`` seconds of this window's samples."""
    if state is None:
        return Risk(None, None, None, 0)
    since = now_ms - lookback_s * 1000
    mids = [m for t, m in state.samples if t > since]
    if len(mids) < min_samples:
        return Risk(None, None, None, len(mids))
    up_leads = mids[-1] >= HALF                      # the leader NOW (a tie counts as Up)
    q = mids if up_leads else [ONE - m for m in mids]
    mean, sd = mean_and_pstdev(q)
    p_eff = mean - sd
    risk = min(ONE, max(ZERO, ONE - p_eff))
    level = LOW if p_eff >= low_min else MEDIUM if p_eff >= medium_min else HIGH
    return Risk(level, risk, p_eff, len(mids))


def risk_pct(risk: Decimal | None) -> str | None:
    """Display text: 0.0849 -> "8" (percent, rounded half-up to a whole number)."""
    if risk is None:
        return None
    return format((risk * 100).quantize(ONE, rounding=ROUND_HALF_UP), "f")
