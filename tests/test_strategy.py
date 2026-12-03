"""view/strategy.py: the strategy indicator (pure, Decimal only, no network)."""

from __future__ import annotations

import ast
import dataclasses
from decimal import Context, Decimal
from pathlib import Path

import pytest

from view.strategy import (BPS, DOWN, GO, NO, NO_DATA, TREND_DOWN, TREND_UP, UP, WATCH, Assessment, SpotBuffer,
                           StrategyState, add_spot, effective_sd, evaluate, lead_bps_up, leading_side, returns_bps,
                           sample_stdev, sigma_bps, slot_summary, z_score, z_text)

D = Decimal
CTX = Context(prec=28)
W = 1_795_209_600_000                    # a window open (multiple of 300 s)
CLOSE = W + 300_000
P0 = D("100.01")
NUDGE = D("1e-20")
SRC = Path(__file__).resolve().parents[1] / "view" / "strategy.py"


def hist(now_s: int, n: int = 300, prices=(D("100.00"), D("100.02"))) -> tuple[tuple[int, Decimal], ...]:
    """``n`` 1 s composite samples ending at ``now_s`` (alternating prices: sigma ~ 2 bps)."""
    return tuple((now_s - n + 1 + i, prices[i % 2]) for i in range(n))


def spot_for(z: Decimal, *, now_ms: int, samples, scfg, p0: Decimal = P0, close_ms: int = CLOSE) -> Decimal:
    """The spot that gives this (signed) z: + leads Up, - leads Down. The target is nudged
    1e-20 away from zero so 28-digit rounding never lands just below it (2.5999...)."""
    z = z + (NUDGE if z >= 0 else -NUDGE)
    sigma, _ = sigma_bps(samples, now_s=now_ms // 1000, lookback_s=scfg.sigma_lookback_s)
    sd = effective_sd(sigma, D(close_ms - now_ms) / 1000)
    return p0 + p0 * z * sd / BPS


def run(scfg, st: StrategyState | None, t_ms: int, *, z: str | Decimal | None = None, spot: Decimal | None = None,
        up_ask: Decimal | None = D("0.90"), down_ask: Decimal | None = D("0.11"), p0: Decimal | None = P0,
        samples=None, window_open_ms: int = W, book_fresh: bool | None = None) -> tuple[StrategyState, Assessment]:
    """Evaluate at ``t_ms`` after W. ``z`` (signed) picks the spot; the default asks have Up at 0.90."""
    now_ms = W + t_ms
    if samples is None:
        samples = hist(now_ms // 1000)
    if z is not None:
        spot = spot_for(D(z), now_ms=now_ms, samples=samples, scfg=scfg, close_ms=window_open_ms + 300_000)
    return evaluate(st, now_ms=now_ms, window_open_ms=window_open_ms, window_close_ms=window_open_ms + 300_000,
                    p0=p0, spot=spot, spot_samples=samples, up_ask=up_ask, down_ask=down_ask, cfg=scfg,
                    book_fresh=book_fresh)


@pytest.fixture
def scfg(cfg):
    return cfg.strategy


# ------------------------------------------------------------------ sigma / sd / z


def test_returns_skip_gaps_and_bad_prices() -> None:
    samples = [(10, D("100")), (11, D("101")), (13, D("100")), (14, D("100")), (15, D("0")), (16, D("100"))]
    assert returns_bps(samples) == [(11, D("100")), (14, D("0"))]       # 10->11 and 13->14 only


def test_sample_stdev_divides_by_n_minus_1() -> None:
    sd = sample_stdev([D(x) for x in (2, 4, 4, 4, 5, 5, 7, 9)])           # sum of squares 32, n - 1 = 7
    assert sd == (D(32) / D(7)).sqrt(CTX)
    assert sample_stdev([D(1)]) is None and sample_stdev([]) is None


def test_sigma_uses_only_the_lookback() -> None:
    samples = hist(1000, n=400)
    sigma_all, n_all = sigma_bps(samples, now_s=1000, lookback_s=600)
    sigma, n = sigma_bps(samples, now_s=1000, lookback_s=300)
    assert (n_all, n) == (399, 300)
    assert sigma is not None and sigma_all is not None


@pytest.mark.parametrize(("tau", "mult"), [
    ("61", D(21)),                                         # tau > 60: tau - 40
    ("60", D(20)),                                         # tau <= 60: 60^3 / 10800 = 20 (continuous)
    ("59", D(59) ** 3 / D(10800)),
])
def test_effective_sd_around_the_60_s_boundary(tau: str, mult: Decimal) -> None:
    sigma = D(2)
    assert effective_sd(sigma, D(tau)) == CTX.multiply(sigma, CTX.divide(mult, D(1)).sqrt(CTX))


def test_both_sd_branches_meet_at_60_s() -> None:
    sigma = D("1.7")
    case_a = sigma * (D(60) - D(40)).sqrt(CTX)
    assert effective_sd(sigma, D(60)) == CTX.multiply(sigma, D(20).sqrt(CTX))
    assert abs(effective_sd(sigma, D(60)) - case_a) < D("1e-25")
    assert effective_sd(sigma, D("60.001")) > effective_sd(sigma, D(60)) > effective_sd(sigma, D("59.999"))


@pytest.mark.parametrize("t_ms", [239_000, 240_000, 241_000])          # tau 61 / 60 / 59 through evaluate
def test_evaluate_uses_the_right_sd_branch(scfg, t_ms: int) -> None:
    _, a = run(scfg, None, t_ms, spot=D("100.20"))
    assert a.sd == effective_sd(a.sigma_bps, a.tau_s)
    assert a.tau_s == D(300_000 - t_ms) / 1000
    assert a.z == CTX.divide(a.lead_bps, a.sd)


def test_sd_zero_is_no_data_not_infinite_z(scfg) -> None:
    flat = hist(int((W + 150_000) / 1000), prices=(D("100.00"), D("100.00")))
    _, a = run(scfg, None, 150_000, spot=D("101"), samples=flat)
    assert (a.state, a.reason, a.z) == (NO_DATA, "no volatility (sd 0)", None)
    assert a.sigma_bps == 0
    assert z_score(D(5), D(0)) is None
    assert effective_sd(D(2), D(0)) == 0 and effective_sd(D(2), D(-1)) == 0


def test_fewer_than_120_returns_is_no_data(scfg) -> None:
    now_s = (W + 150_000) // 1000
    _, a = run(scfg, None, 150_000, z="3", samples=hist(now_s, n=120))     # 120 samples = 119 returns
    assert (a.state, a.reason, a.history_s) == (NO_DATA, "sigma history 119/120 s", 119)
    _, a = run(scfg, None, 150_000, z="3", samples=hist(now_s, n=121))     # exactly 120 returns
    assert a.state == GO and a.history_s == 120


def test_gaps_do_not_count_as_history(scfg) -> None:
    now_s = (W + 150_000) // 1000
    gappy = tuple(s for s in hist(now_s, n=300) if s[0] % 3)            # every third second missing
    _, a = run(scfg, None, 150_000, spot=D("100.5"), samples=gappy)
    assert a.history_s < 120 and a.state == NO_DATA


def test_tie_goes_to_up(scfg) -> None:
    assert leading_side(D(0)) == UP and leading_side(D("-0.0001")) == DOWN
    assert lead_bps_up(P0, P0) == 0
    _, a = run(scfg, None, 150_000, spot=P0)
    assert (a.side, a.lead_bps, a.z, a.state) == (UP, D(0), D(0), NO)
    assert a.reason == "z 0.0, need 2.0"


def test_down_side_uses_the_down_ask(scfg) -> None:
    _, a = run(scfg, None, 150_000, z="-3", up_ask=D("0.11"), down_ask=D("0.92"))
    assert (a.state, a.side, a.ask) == (GO, DOWN, D("0.92"))
    assert a.lead_bps > 0 and a.z > D("2.99")


# ------------------------------------------------------------------ ask band


@pytest.mark.parametrize(("ask", "state", "reason"), [
    ("0.85", GO, None),
    ("0.98", GO, None),
    ("0.80", NO, "ask 80¢, avoid band"),
    ("0.8499", NO, "ask 84.99¢, avoid band"),
    ("0.9801", WATCH, "ask 98.01¢, too high"),
    ("0.99", WATCH, "ask 99¢, too high"),
    ("0.79", WATCH, "ask 79¢, too low"),
])
def test_ask_band_edges(scfg, ask: str, state: str, reason: str | None) -> None:
    _, a = run(scfg, None, 150_000, z="3", up_ask=D(ask))
    assert a.state == state
    if reason:
        assert a.reason == reason


def test_avoid_band_beats_a_high_z_and_a_watch_z(scfg) -> None:
    assert run(scfg, None, 150_000, z="4", up_ask=D("0.82"))[1].state == NO
    assert run(scfg, None, 150_000, z="2.2", up_ask=D("0.82"))[1].state == NO


# ------------------------------------------------------------------ z thresholds


def test_z_thresholds(scfg) -> None:
    a = run(scfg, None, 150_000, z="1.9")[1]
    assert (a.state, a.reason) == (NO, "z 1.9, need 2.0")
    a = run(scfg, None, 150_000, z="2.2")[1]
    assert (a.state, a.reason) == (WATCH, "z 2.2, need 2.5")
    a = run(scfg, None, 150_000, z="2.6")[1]
    assert (a.state, a.reason) == (GO, "ask 90¢")


def test_z_exactly_at_the_thresholds_is_inclusive(scfg) -> None:
    _, a = run(scfg, None, 150_000, z="2.5")
    exact = dataclasses.replace(scfg, z_go=a.z)                           # z_go == the computed z, exactly
    assert run(exact, None, 150_000, z="2.5")[1].state == GO
    exact = dataclasses.replace(scfg, z_watch=a.z, z_hold=a.z + 1, z_go=a.z + 2)
    assert run(exact, None, 150_000, z="2.5")[1].state == WATCH


def test_reason_text_never_rounds_up_to_the_threshold() -> None:
    assert z_text(D("2.49")) == "2.4" and z_text(D("2.5")) == "2.5" and z_text(D("0")) == "0.0"


# ------------------------------------------------------------------ hysteresis


def test_hysteresis_holds_go_until_below_z_hold(scfg) -> None:
    st, a = run(scfg, None, 150_000, z="2.5")
    assert a.state == GO
    st, a = run(scfg, st, 151_000, z="2.4")
    assert (a.state, a.reason) == (GO, "ask 90¢ · holding")
    st, a = run(scfg, st, 152_000, z="2.29")
    assert a.state == WATCH
    st, a = run(scfg, st, 153_000, z="2.4")                               # re-entry needs 2.5 again
    assert a.state == WATCH and st.go_side is None


def test_held_go_is_lost_when_the_ask_leaves_the_band(scfg) -> None:
    st, _ = run(scfg, None, 150_000, z="2.6")
    st, a = run(scfg, st, 151_000, z="2.4", up_ask=D("0.99"))
    assert a.state == WATCH and st.go_side is None


def test_go_is_lost_below_20_seconds_left(scfg) -> None:
    st, a = run(scfg, None, 279_000, z="3")
    assert a.state == GO
    st, a = run(scfg, st, 280_000, z="3")                                 # tau exactly 20: still GO
    assert a.state == GO and a.tau_s == 20
    st, a = run(scfg, st, 280_250, z="3")                                 # tau 19.75
    assert (a.state, a.reason) == (NO, "19 s left, need 20")
    assert st.go_side is None


def test_a_leader_flip_drops_the_latch(scfg) -> None:
    st, _ = run(scfg, None, 150_000, z="2.6")
    st, a = run(scfg, st, 151_000, z="-2.4", up_ask=D("0.11"), down_ask=D("0.90"))
    assert (a.side, a.state) == (DOWN, WATCH)


def test_no_data_drops_the_latch(scfg) -> None:
    st, _ = run(scfg, None, 150_000, z="2.6")
    st, a = run(scfg, st, 151_000, z="2.6", up_ask=None)
    assert (a.state, a.reason) == (NO_DATA, "book stale") and st.go_side is None
    st, a = run(scfg, st, 152_000, z="2.4")
    assert a.state == WATCH


@pytest.mark.parametrize(("kw", "reason"), [
    ({"p0": None}, "waiting for price to beat"),
    ({"spot": None}, "spot stale"),
    ({"up_ask": None}, "book stale"),
    ({"up_ask": D("0")}, "book stale"),
])
def test_no_data_reasons(scfg, kw: dict, reason: str) -> None:
    args = {"spot": D("100.5"), **kw}
    _, a = run(scfg, None, 150_000, **args)
    assert (a.state, a.reason) == (NO_DATA, reason)


# ------------------------------------------------------------------ trend and don't add


def test_trend_compares_with_z_10_seconds_ago(scfg) -> None:
    st, a = run(scfg, None, 100_000, z="2.1")
    assert a.trend is None                                               # no history yet
    for i in range(1, 10):
        st, a = run(scfg, st, 100_000 + i * 1000, z="2.2")
    assert a.trend is None                                               # only 9 s of history
    st, a = run(scfg, st, 110_000, z="2.2")
    assert a.trend == TREND_UP                                           # 2.2 now vs 2.1 ten seconds ago
    st, a = run(scfg, st, 120_000, z="2.0")
    assert a.trend == TREND_DOWN


def test_trend_reads_old_z_from_the_current_leader(scfg) -> None:
    st, _ = run(scfg, None, 100_000, z="-2", up_ask=D("0.11"), down_ask=D("0.90"))   # Down led by 2
    st, a = run(scfg, st, 110_000, z="1")                                            # Up leads by 1 now
    assert a.trend == TREND_UP                                                       # -2 -> +1 for Up


def test_dont_add_when_z_is_below_the_first_go(scfg) -> None:
    st, a = run(scfg, None, 150_000, z="3")
    assert a.state == GO and not a.dont_add                              # the first GO itself
    st, a = run(scfg, st, 151_000, z="2.6")
    assert a.state == GO and a.dont_add
    st, a = run(scfg, st, 152_000, z="3.2")
    assert not a.dont_add
    st, a = run(scfg, st, 153_000, z="1.5")                              # flag holds even after GO is lost
    assert a.state == NO and a.dont_add
    st, a = run(scfg, st, 154_000, z="-2.6", up_ask=D("0.11"), down_ask=D("0.90"))
    assert not a.dont_add                                                # Down never went GO


# ------------------------------------------------------------------ new window


def test_everything_but_the_spot_buffer_resets_each_window(scfg) -> None:
    st, a = run(scfg, None, 270_000, z="3")
    st, _ = run(scfg, st, 275_000, z="2.6")
    assert st.go_side == UP and st.first_go_z and st.z_hist
    # One second into the next window; the spot samples span the boundary (not reset).
    st, a = run(scfg, st, 301_000, z="2.4", window_open_ms=W + 300_000)
    assert st.window_open_ms == W + 300_000
    assert a.state == WATCH                                              # latch gone: 2.4 is not GO
    assert not a.dont_add and a.trend is None
    assert st.first_go_z == () and len(st.z_hist) == 1
    assert a.history_s >= scfg.min_sigma_history_s                       # sigma history carried over


# ------------------------------------------------------------------ spot buffer


def test_add_spot_keeps_one_sample_per_second_the_first_seen() -> None:
    b = None
    for ms, price in [(1_000, "1"), (1_250, "2"), (1_999, "3"), (2_000, "4"), (2_500, "5")]:
        b = add_spot(b, now_ms=W + ms, spot=D(price), keep_s=300)
    assert [p for _, p in b.samples] == [D("1"), D("4")]


def test_add_spot_none_or_bad_price_records_a_gap() -> None:
    b = add_spot(None, now_ms=W + 1_000, spot=D("1"), keep_s=300)
    b = add_spot(b, now_ms=W + 2_000, spot=None, keep_s=300)
    b = add_spot(b, now_ms=W + 3_000, spot=D("0"), keep_s=300)
    b = add_spot(b, now_ms=W + 4_000, spot=D("2"), keep_s=300)
    assert [s - W // 1000 for s, _ in b.samples] == [1, 4]
    assert add_spot(None, now_ms=W, spot=None, keep_s=300) == SpotBuffer()


def test_add_spot_keeps_lookback_plus_one_seconds_across_windows() -> None:
    b = None
    for i in range(400):                                          # 400 s, crossing a window boundary
        b = add_spot(b, now_ms=W + 200_000 + i * 1000, spot=D("100") + i, keep_s=300)
    assert len(b.samples) == 302                                  # keep_s + 1 seconds back, plus now
    _, n = sigma_bps(b.samples, now_s=b.samples[-1][0], lookback_s=300)
    assert n == 300


# ------------------------------------------------------------------ slot summary


def a_go(side: str, z: str) -> Assessment:
    return Assessment(GO, "", side=side, z=D(z))


def test_slot_summary_with_no_or_one_go() -> None:
    assert slot_summary([("BTC", None), ("ETH", Assessment(WATCH, "", side=UP, z=D("2.2")))]) == \
        {"go": [], "same_direction": []}
    assert slot_summary([("BTC", a_go(UP, "2.6")), ("ETH", None)]) == \
        {"go": [{"coin": "BTC", "side": UP, "z": D("2.6")}], "same_direction": []}


def test_slot_summary_best_is_the_highest_exact_z() -> None:
    s = slot_summary([("BTC", a_go(UP, "2.71")), ("ETH", a_go(UP, "2.79")), ("SOL", a_go(DOWN, "3"))])
    assert [g["coin"] for g in s["go"]] == ["SOL", "ETH", "BTC"]
    assert s["same_direction"] == [{"side": UP, "count": 2, "best_coin": "ETH", "best_z": D("2.79")}]
    assert z_text(D("2.71")) == z_text(D("2.79")) == "2.7"       # same text, still the right best


def test_slot_summary_opposite_directions_are_not_a_warning() -> None:
    s = slot_summary([("BTC", a_go(UP, "2.6")), ("ETH", a_go(DOWN, "2.6"))])
    assert len(s["go"]) == 2 and s["same_direction"] == []


def test_slot_summary_exact_tie_goes_to_config_order() -> None:
    s = slot_summary([("BTC", a_go(DOWN, "2.6")), ("ETH", a_go(DOWN, "2.6")), ("XRP", a_go(DOWN, "2.6"))])
    assert s["same_direction"][0]["best_coin"] == "BTC" and s["same_direction"][0]["count"] == 3


# ------------------------------------------------------------------ purity, no floats


def test_no_floats_anywhere(scfg) -> None:
    _, a = run(scfg, None, 150_000, z="2.6")
    for v in (a.z, a.lead_bps, a.sigma_bps, a.sd, a.tau_s, a.ask):
        assert isinstance(v, Decimal)
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, float)]
    assert "float" not in {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}


def test_strategy_module_is_pure() -> None:
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | \
              {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert modules <= {"__future__", "collections.abc", "dataclasses", "decimal"}


def test_go_reason_is_the_ask_or_the_ask_holding(scfg) -> None:
    """GO reasons: "ask N¢" for a GO that meets z_go, "ask N¢ · holding" only for a GO kept
    by hysteresis (z_hold <= z < z_go). z itself is shown next to the pill, never here."""
    import re

    form = re.compile(r"ask \d+(\.\d+)?¢( · holding)?")
    st, fresh = run(scfg, None, 150_000, z="3", up_ask=D("0.85"))
    st, still_high = run(scfg, st, 151_000, z="2.6", up_ask=D("0.98"))      # latched, but z >= z_go
    st, held = run(scfg, st, 152_000, z="2.4", up_ask=D("0.90"))            # latched, z_hold <= z < z_go
    assert [a.state for a in (fresh, still_high, held)] == [GO, GO, GO]
    assert (fresh.reason, still_high.reason, held.reason) == ("ask 85¢", "ask 98¢", "ask 90¢ · holding")
    for a in (fresh, still_high, held):
        assert form.fullmatch(a.reason) and "z" not in a.reason


# ------------------------------------------------------------------ z_blend (log only)

from view.strategy import z_blend  # noqa: E402

CLOSE_ZB = W + 300_000


def zb_case(side, *, spot, m, tau="30", sd="10", z="1", n=30):
    """Assessment at tau seconds left, with n 1 s samples of value m inside the last minute."""
    now = CLOSE_ZB - int(D(tau) * 1000)
    first = (CLOSE_ZB - 60_000) // 1000
    samples = tuple((first + i, D(m)) for i in range(n))
    a = Assessment(GO, "", side=side, z=D(z), sd=D(sd), tau_s=D(tau))
    return z_blend(a, p0=D("100"), spot=D(spot), spot_samples=samples, window_close_ms=CLOSE_ZB, now_ms=now)


def test_z_blend_equals_z_before_the_last_minute() -> None:
    for tau in ("61", "120", "299"):
        assert zb_case(UP, spot="101", m="90", tau=tau, z="2.71") == D("2.71")


def test_z_blend_inside_the_last_minute_by_hand() -> None:
    # tau 30: s = 30, m = 100, spot 101 -> E = (30*100 + 30*101)/60 = 100.5 -> lead +50 bps; / sd 10 = 5
    assert zb_case(UP, spot="101", m="100") == D(5)


def test_z_blend_is_negative_when_the_blended_lead_is_behind() -> None:
    # Up leads now (spot 101 > p0 100), but the fixed half-minute averaged 98: E = 99.5 -> -50 bps -> -5
    assert zb_case(UP, spot="101", m="98") == D(-5)
    # mirrored: Down leads now (spot 99), the fixed samples averaged 102: E = 100.5 -> +50 for Up = -5 for Down
    assert zb_case(DOWN, spot="99", m="102") == D(-5)


def test_z_blend_averages_only_the_samples_present_and_is_blank_without_any() -> None:
    assert zb_case(UP, spot="101", m="100", n=5) == D(5)                  # 5 of 30 present: their mean
    assert zb_case(UP, spot="101", m="100", n=0) is None
    a = Assessment(GO, "", side=UP, z=D(1), sd=D(0), tau_s=D(30))
    assert z_blend(a, p0=D(100), spot=D(101), spot_samples=((CLOSE_ZB // 1000 - 50, D(100)),),
                   window_close_ms=CLOSE_ZB, now_ms=CLOSE_ZB - 30_000) is None          # sd 0
    assert z_blend(None, p0=D(100), spot=D(101), spot_samples=(), window_close_ms=CLOSE_ZB, now_ms=CLOSE_ZB) is None


def test_states_never_read_z_blend() -> None:
    src = (Path(__file__).resolve().parents[1] / "view" / "strategy.py").read_text(encoding="utf-8")
    evaluate_src = src.split("def evaluate(", 1)[1].split("\ndef ", 1)[0]
    assert "z_blend" not in evaluate_src
    for other in ("app.py", "state.py", "alerts.py", "notify.py"):
        text = (Path(__file__).resolve().parents[1] / "view" / other).read_text(encoding="utf-8")
        uses = [line for line in text.splitlines() if "z_blend" in line]
        assert other == "app.py" or not uses, other                       # only the logger path in app.py



# ------------------------------------------------------------------ "no ask" (fresh book, empty side)


def test_fresh_book_with_no_leading_ask_is_no_with_z(scfg) -> None:
    _, a = run(scfg, None, 150_000, z="3", up_ask=None, book_fresh=True)
    assert (a.state, a.reason, a.side) == (NO, "no ask", UP)
    assert a.z is not None and a.z > D("2.99") and a.ask is None          # z still computed for page and log


def test_stale_book_is_still_no_data(scfg) -> None:
    _, a = run(scfg, None, 150_000, z="3", up_ask=None, down_ask=None, book_fresh=False)
    assert (a.state, a.reason) == (NO_DATA, "book stale")


def test_an_empty_trailing_side_does_not_change_the_leader(scfg) -> None:
    _, a = run(scfg, None, 150_000, z="3", up_ask=D("0.90"), down_ask=None, book_fresh=True)
    assert a.state == GO                                                  # Up leads; Down's emptiness is irrelevant
    _, a = run(scfg, None, 150_000, z="-3", up_ask=None, down_ask=D("0.90"), book_fresh=True)
    assert (a.state, a.side) == (GO, DOWN)


def test_no_ask_beats_the_other_no_rules(scfg) -> None:
    _, a = run(scfg, None, 290_000, z="3", up_ask=None, book_fresh=True)    # 10 s left
    assert (a.state, a.reason) == (NO, "no ask")


def test_a_held_go_that_hits_no_ask_needs_2_5_again(scfg) -> None:
    st, a = run(scfg, None, 150_000, z="2.6", book_fresh=True)
    assert a.state == GO
    st, a = run(scfg, st, 151_000, z="2.4", up_ask=None, book_fresh=True)
    assert (a.state, a.reason) == (NO, "no ask") and st.go_side is None
    st, a = run(scfg, st, 152_000, z="2.4", book_fresh=True)                 # ask back, z 2.4: not enough
    assert a.state == WATCH
    st, a = run(scfg, st, 153_000, z="2.5", book_fresh=True)
    assert a.state == GO
