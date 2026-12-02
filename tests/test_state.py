"""view/state.py: the snapshot is JSON of exact strings, statuses are right, the clock
offset is shown only when it is measurable, and nothing secret can appear in it."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from view.exchange import BookTop, parse_market
from view.markets import window_from_market
from view.state import (
    BOOK_CLOCK_SKEW,
    BOOK_CLOCK_UNCHECKED,
    BOOK_CONNECTED,
    BOOK_DISCONNECTED,
    BOOK_KEY_REJECTED,
    AlertLine,
    ClockInfo,
    CoinInput,
    build_snapshot,
    leader,
)
from tests.conftest import load_fixture

W = 1_795_209_600_000
NOW = W + 100_000


@pytest.fixture
def window(cfg):
    info = parse_market(load_fixture("market_resolved_btc_5m.json")["market"])
    w, _ = window_from_market(info, cfg)
    return replace(w, open_ms=W, close_ms=W + 300_000, settlement_price=None)   # price_to_beat "58211.20"


def book(bid="0.55", ask="0.57", recv=NOW - 400) -> BookTop:
    return BookTop("s", "MARKET_STATE_OPEN", bid, "10", ask, "20", recv - 1000, recv)


def coin(window, **kw) -> CoinInput:
    base = dict(coin="BTC", window=window, book=book(), book_recv_ms=NOW - 400, spot="58250.123456",
                spot_venues=3, spot_recv_ms=NOW - 200)
    base.update(kw)
    return CoinInput(**base)


def snap(cfg, coins, *, book_state=BOOK_CONNECTED, clock=ClockInfo(1500, 120), alerts=()):
    return build_snapshot(cfg, now_ms=NOW, coins=coins, book_state=book_state,
                          spot_connected={"coinbase": True, "kraken": False}, clock=clock, alerts=alerts)


def floats_in(obj) -> list:
    if isinstance(obj, float):
        return [obj]
    if isinstance(obj, dict):
        return [f for v in obj.values() for f in floats_in(v)]
    if isinstance(obj, list):
        return [f for v in obj for f in floats_in(v)]
    return []


def test_prices_are_exact_strings_and_no_float_anywhere(cfg, window) -> None:
    s = snap(cfg, [coin(window)])
    c = s["coins"][0]
    assert c["up"] == {"bid": "0.55", "ask": "0.57"}
    assert c["down"] == {"bid": "0.43", "ask": "0.45"}            # 1 - 0.57, 1 - 0.55, exactly
    assert c["price_to_beat"] == "58211.20"
    assert c["spot"] == "58250.12"                                # shown at the market's 2 decimals
    assert c["lead"] == "38.92"                                   # 58250.123456 - 58211.20 -> 38.92
    assert floats_in(s) == []
    assert json.loads(json.dumps(s)) == s                         # plain JSON round trip


def test_lead_is_signed_and_exact(cfg, window) -> None:
    c = snap(cfg, [coin(window, spot="58200")])["coins"][0]
    assert c["lead"] == "-11.20"
    c = snap(cfg, [coin(window, spot="58211.20")])["coins"][0]
    assert c["lead"] == "0.00"                                    # a tie (would settle Up)
    c = snap(cfg, [coin(window, spot="58211.195")])["coins"][0]
    assert c["lead"] == "-0.01"                                   # Decimal HALF_UP rounds -0.005 away from zero


@pytest.mark.parametrize(("bid", "ask", "expected"), [("0.55", "0.57", "Up"), ("0.40", "0.44", "Down"),
                                                      ("0.49", "0.51", None), (None, "0.5", None)])
def test_leader(bid, ask, expected) -> None:
    assert leader(bid, ask) == expected


def test_ages_and_venues(cfg, window) -> None:
    c = snap(cfg, [coin(window)])["coins"][0]
    assert (c["book_age_ms"], c["spot_age_ms"], c["spot_venues"]) == (400, 200, 3)


@pytest.mark.parametrize(("book_state", "has_book", "has_window", "expected"), [
    (BOOK_CONNECTED, True, True, "ok"),
    (BOOK_CONNECTED, False, True, "stale"),
    (BOOK_DISCONNECTED, True, True, "disconnected"),
    (BOOK_KEY_REJECTED, False, True, "key_rejected"),
    (BOOK_CLOCK_SKEW, False, True, "clock_skew"),
    (BOOK_CLOCK_UNCHECKED, False, True, "clock_unchecked"),
    (BOOK_CONNECTED, False, False, "no_window"),
    (BOOK_KEY_REJECTED, False, False, "no_window"),
])
def test_coin_status(cfg, window, book_state, has_book, has_window, expected) -> None:
    c = coin(window if has_window else None, book=book() if has_book else None)
    view = snap(cfg, [c], book_state=book_state)["coins"][0]
    assert view["status"] == expected
    if not has_book:
        assert view["up"] == {"bid": None, "ask": None} and view["leader"] is None   # never an old price


def test_no_window_shows_no_prices(cfg) -> None:
    c = snap(cfg, [coin(None)])["coins"][0]                       # note: coin() includes a book
    assert (c["slug"], c["price_to_beat"], c["spot"], c["lead"], c["ptb_state"]) == (None, None, None, None, "none")
    assert c["up"] == {"bid": None, "ask": None} and c["down"] == {"bid": None, "ask": None}
    assert c["leader"] is None and c["status"] == "no_window"


def test_price_to_beat_states(cfg, window) -> None:
    waiting = replace(window, price_to_beat=None)
    assert snap(cfg, [coin(waiting)])["coins"][0]["ptb_state"] == "waiting"
    assert snap(cfg, [coin(waiting, ptb_given_up=True)])["coins"][0]["ptb_state"] == "given_up"
    assert snap(cfg, [coin(waiting)])["coins"][0]["lead"] is None
    assert snap(cfg, [coin(window)])["coins"][0]["ptb_state"] == "ok"


@pytest.mark.parametrize(("offset", "show", "skew"), [
    (None, False, False), (1_500, False, False), (-4_999, False, False),   # below what we can measure
    (5_000, True, False), (-7_000, True, False), (10_000, True, False),
    (10_001, True, True), (-30_000, True, True),
])
def test_clock_offset_shown_only_when_measurable(cfg, window, offset, show, skew) -> None:
    c = snap(cfg, [coin(window)], clock=ClockInfo(offset, 150))["clock"]
    assert (c["show"], c["skew"], c["offset_ms"], c["approx_ms"]) == (show, skew, offset, 2000)


def test_window_and_phases(cfg, window) -> None:
    s = snap(cfg, [coin(window)])
    assert s["window"] == {"open_ms": W, "close_ms": W + 300_000}
    assert s["phases"] == {"entry_s": 90, "last_call_s": 210, "averaging_s": 240, "window_s": 300}
    assert s["feeds"] == {"book": "connected", "spot": {"coinbase": True, "kraken": False}}


def test_last_ten_alerts_newest_first(cfg, window) -> None:
    alerts = [AlertLine(NOW - 1000 * i, "level", f"a{i}") for i in range(15, 0, -1)]
    s = snap(cfg, [coin(window)], alerts=alerts)
    assert [a["text"] for a in s["alerts"]] == [f"a{i}" for i in range(1, 11)]


def test_snapshot_never_contains_secrets(cfg, window) -> None:
    """The builder has no access to credentials at all; check its output anyway."""
    import inspect

    import view.state as state

    text = json.dumps(snap(cfg, [coin(window)]))
    for word in ("secret", "key_id", "X-PM", "signature", "credentials"):
        assert word.lower() not in text.lower()
    assert "credentials" not in inspect.getsource(state).split('"""', 2)[2]   # not imported or used
