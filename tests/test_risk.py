"""view/risk.py: the per-coin risk indicator (pure, Decimal only)."""

from __future__ import annotations

import ast
from decimal import Decimal
from pathlib import Path

import pytest

from view.risk import HIGH, LOW, MEDIUM, Risk, RiskState, add_sample, assess, mean_and_pstdev, risk_pct

W = 1_795_209_600_000
D = Decimal


def series(mids, *, start_s: int = 1, window: int = W, state: RiskState | None = None, step_s: int = 1) -> RiskState:
    """One sample per second from Up mids given as strings (bid/ask = mid -/+ 0.01)."""
    for i, m in enumerate(mids):
        t = window + (start_s + i * step_s) * 1000
        if m is None:
            state = add_sample(state, now_ms=t, window_open_ms=window, up_bid=None, up_ask=None)
        else:
            state = add_sample(state, now_ms=t, window_open_ms=window, up_bid=D(m) - D("0.01"), up_ask=D(m) + D("0.01"))
    return state


def risk_of(state: RiskState, now_s: int, **kw) -> Risk:
    params = dict(lookback_s=30, low_min=D("0.90"), medium_min=D("0.75"), min_samples=10)
    params.update(kw)
    return assess(state, now_ms=W + now_s * 1000, **params)


# ------------------------------------------------------------------ formula


def test_steady_series_is_low_with_zero_stdev() -> None:
    st = series(["0.95"] * 30)
    r = risk_of(st, 30)
    assert r == Risk(LOW, D("0.05"), D("0.95"), 30)
    assert mean_and_pstdev([D("0.95")] * 30) == (D("0.95"), D(0))
    assert risk_pct(r.risk) == "5"


def test_population_stdev_is_exact_decimal() -> None:
    mean, sd = mean_and_pstdev([D(x) for x in (2, 4, 4, 4, 5, 5, 7, 9)])   # textbook: mean 5, pop. stdev 2
    assert (mean, sd) == (D(5), D(2))
    assert isinstance(mean, Decimal) and isinstance(sd, Decimal)


def test_oscillation_lowers_p_eff_even_with_the_same_mean() -> None:
    steady = risk_of(series(["0.92"] * 30), 30)
    shaky = risk_of(series(["0.86", "0.98"] * 15), 30)          # same mean 0.92, stdev 0.06
    assert steady.p_eff == D("0.92") and steady.level == LOW
    assert shaky.p_eff == D("0.86") and shaky.level == MEDIUM
    assert shaky.risk > steady.risk


def test_a_leader_flip_inside_the_lookback_pushes_to_high() -> None:
    st = series(["0.95"] * 20 + ["0.30"] * 10)                    # Up led, now Down leads (Up mid 0.30)
    r = risk_of(st, 30)
    # judged from the CURRENT leader (Down): q = 1 - m -> twenty 0.05s and ten 0.70s
    assert r.level == HIGH and r.p_eff < D("0.75")
    mean, _ = mean_and_pstdev([D("0.05")] * 20 + [D("0.70")] * 10)
    assert mean == D("8") / D("30")                               # the flip drags the average down


def test_down_leader_is_judged_from_the_down_side() -> None:
    r = risk_of(series(["0.05"] * 30), 30)                       # Up mid 0.05 -> Down leads at 0.95
    assert r.level == LOW and r.p_eff == D("0.95")


def test_risk_is_clamped_to_zero_one() -> None:
    r = risk_of(series(["0.99"] * 30), 30)
    assert D(0) <= r.risk <= D(1)
    # Newest mid exactly 0.50 (a tie counts as Up) after 29 at 0.01: q is mostly 0.01, so
    # mean(q) ~ 0.03 < stdev(q) ~ 0.09 and p_eff goes negative; the risk is clamped to 1.
    wild = risk_of(series(["0.01"] * 29 + ["0.50"]), 30)
    assert wild.p_eff < D(0) and wild.risk == D(1) and wild.level == HIGH


# ------------------------------------------------------------------ thresholds


@pytest.mark.parametrize(("mid", "level"), [
    ("0.90", LOW),          # exactly low_min -> Low
    ("0.8999", MEDIUM),
    ("0.75", MEDIUM),       # exactly medium_min -> Medium
    ("0.7499", HIGH),
    ("0.10", LOW),          # Down leads at exactly 0.90 -> Low
    ("0.25", MEDIUM),       # Down leads at exactly 0.75 -> Medium
])
def test_thresholds_are_inclusive_at_the_bottom(mid: str, level: str) -> None:
    assert risk_of(series([mid] * 30), 30).level == level


def test_thresholds_come_from_the_arguments() -> None:
    st = series(["0.85"] * 30)
    assert risk_of(st, 30).level == MEDIUM
    assert risk_of(st, 30, low_min=D("0.80")).level == LOW
    assert risk_of(st, 30, low_min=D("0.95"), medium_min=D("0.90")).level == HIGH


# ------------------------------------------------------------------ samples


def test_fewer_than_min_samples_gives_no_level() -> None:
    assert risk_of(series(["0.95"] * 9), 9) == Risk(None, None, None, 9)
    assert risk_of(series(["0.95"] * 10), 10).level == LOW
    assert risk_of(None, 10) == Risk(None, None, None, 0)
    assert risk_pct(None) is None


def test_stale_samples_are_skipped_not_counted() -> None:
    st = series(["0.95", None, None, "0.95", None])
    assert len(st.samples) == 2
    st = add_sample(st, now_ms=W + 9_000, window_open_ms=W, up_bid=D("0.94"), up_ask=None)   # one side missing
    assert len(st.samples) == 2


def test_at_most_one_sample_per_second() -> None:
    st = add_sample(None, now_ms=W + 1_000, window_open_ms=W, up_bid=D("0.94"), up_ask=D("0.96"))
    st = add_sample(st, now_ms=W + 1_250, window_open_ms=W, up_bid=D("0.10"), up_ask=D("0.12"))
    st = add_sample(st, now_ms=W + 1_999, window_open_ms=W, up_bid=D("0.10"), up_ask=D("0.12"))
    assert [m for _, m in st.samples] == [D("0.95")]
    st = add_sample(st, now_ms=W + 2_000, window_open_ms=W, up_bid=D("0.10"), up_ask=D("0.12"))
    assert [m for _, m in st.samples] == [D("0.95"), D("0.11")]


def test_stale_tick_does_not_block_a_fresh_sample_in_the_same_second() -> None:
    st = add_sample(None, now_ms=W + 1_000, window_open_ms=W, up_bid=None, up_ask=None)
    st = add_sample(st, now_ms=W + 1_500, window_open_ms=W, up_bid=D("0.94"), up_ask=D("0.96"))
    assert len(st.samples) == 1


def test_samples_reset_at_each_new_window() -> None:
    st = series(["0.95"] * 30)
    st = add_sample(st, now_ms=W + 301_000, window_open_ms=W + 300_000, up_bid=D("0.50"), up_ask=D("0.52"))
    assert st.window_open_ms == W + 300_000 and [m for _, m in st.samples] == [D("0.51")]
    assert assess(st, now_ms=W + 301_000, lookback_s=30, low_min=D("0.90"), medium_min=D("0.75"),
                  min_samples=10).level is None


def test_only_the_last_lookback_seconds_count() -> None:
    st = series(["0.30"] * 20 + ["0.95"] * 30)                    # the flip is older than 30 s ...
    r = risk_of(st, 50)
    assert r.samples == 30 and r.level == LOW                     # ... so it no longer counts
    assert risk_of(st, 50, lookback_s=50).level == HIGH          # a longer lookback still sees it


@pytest.mark.parametrize(("risk", "text"), [("0.085", "9"), ("0.0849", "8"), ("0", "0"), ("1", "100"),
                                            ("0.005", "1")])
def test_risk_pct_rounds_half_up_to_whole_percent(risk: str, text: str) -> None:
    assert risk_pct(D(risk)) == text


# ------------------------------------------------------------------ no floats, pure


def test_no_floats_anywhere() -> None:
    st = series(["0.86", "0.98"] * 15)
    r = risk_of(st, 30)
    assert all(isinstance(m, Decimal) for _, m in st.samples)
    assert isinstance(r.risk, Decimal) and isinstance(r.p_eff, Decimal)
    tree = ast.parse((Path(__file__).resolve().parents[1] / "view" / "risk.py").read_text(encoding="utf-8"))
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, float)]
    assert "float" not in {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}


def test_risk_module_is_pure() -> None:
    tree = ast.parse((Path(__file__).resolve().parents[1] / "view" / "risk.py").read_text(encoding="utf-8"))
    modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | \
              {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert modules <= {"__future__", "dataclasses", "decimal"}
