"""view/alerts.py: the pure alert rules from CLAUDE.md ("Alerts", v1 spec)."""

from __future__ import annotations

import ast
from decimal import Decimal
from pathlib import Path

import pytest

from view.alerts import (
    DOWN,
    MAX_TICK_GAP_MS,
    UP,
    ClockState,
    SideObservation,
    level_label,
    update_clock,
    update_levels,
    update_side,
    valid_ask,
)
from view.config import ClockAlert, LevelAlert

LEVELS = (LevelAlert(Decimal("0.88"), "Tink"), LevelAlert(Decimal("0.91"), "Glass"),
          LevelAlert(Decimal("0.96"), "Hero"))
W = 1_795_209_600_000            # a window open (2026-11-20T21:20:00Z)
W2 = W + 300_000                 # the next window


def run(asks, *, window=W, connects=0, state=None, coin="ETH", side=UP):
    """Feed a sequence of asks (str, None, or (ask, connects) / (ask, connects, window))."""
    fired = []
    for item in asks:
        a, c, w = (item + (window,))[:3] if isinstance(item, tuple) else (item, connects, window)
        state, events = update_side(state, coin=coin, side=side, window_open_ms=w,
                                    ask=None if a is None else Decimal(a), connects=c, levels=LEVELS)
        fired += [(e.message, format(e.ask, "f")) for e in events]
    return state, fired


# ------------------------------------------------------------------- levels


def test_upward_crossing_fires_once_with_message_and_ask() -> None:
    _, fired = run(["0.85", "0.90", "0.92"])
    assert fired == [("ETH Up 88", "0.90"), ("ETH Up 91", "0.92")]


def test_reaching_the_level_exactly_fires() -> None:
    assert run(["0.90", "0.91"])[1] == [("ETH Up 91", "0.91")]


def test_one_jump_over_several_levels_fires_each() -> None:
    assert [m for m, _ in run(["0.50", "0.97"])[1]] == ["ETH Up 88", "ETH Up 91", "ETH Up 96"]


def test_downward_moves_and_staying_below_never_fire() -> None:
    assert run(["0.95", "0.90", "0.80", "0.87", "0.86"])[1] == []


def test_first_ask_of_a_window_is_a_silent_baseline() -> None:
    """Startup mid-window: levels already reached count as fired, silently."""
    state, fired = run(["0.92"])
    assert fired == [] and state.fired == {Decimal("0.88"), Decimal("0.91")}
    _, fired = run(["0.97"], state=state)
    assert fired == [("ETH Up 96", "0.97")]                 # only the level not yet reached


def test_startup_baseline_above_level_then_dip_and_back_never_fires() -> None:
    """Spec: startup mid-window, levels already reached count as fired, silently.
    First price 0.93 (silent), dip to 0.85, back to 0.92: no "91" (and no "88")."""
    state, fired = run(["0.93", "0.85", "0.92"])
    assert fired == []
    assert state.fired == {Decimal("0.88"), Decimal("0.91")}
    _, fired = run(["0.96"], state=state)
    assert fired == [("ETH Up 96", "0.96")]                  # a level never reached still fires


def test_reconnect_baseline_above_never_fired_level_then_dip_and_back_never_fires() -> None:
    """0.91 never fired before the disconnect (ask was 0.85). The post-reconnect baseline
    is 0.93, so 0.91 now counts as reached: dip to 0.85 and back to 0.92 -> no "91"."""
    state, fired = run([("0.80", 0), ("0.85", 0)])
    assert fired == [] and Decimal("0.91") not in state.fired
    state, fired = run([(None, 0), ("0.93", 1), ("0.85", 1), ("0.92", 1)], state=state)
    assert fired == []
    assert state.fired == {Decimal("0.88"), Decimal("0.91")} and state.connects == 1


def test_at_most_once_per_window_coin_side_level() -> None:
    _, fired = run(["0.90", "0.92", "0.85", "0.93", "0.80", "0.95"])
    assert fired == [("ETH Up 91", "0.92")]


def test_new_window_resets_and_starts_with_a_baseline() -> None:
    state, fired = run(["0.90", "0.92"])
    assert fired == [("ETH Up 91", "0.92")]
    state, fired = run([("0.50", 0, W2), ("0.92", 0, W2)], state=state)
    assert fired == [("ETH Up 88", "0.92"), ("ETH Up 91", "0.92")]   # fires again in the new window
    assert state.window_open_ms == W2


def test_new_window_first_ask_above_levels_is_silent() -> None:
    state, _ = run(["0.80"])
    state, fired = run([("0.93", 0, W2)], state=state)
    assert fired == [] and state.fired == {Decimal("0.88"), Decimal("0.91")}


@pytest.mark.parametrize("gap", [None, "0", "1.5", "-0.1"])
def test_stale_or_empty_gap_is_not_below(gap) -> None:
    """A gap keeps the last VALID ask; the next valid ask is compared with it."""
    _, fired = run(["0.90", gap, gap, "0.92"])
    assert fired == [("ETH Up 91", "0.92")]                  # 0.90 -> (gap) -> 0.92 crosses 0.91
    _, fired = run(["0.92", gap, "0.95"])
    assert fired == []                                        # the gap did not count as "below"


def test_gap_before_any_valid_ask_then_baseline() -> None:
    _, fired = run([None, None, "0.92", "0.97"])
    assert fired == [("ETH Up 96", "0.97")]


def test_reconnect_rebaselines_silently() -> None:
    """After a reconnect the first ask is a baseline: 0.85 before, 0.92 after -> no alert."""
    state, fired = run([("0.85", 0), (None, 0), ("0.92", 1)])
    assert fired == [] and state.fired == {Decimal("0.88"), Decimal("0.91")} and state.connects == 1
    _, fired = run([("0.97", 1)], state=state)
    assert fired == [("ETH Up 96", "0.97")]                  # normal crossings resume after it


def test_reconnect_never_clears_levels_already_fired_in_the_window() -> None:
    """Revision 3: 0.91 fires at 0.92, ask drops to 0.85, reconnect, back to 0.92: no second "91"."""
    state, fired = run([("0.90", 0), ("0.92", 0)])
    assert fired == [("ETH Up 91", "0.92")]
    state, fired = run([("0.85", 0), (None, 0), ("0.85", 1), ("0.92", 1), ("0.86", 1), ("0.93", 1)], state=state)
    assert fired == []
    assert Decimal("0.91") in state.fired and Decimal("0.88") in state.fired


def test_reconnect_baseline_below_a_level_still_allows_that_level_later() -> None:
    state, _ = run([("0.80", 0), ("0.83", 1)])               # reconnect baseline at 0.83
    _, fired = run([("0.89", 1)], state=state)
    assert fired == [("ETH Up 88", "0.89")]


def test_coins_and_sides_are_independent() -> None:
    obs = lambda up, down: [SideObservation("BTC", UP, W, Decimal(up)), SideObservation("BTC", DOWN, W, Decimal(down)),
                            SideObservation("ETH", UP, W, Decimal(up))]
    states, events = update_levels({}, obs("0.85", "0.10"), connects=0, levels=LEVELS)
    assert events == []
    states, events = update_levels(states, obs("0.89", "0.90"), connects=0, levels=LEVELS)
    assert sorted(e.message for e in events) == ["BTC Down 88", "BTC Up 88", "ETH Up 88"]
    states2, _ = update_levels(states, [], connects=0, levels=LEVELS)
    assert states2 == states and states2 is not states             # pure: a new dict each time


def test_down_side_uses_its_own_ask() -> None:
    _, fired = run(["0.87", "0.88"], side=DOWN, coin="XRP")
    assert fired == [("XRP Down 88", "0.88")]


def test_sound_comes_from_the_level() -> None:
    _, events = update_side(update_side(None, coin="ETH", side=UP, window_open_ms=W, ask=Decimal("0.9"),
                                        connects=0, levels=LEVELS)[0],
                            coin="ETH", side=UP, window_open_ms=W, ask=Decimal("0.96"), connects=0, levels=LEVELS)
    assert [(e.level, e.sound) for e in events] == [(Decimal("0.91"), "Glass"), (Decimal("0.96"), "Hero")]


@pytest.mark.parametrize(("level", "label"), [("0.91", "91"), ("0.88", "88"), ("0.885", "88.5"), ("0.9", "90"),
                                              ("0.960", "96")])
def test_level_label(level: str, label: str) -> None:
    assert level_label(Decimal(level)) == label


@pytest.mark.parametrize(("ask", "ok"), [("0.5", True), ("1", True), ("0", False), ("1.01", False),
                                         ("-0.2", False), ("NaN", False)])
def test_valid_ask(ask: str, ok: bool) -> None:
    assert (valid_ask(Decimal(ask)) is not None) is ok
    assert valid_ask(None) is None


# -------------------------------------------------------------------- clock

CLOCK = (ClockAlert(0, "New window"), ClockAlert(120, "Risk window"), ClockAlert(160, "Safe window"),
         ClockAlert(210, "Thirty seconds"), ClockAlert(240, "Stop. Averaging minute."))


def ticks(times_ms, *, state=None, late_s=3.0):
    state = state or ClockState()
    fired, skipped = [], []
    for t in times_ms:
        state, f, s = update_clock(state, t, CLOCK, max_late_s=late_s)
        fired += [(e.window_open_ms, e.at_s) for e in f]
        skipped += [(e.window_open_ms, e.at_s) for e in s]
    return state, fired, skipped


def every(start_ms, end_ms, step_ms=250):
    return range(start_ms, end_ms + 1, step_ms)


def test_first_tick_is_a_silent_baseline() -> None:
    _, fired, _ = ticks([W + 130_000])                      # started at 130 s: 0 and 120 already passed
    assert fired == []


def test_whole_window_fires_each_offset_once_in_order() -> None:
    _, fired, skipped = ticks(every(W - 1_000, W2 + 1_000))
    assert fired == [(W, 0), (W, 120), (W, 160), (W, 210), (W, 240), (W2, 0)]
    assert skipped == []


def test_wrap_from_299_to_0_fires_new_window_once() -> None:
    _, fired, _ = ticks([W + 299_800, W2 + 100, W2 + 350, W2 + 600])
    assert fired == [(W2, 0)]


def test_exact_instant_fires_and_never_twice() -> None:
    _, fired, _ = ticks([W + 119_999, W + 120_000, W + 120_000, W + 120_001])
    assert fired == [(W, 120)]


def test_late_crossing_is_skipped_not_announced() -> None:
    """The Mac slept from 205 s to 215 s: "Thirty seconds" would be 5 s late, so skipped."""
    _, fired, skipped = ticks([W + 205_000, W + 215_000, W + 216_000])
    assert fired == [] and skipped == [(W, 210)]


def test_crossing_within_max_late_fires() -> None:
    _, fired, _ = ticks([W + 209_000, W + 212_500])
    assert fired == [(W, 210)]


def test_clock_jumping_back_does_not_double_fire() -> None:
    state, fired, _ = ticks([W + 119_000, W + 120_500])
    assert fired == [(W, 120)]
    _, fired, _ = ticks([W + 115_000, W + 119_500, W + 120_200], state=state)   # NTP stepped the clock back
    assert fired == []


def test_long_gap_rebaselines_silently() -> None:
    state, _, _ = ticks([W + 1_000])
    _, fired, skipped = ticks([W + 1_000 + MAX_TICK_GAP_MS + 1, W + 1_000 + MAX_TICK_GAP_MS + 500], state=state)
    assert fired == [] and skipped == []


def test_fired_set_stays_small() -> None:
    state, _, _ = ticks(every(W, W + 3_000_000, 1_000))      # 10 windows
    assert len(state.fired) <= 2 * len(CLOCK)


def test_no_clock_alerts_configured() -> None:
    state = ClockState()
    for t in every(W, W2, 1_000):
        state, f, s = update_clock(state, t, (), max_late_s=3)
        assert f == [] and s == []


# ----------------------------------------------------------------- purity


def test_alerts_module_is_pure() -> None:
    """No I/O, no clock reads, no randomness: only these imports are allowed."""
    src = (Path(__file__).resolve().parents[1] / "view" / "alerts.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | \
              {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert modules <= {"__future__", "collections.abc", "dataclasses", "decimal", "view.config"}
    # Checked on the syntax tree, not the text, so words in docstrings don't count.
    called = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert not called & {"open", "print", "input", "eval", "exec", "__import__"}


# ------------------------------------------------------------ spoken phrase

from view.alerts import clock_key, phrase_key, spoken_phrase  # noqa: E402

PRONOUNCE = {"BTC": "B T C", "ETH": "eth", "SOL": "sol", "XRP": "X R P"}


@pytest.mark.parametrize(("coin", "side", "level", "said", "key"), [
    ("SOL", UP, "0.88", "sol up 88", "sol_up_88"),
    ("BTC", DOWN, "0.91", "B T C down 91", "btc_down_91"),
    ("ETH", UP, "0.96", "eth up 96", "eth_up_96"),
    ("XRP", DOWN, "0.885", "X R P down 88.5", "xrp_down_88_5"),
])
def test_spoken_phrase_starts_with_the_coin_as_configured(coin, side, level, said, key) -> None:
    assert spoken_phrase(coin, side, Decimal(level), PRONOUNCE) == said
    assert phrase_key(coin, side, Decimal(level)) == key


def test_every_coin_side_level_has_a_distinct_safe_key() -> None:
    keys = {phrase_key(c, s, lv.price) for c in PRONOUNCE for s in (UP, DOWN) for lv in LEVELS}
    assert len(keys) == 4 * 2 * 3
    assert all(k.replace("_", "").isalnum() and k.islower() for k in keys)
    assert clock_key(210) == "clock_210"



def test_clock_schedule_matches_config(cfg) -> None:
    """These tests use the same schedule as config.yaml (Risk 120, Safe 160)."""
    assert tuple(cfg.alerts.clock) == CLOCK


def test_risk_and_safe_fire_once_each_even_when_ticks_straddle_both() -> None:
    _, fired, _ = ticks([W + 119_000, W + 121_000, W + 159_500, W + 160_500, W + 161_000])
    assert fired == [(W, 120), (W, 160)]
    _, fired, _ = ticks([W + 118_000, W + 120_900, W + 159_000, W + 162_000])      # 2.9 s and 2 s late: still fire
    assert fired == [(W, 120), (W, 160)]
