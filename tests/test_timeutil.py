# Adapted from Polymarket-5min-Crypto-Bot tests/test_timeutil.py (copied 2026-12-02)
"""Window and timestamp math (all UTC, epoch milliseconds)."""

from __future__ import annotations

import pytest

from view.timeutil import WINDOW_MS, floor_window, is_on_grid, iso_to_ms, ms_to_iso, window_bounds

T_2120 = 1_795_209_600_000  # 2026-11-20T21:20:00Z (a real window open, checked against the API)


def test_iso_to_ms_known_window_open() -> None:
    assert iso_to_ms("2026-11-20T21:20:00Z") == T_2120


def test_iso_nanoseconds_are_truncated_not_rounded() -> None:
    assert iso_to_ms("2026-11-20T21:20:00.843972729Z") == T_2120 + 843
    # .9999 must stay in the same second, never round up into the next one
    assert iso_to_ms("2026-11-20T21:20:00.9999Z") == T_2120 + 999
    assert iso_to_ms("2026-11-20T21:20:00.5Z") == T_2120 + 500


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-11-20T23:20:00+02:00", T_2120),
        ("2026-11-20T16:20:00-05:00", T_2120),
        ("2026-11-20T21:20:00+0000", T_2120),
        ("2026-11-20 21:20:00Z", T_2120),
    ],
)
def test_iso_offsets(text: str, expected: int) -> None:
    assert iso_to_ms(text) == expected


@pytest.mark.parametrize("bad", ["", "2026-11-20", "2026-11-20T21:20:00", "21:20:00Z", "yesterday", None, 123])
def test_iso_rejects_bad_input(bad) -> None:
    with pytest.raises(ValueError):
        iso_to_ms(bad)


def test_ms_to_iso_round_trip() -> None:
    assert ms_to_iso(T_2120) == "2026-11-20T21:20:00.000Z"
    assert ms_to_iso(T_2120 + 843) == "2026-11-20T21:20:00.843Z"
    for ms in (0, T_2120, T_2120 + 1, T_2120 + 299_999):
        assert iso_to_ms(ms_to_iso(ms)) == ms


@pytest.mark.parametrize(
    ("ts", "open_", "close"),
    [
        (T_2120, T_2120, T_2120 + WINDOW_MS),                      # exactly on the boundary
        (T_2120 + 1, T_2120, T_2120 + WINDOW_MS),                  # +1 ms
        (T_2120 - 1, T_2120 - WINDOW_MS, T_2120),                  # -1 ms belongs to the previous window
        (T_2120 + WINDOW_MS - 1, T_2120, T_2120 + WINDOW_MS),      # last ms of the window
    ],
)
def test_window_bounds_at_boundaries(ts: int, open_: int, close: int) -> None:
    assert window_bounds(ts) == (open_, close)
    assert floor_window(ts) == open_


def test_window_across_day_rollover() -> None:
    last_ms_of_day = iso_to_ms("2026-11-20T23:59:59.999Z")
    midnight = iso_to_ms("2026-11-21T00:00:00Z")
    assert window_bounds(last_ms_of_day) == (iso_to_ms("2026-11-20T23:55:00Z"), midnight)
    assert window_bounds(midnight) == (midnight, iso_to_ms("2026-11-21T00:05:00Z"))


def test_is_on_grid() -> None:
    assert is_on_grid(T_2120)
    assert not is_on_grid(T_2120 + 1000)
    assert WINDOW_MS == 300_000
