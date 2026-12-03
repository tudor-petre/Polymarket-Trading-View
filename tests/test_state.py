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
from view.strategy import GO, NO_DATA, UP, Assessment, slot_summary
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
    assert c["up"] == {"bid": "0.55", "ask": "0.57", "bid_c": "55", "ask_c": "57"}
    assert c["down"] == {"bid": "0.43", "ask": "0.45", "bid_c": "43", "ask_c": "45"}            # 1 - 0.57, 1 - 0.55, exactly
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
        assert view["up"] == {"bid": None, "ask": None, "bid_c": None, "ask_c": None} and view["leader"] is None   # never an old price


def test_no_window_shows_no_prices(cfg) -> None:
    c = snap(cfg, [coin(None)])["coins"][0]                       # note: coin() includes a book
    assert (c["slug"], c["price_to_beat"], c["spot"], c["lead"], c["ptb_state"]) == (None, None, None, None, "none")
    assert c["up"] == {"bid": None, "ask": None, "bid_c": None, "ask_c": None} and c["down"] == {"bid": None, "ask": None, "bid_c": None, "ask_c": None}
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
    assert s["phases"] == {"risk_s": 120, "safe_s": 160, "last_call_s": 210, "averaging_s": 240, "window_s": 300}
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


# ------------------------------------------------------- UI redesign fields (Step 2)

from decimal import Decimal  # noqa: E402

from view.state import alert_view, cents, latest_price_view, lead_side  # noqa: E402

LEVELS = [Decimal("0.88"), Decimal("0.91"), Decimal("0.96")]


def price_line(level="0.91", ask="0.92", window=W, coin="SOL", side="Up", t=NOW) -> AlertLine:
    return AlertLine(t, "price", f"{coin} {side} {level[2:]} (ask {ask})", window, coin=coin, side=side,
                     level=Decimal(level), ask=Decimal(ask))


@pytest.mark.parametrize(("value", "expected"), [("0.52", "52"), ("0.525", "52.5"), ("0.5", "50"),
                                                 ("1", "100"), ("0.07", "7"), ("0.10", "10"), (None, None)])
def test_cents_are_exact(value, expected) -> None:
    assert cents(value) == expected


@pytest.mark.parametrize(("spot", "side", "shown"), [
    ("58211.20", "Up", "0.00"),            # exact tie: settles Up
    ("58211.204", "Up", "0.00"),
    ("58211.196", "Down", "0.00"),         # rounds to 0.00 on screen, but it IS below: Down
    ("58211.195", "Down", "-0.01"),
    ("58300", "Up", "88.80"),
])
def test_lead_side_uses_exact_values_and_ties_go_up(cfg, window, spot, side, shown) -> None:
    c = snap(cfg, [coin(window, spot=spot)])["coins"][0]
    assert (c["lead_side"], c["lead"]) == (side, shown)
    assert lead_side(None, "1") is None and lead_side("1", None) is None


def test_sides_carry_cents(cfg, window) -> None:
    c = snap(cfg, [coin(window, book=book(bid="0.525", ask="0.53"))])["coins"][0]
    assert (c["up"]["bid_c"], c["up"]["ask_c"]) == ("52.5", "53")
    assert (c["down"]["bid_c"], c["down"]["ask_c"]) == ("47", "47.5")     # 1 - 0.53, 1 - 0.525


def test_alert_entries_are_structured(cfg, window) -> None:
    clock_line = AlertLine(NOW - 1000, "clock", "Risk window", W, at_s=120)
    s = snap(cfg, [coin(window)], alerts=[clock_line, price_line()])
    assert s["alerts"] == [
        {"t_ms": NOW, "kind": "price", "text": "SOL Up 91 (ask 0.92)", "window_open_ms": W, "z": None,
         "coin": "SOL", "side": "Up", "level": "0.91", "label": "91", "ask": "0.92", "ask_c": "92"},
        {"t_ms": NOW - 1000, "kind": "clock", "text": "Risk window", "window_open_ms": W, "z": None, "at_s": 120},
    ]


@pytest.mark.parametrize(("level", "next_label"), [("0.88", "91"), ("0.91", "96"), ("0.96", None)])
def test_latest_price_alert_names_the_next_level(level, next_label) -> None:
    v = latest_price_view(price_line(level=level), LEVELS, W)
    assert v["next_label"] == next_label
    assert v["next_level"] == (None if next_label is None else f"0.{next_label}")


def test_latest_price_alert_keeps_its_window(cfg, window) -> None:
    now_v = latest_price_view(price_line(window=W), LEVELS, W)
    assert now_v["window_open_ms"] == W and now_v["in_current_window"] is True
    later = latest_price_view(price_line(window=W), LEVELS, W + 300_000)    # that window has closed
    assert later["window_open_ms"] == W and later["in_current_window"] is False
    assert latest_price_view(None, LEVELS, W) is None
    assert snap(cfg, [coin(window)])["latest_price_alert"] is None


def test_levels_and_levels_hit_shape(cfg, window) -> None:
    s = build_snapshot(cfg, now_ms=NOW, coins=[coin(window)], book_state=BOOK_CONNECTED, spot_connected={},
                       clock=ClockInfo(None, None), alerts=[],
                       levels_hit={"SOL": {"Up": frozenset({Decimal("0.91"), Decimal("0.88")})}})
    assert s["levels"] == [{"price": "0.88", "label": "88"}, {"price": "0.91", "label": "91"},
                           {"price": "0.96", "label": "96"}]
    assert set(s["levels_hit"]) == {"BTC", "ETH", "SOL", "XRP"}
    assert s["levels_hit"]["SOL"] == {"Up": ["0.88", "0.91"], "Down": []}
    assert s["levels_hit"]["BTC"] == {"Up": [], "Down": []}


def test_new_fields_are_plain_json_without_floats(cfg, window) -> None:
    s = build_snapshot(cfg, now_ms=NOW, coins=[coin(window)], book_state=BOOK_CONNECTED, spot_connected={},
                       clock=ClockInfo(None, None), alerts=[price_line()], latest_price=price_line(),
                       levels_hit={"SOL": {"Up": frozenset({Decimal("0.88")})}}, voice_on=True)
    assert floats_in(s) == [] and json.loads(json.dumps(s)) == s
    assert s["voice_on"] is True


def test_alert_view_for_unknown_kind_is_a_clock_shape() -> None:
    assert alert_view(AlertLine(1, "clock", "x"))["at_s"] is None


# ------------------------------------------------------------------ strategy indicator


def go_assessment(z="2.79") -> Assessment:
    D = Decimal
    return Assessment(GO, "ask 91¢", side=UP, z=D(z), lead_bps=D("6.687"), sigma_bps=D("0.8123"),
                      sd=D("2.4"), tau_s=D("150"), ask=D("0.91"), trend="up", dont_add=True, history_s=299)


def test_strategy_block_is_plain_text(cfg, window) -> None:
    s = snap(cfg, [coin(window, strategy=go_assessment())])
    assert s["coins"][0]["strategy"] == {
        "state": "GO", "side": "Up", "z": "2.7", "trend": "up", "reason": "ask 91¢", "dont_add": True,
        "ask_c": "91", "lead_bps": "6.69", "sigma_bps": "0.81", "history_s": 299}
    assert floats_in(s) == [] and json.loads(json.dumps(s)) == s


def test_strategy_block_with_no_data_or_no_window(cfg, window) -> None:
    s = snap(cfg, [coin(window, strategy=Assessment(NO_DATA, "spot stale"))])
    b = s["coins"][0]["strategy"]
    assert (b["state"], b["z"], b["ask_c"], b["lead_bps"], b["dont_add"]) == ("NO DATA", None, None, None, False)
    assert snap(cfg, [coin(window)])["coins"][0]["strategy"] is None
    assert snap(cfg, [coin(None, strategy=go_assessment())])["coins"][0]["strategy"] is None


def test_slot_and_strategy_cfg_blocks(cfg, window) -> None:
    slot = slot_summary([("BTC", go_assessment("2.71")), ("ETH", go_assessment("2.79"))])
    s = build_snapshot(cfg, now_ms=NOW, coins=[coin(window)], book_state=BOOK_CONNECTED, spot_connected={},
                       clock=ClockInfo(None, None), alerts=(), slot=slot)
    assert s["slot"] == {"go": [{"coin": "ETH", "side": "Up", "z": "2.7"}, {"coin": "BTC", "side": "Up", "z": "2.7"}],
                         "same_direction": [{"side": "Up", "count": 2, "best_coin": "ETH", "best_z": "2.7"}]}
    assert s["strategy_cfg"] == {"z_go": "2.5", "z_hold": "2.3", "z_watch": "2.0", "ask_min_c": "85",
                                 "ask_max_c": "98", "stake_usd": "5"}
    assert floats_in(s) == [] and json.loads(json.dumps(s)) == s
    assert snap(cfg, [coin(window)])["slot"] == {"go": [], "same_direction": []}


# ------------------------------------------------------------------ GO alert lines


def go_line(kind="go", side="Up", z="3.14", ask="0.91", window=W) -> AlertLine:
    D = Decimal
    return AlertLine(NOW, kind, f"BTC {side} {'GO' if kind == 'go' else 'fading'}", window, coin="BTC", side=side,
                     ask=None if ask is None else D(ask), z=D(z))


def test_go_and_fading_alert_views(cfg, window) -> None:
    s = snap(cfg, [coin(window)], alerts=[go_line("fading", z="2.12", ask=None), go_line()])
    assert s["alerts"][0] == {"t_ms": NOW, "kind": "go", "text": "BTC Up GO", "window_open_ms": W, "z": "3.1",
                              "coin": "BTC", "side": "Up", "level": None, "label": None, "ask": "0.91", "ask_c": "91"}
    assert s["alerts"][1]["kind"] == "fading" and s["alerts"][1]["z"] == "2.1" and s["alerts"][1]["ask"] is None
    assert floats_in(s) == [] and json.loads(json.dumps(s)) == s


def test_latest_alert_can_be_a_go_with_no_next_level(cfg, window) -> None:
    s = build_snapshot(cfg, now_ms=NOW, coins=[coin(window)], book_state=BOOK_CONNECTED, spot_connected={},
                       clock=ClockInfo(None, None), alerts=[], latest_price=go_line(side="Down", window=NOW - NOW % 300_000))
    la = s["latest_price_alert"]
    assert (la["kind"], la["side"], la["z"], la["ask_c"], la["next_level"], la["in_current_window"]) == \
        ("go", "Down", "3.1", "91", None, True)
