# Adapted from Polymarket-5min-Crypto-Bot tests/test_markets.py (copied 2026-12-02)
"""view/markets.py: window mapping, anomalies, discovery, clock offset."""

from __future__ import annotations

from dataclasses import replace

import pytest

from view.exchange import Candle, ExchangeError, ListRepeatRefused, PolymarketReader, parse_market
from view.markets import (
    CLOCK_CHECK_LOOKBACK_S,
    EXPIRY_OFFSET_MS,
    clock_offset_ms,
    discover,
    expiry_range,
    measure_clock_offset,
    refresh,
    window_from_market,
)
from view.timeutil import iso_to_ms
from tests.conftest import FakeClient, load_fixture

RESOLVED = parse_market(load_fixture("market_resolved_btc_5m.json")["market"])
assert RESOLVED is not None


def test_resolved_fixture_maps_to_window(cfg) -> None:
    w, anomalies = window_from_market(RESOLVED, cfg)
    assert anomalies == []
    assert w is not None
    assert w.asset == "BTC"
    assert (w.open_ms, w.close_ms) == (iso_to_ms("2026-11-20T21:20:00Z"), iso_to_ms("2026-11-20T21:25:00Z"))
    assert w.price_to_beat == "58211.20" and w.settlement_price == "58557.28"
    assert str(w.ptb) == "58211.20"
    assert w.fee_coefficient == "0.095"


def test_current_list_fixture_has_all_four_coins(cfg) -> None:
    infos = [parse_market(m) for m in load_fixture("markets_list_current_5m.json")["markets"]]
    windows = [w for i in infos if i for w, _ in [window_from_market(i, cfg)] if w]
    assert sorted(w.asset for w in windows) == ["BTC", "ETH", "SOL", "XRP"]
    assert len({w.open_ms for w in windows}) == 1
    assert {w.asset: w.price_decimals for w in windows} == {"BTC": 2, "ETH": 2, "SOL": 4, "XRP": 5}


@pytest.mark.parametrize("change", [{"horizon": "15m"}, {"asset_symbol": "doge"}])
def test_other_horizons_and_coins_are_ignored_silently(cfg, change: dict) -> None:
    assert window_from_market(replace(RESOLVED, **change), cfg) == (None, [])


def test_wrong_length_is_rejected(cfg) -> None:
    w, anomalies = window_from_market(replace(RESOLVED, window_end_ms=RESOLVED.window_end_ms + 1000), cfg)
    assert w is None and [a.kind for a in anomalies] == ["bad_window_length"]


def test_off_grid_is_rejected(cfg) -> None:
    info = replace(RESOLVED, window_start_ms=RESOLVED.window_start_ms + 1000, window_end_ms=RESOLVED.window_end_ms + 1000)
    w, anomalies = window_from_market(info, cfg)
    assert w is None and [a.kind for a in anomalies] == ["off_grid"]


def test_decimals_mismatch_flagged_but_market_value_used(cfg) -> None:
    w, anomalies = window_from_market(replace(RESOLVED, price_decimals=3, price_to_beat="58211.2"), cfg)
    assert [a.kind for a in anomalies] == ["decimals_mismatch"]
    assert w is not None and w.price_decimals == 3 and w.price_to_beat == "58211.200"


def test_index_mismatch_flagged(cfg) -> None:
    w, anomalies = window_from_market(replace(RESOLVED, index_symbol="BRR"), cfg)
    assert w is not None and [a.kind for a in anomalies] == ["index_mismatch"]


def test_price_with_too_many_places_is_dropped_and_flagged(cfg) -> None:
    w, anomalies = window_from_market(replace(RESOLVED, price_to_beat="58211.205"), cfg)
    assert w is not None and w.price_to_beat is None
    assert [a.kind for a in anomalies] == ["bad_price"]


def test_expiry_range_is_close_plus_30_minutes() -> None:
    close = iso_to_ms("2026-11-20T21:25:00Z")
    assert EXPIRY_OFFSET_MS == 30 * 60 * 1000
    assert expiry_range(close, close) == (iso_to_ms("2026-11-20T21:55:00Z"),) * 2
    with pytest.raises(ValueError):
        expiry_range(close, close - 1)


async def test_discover_uses_expiry_range_and_sorts(cfg) -> None:
    listing = load_fixture("markets_list_current_5m.json")
    fake = FakeClient({"/v1/markets": listing})
    reader = PolymarketReader(0.001, timeout_s=5, client=fake)
    first = parse_market(listing["markets"][0])
    windows, anomalies = await discover(reader, cfg, first.window_end_ms, first.window_end_ms)
    assert anomalies == []
    assert [w.asset for w in windows] == ["BTC", "ETH", "SOL", "XRP"]
    q = fake.calls[0][1]
    assert iso_to_ms(q["endDateMin"]) == first.window_end_ms + EXPIRY_OFFSET_MS


async def test_discover_drops_windows_outside_requested_closes(cfg) -> None:
    listing = load_fixture("markets_list_current_5m.json")
    reader = PolymarketReader(0.001, timeout_s=5, client=FakeClient({"/v1/markets": listing}))
    first = parse_market(listing["markets"][0])
    windows, _ = await discover(reader, cfg, first.window_end_ms + 1, first.window_end_ms + 299_999)
    assert windows == []


async def test_refresh_by_slug(cfg) -> None:
    raw = load_fixture("market_resolved_btc_5m.json")
    reader = PolymarketReader(0.001, timeout_s=5, client=FakeClient({f"/v1/market/slug/{RESOLVED.slug}": raw}))
    w, anomalies = await refresh(reader, cfg, RESOLVED.slug)
    assert w is not None and w.settlement_price == "58557.28" and anomalies == []


async def test_discover_same_range_twice_within_60s_is_refused_without_a_request(cfg) -> None:
    listing = load_fixture("markets_list_current_5m.json")
    fake = FakeClient({"/v1/markets": listing})
    reader = PolymarketReader(0.001, timeout_s=5, client=fake)
    first = parse_market(listing["markets"][0])
    await discover(reader, cfg, first.window_end_ms, first.window_end_ms)
    with pytest.raises(ListRepeatRefused):
        await discover(reader, cfg, first.window_end_ms, first.window_end_ms)
    assert len(fake.calls) == 1


# ------------------------------------------------------------------ clock check


def _candle(ts_ms: int) -> Candle:
    return Candle("crypto:btc", ts_ms, "1.00", 60)


def test_clock_offset_uses_end_of_newest_candle() -> None:
    candles = [_candle(1_000_000), _candle(1_003_000), _candle(1_001_000)]
    assert clock_offset_ms(candles, received_ms=1_006_500) == 1_006_500 - 1_004_000   # +2.5 s
    assert clock_offset_ms(candles, received_ms=1_000_000) == -4_000                  # local behind
    assert clock_offset_ms([], received_ms=1) is None


async def test_measure_clock_offset_asks_the_last_two_minutes() -> None:
    fixture = load_fixture("asset_prices_1s.json")
    fake = FakeClient({"/v1/asset-prices/history": fixture})
    reader = PolymarketReader(0.001, timeout_s=5, client=fake)
    newest = max(c["timestamp"] for s_ in fixture["series"] for c in s_["candles"])   # seconds
    now = (newest + 1) * 1000 + 1_500                     # 1.5 s after the newest candle ended
    offset = await measure_clock_offset(reader, ["crypto:btc", "crypto:eth"], lambda: now)
    assert offset == 1_500
    q = fake.calls[0][1]
    assert q["from"] == now // 1000 - CLOCK_CHECK_LOOKBACK_S and q["to"] == 0
    assert q["assets"] == ["crypto:btc", "crypto:eth"]


async def test_measure_clock_offset_no_candles_and_errors() -> None:
    empty = PolymarketReader(0.001, timeout_s=5, client=FakeClient({"/v1/asset-prices/history": {"series": []}}))
    assert await measure_clock_offset(empty, ["crypto:btc"], lambda: 10_000_000) is None
    failing = PolymarketReader(0.001, timeout_s=5, client=FakeClient(raises=TimeoutError()))
    with pytest.raises(ExchangeError):
        await measure_clock_offset(failing, ["crypto:btc"], lambda: 10_000_000)
