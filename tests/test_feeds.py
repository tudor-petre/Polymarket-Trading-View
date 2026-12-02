# Adapted from Polymarket-5min-Crypto-Bot tests/test_feeds.py (copied 2026-12-02)
"""view/feeds.py: venue parsers (real messages), local book, staleness, composite, reconnects."""

from __future__ import annotations

import asyncio
import json
import random
from decimal import Decimal

import pytest
import websockets

from view.feeds import (
    BitstampVenue,
    CoinbaseBook,
    CoinbaseVenue,
    FeedProtocolError,
    KrakenVenue,
    Quote,
    SpotFeeds,
    backoff_delay,
    build_venues,
    composite,
)
from tests.conftest import FIXTURES

SYMS = {
    "coinbase": {"BTC": "BTC-USD", "XRP": "XRP-USD"},
    "kraken": {"BTC": "BTC/USD", "XRP": "XRP/USD"},
    "bitstamp": {"BTC": "btcusd", "XRP": "xrpusd"},
}


def ws_fixture(name: str) -> list:
    """Real messages saved 2026-11-20; numbers parsed as Decimal, as in production."""
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"), parse_float=Decimal)


def feed_all(venue, msgs, recv_ms=1_000):
    venue.reset()
    quotes, notices = [], []
    for m in msgs:
        r = venue.handle(m, recv_ms)
        quotes += r.quotes
        notices += r.notices
    return quotes, notices


# ------------------------------------------------------------------ venue parsers


def test_build_venues_from_config(cfg) -> None:
    venues = build_venues(cfg)
    assert [v.name for v in venues] == ["coinbase", "kraken", "bitstamp"]
    assert venues[1].symbols["BTC"] == "BTC/USD"          # v2 rejects XBT/USD (checked live)
    assert set(venues[0].symbols) == {"BTC", "ETH", "SOL", "XRP"}


def test_coinbase_subscribe_uses_level2_batch_and_heartbeat() -> None:
    (msg,) = CoinbaseVenue(SYMS["coinbase"]).subscribe_messages()
    assert msg["channels"] == ["level2_batch", "heartbeat"]
    assert msg["product_ids"] == ["BTC-USD", "XRP-USD"]


def test_coinbase_real_messages() -> None:
    quotes, notices = feed_all(CoinbaseVenue(SYMS["coinbase"]), ws_fixture("ws_coinbase.json"))
    assert notices == []
    assert {a for a, _ in quotes} == {"BTC", "XRP"}
    for _, q in quotes:
        assert isinstance(q.bid, Decimal) and q.bid < q.ask


def test_kraken_real_messages() -> None:
    quotes, notices = feed_all(KrakenVenue(SYMS["kraken"]), ws_fixture("ws_kraken.json"))
    assert notices == []
    assert {a for a, _ in quotes} == {"BTC", "XRP"}
    assert all(isinstance(q.bid, Decimal) and q.bid < q.ask and q.venue_ts_ms for _, q in quotes)


def test_kraken_rejected_symbol_becomes_notice_not_crash() -> None:
    msg = {"error": "Currency pair not supported XBT/USD", "method": "subscribe", "success": False, "symbol": "XBT/USD"}
    r = KrakenVenue({"BTC": "XBT/USD"}).handle(msg, 1)
    assert [(n.kind, n.asset) for n in r.notices] == [("subscribe_failed", "BTC")]


def test_kraken_float_prices_are_refused() -> None:
    msg = {"channel": "ticker", "type": "update", "data": [{"symbol": "BTC/USD", "bid": 1.5, "ask": 2.5}]}
    with pytest.raises(FeedProtocolError):
        KrakenVenue(SYMS["kraken"]).handle(msg, 1)


def test_bitstamp_real_messages() -> None:
    quotes, notices = feed_all(BitstampVenue(SYMS["bitstamp"]), ws_fixture("ws_bitstamp.json"))
    assert notices == []
    assert {a for a, _ in quotes} == {"BTC", "XRP"}
    assert all(q.bid < q.ask and q.venue_ts_ms for _, q in quotes)


def test_bitstamp_reconnect_request_raises() -> None:
    with pytest.raises(FeedProtocolError):
        BitstampVenue(SYMS["bitstamp"]).handle({"event": "bts:request_reconnect", "channel": "", "data": ""}, 1)


@pytest.mark.parametrize("venue_cls", [KrakenVenue, BitstampVenue])
def test_crossed_quote_is_skipped_with_notice(venue_cls) -> None:
    v = venue_cls(SYMS["kraken" if venue_cls is KrakenVenue else "bitstamp"])
    if venue_cls is KrakenVenue:
        msg = {"channel": "ticker", "type": "update", "data": [{"symbol": "BTC/USD", "bid": Decimal("10"), "ask": Decimal("9")}]}
    else:
        msg = {"event": "data", "channel": "order_book_btcusd", "data": {"bids": [["10", "1"]], "asks": [["9", "1"]]}}
    r = v.handle(msg, 1)
    assert r.quotes == [] and [n.kind for n in r.notices] == ["crossed_quote"]


# ---------------------------------------------------------------- Coinbase book


def test_coinbase_book_updates_and_removals() -> None:
    b = CoinbaseBook()
    b.snapshot([["100.00", "1"], ["99.50", "2"]], [["100.10", "1"], ["100.20", "3"]])
    assert b.top() == (Decimal("100.00"), Decimal("100.10"))
    b.apply([["buy", "100.05", "4"]])                    # better bid
    assert b.top()[0] == Decimal("100.05")
    b.apply([["buy", "100.05", "0"]])                    # best bid removed -> rescan
    assert b.top()[0] == Decimal("100.00")
    b.apply([["sell", "100.10", "0.00000000"]])          # best ask removed
    assert b.top()[1] == Decimal("100.20")
    b.apply([["buy", "100.0", "0"]])                     # same price, different text
    assert b.top()[0] == Decimal("99.50")


def test_coinbase_book_crossed_forces_reconnect() -> None:
    b = CoinbaseBook()
    b.snapshot([["100", "1"]], [["101", "1"]])
    b.apply([["buy", "102", "1"]])
    with pytest.raises(FeedProtocolError):
        b.top()


def test_coinbase_update_before_snapshot_is_an_error() -> None:
    with pytest.raises(FeedProtocolError):
        CoinbaseBook().apply([["buy", "1", "1"]])


def test_coinbase_book_empty_side_has_no_top() -> None:
    b = CoinbaseBook()
    b.snapshot([["100", "1"]], [])
    assert b.top() is None


# ----------------------------------------------------- staleness and sampling


class Clock:
    def __init__(self, t: int = 1_000_000) -> None:
        self.t = t

    def __call__(self) -> int:
        return self.t


def make_feeds(cfg, clock=None):
    events = []
    feeds = SpotFeeds(cfg, lambda *e: events.append(e), clock_ms=clock or Clock())
    return feeds, events


def put(feeds, venue, asset, bid, ask, recv, last_msg=None):
    feeds.connected[venue] = True
    feeds.quotes[venue][asset] = Quote(Decimal(bid), Decimal(ask), recv - 50, recv)
    feeds.last_msg_ms[venue] = recv if last_msg is None else last_msg


def test_fresh_quote_is_sampled_with_mid(cfg) -> None:
    feeds, _ = make_feeds(cfg)
    put(feeds, "kraken", "BTC", "100.0", "100.5", recv=1_000_000)
    row = next(s for s in feeds.sample(1_000_500) if (s.venue, s.asset) == ("kraken", "BTC"))
    assert (row.bid, row.ask, row.mid) == ("100.0", "100.5", "100.25")
    assert row.recv_ms == 1_000_000 and row.venue_ts_ms == 999_950


def test_silent_connection_gives_null_not_last_price(cfg) -> None:
    feeds, events = make_feeds(cfg)
    put(feeds, "kraken", "BTC", "100", "101", recv=1_000_000)
    assert feeds.is_fresh("kraken", "BTC", 1_003_000)          # exactly 3 s: still fresh
    row = next(s for s in feeds.sample(1_003_001) if (s.venue, s.asset) == ("kraken", "BTC"))
    assert row.mid is None and row.bid is None and row.recv_ms is None


def test_unchanged_price_on_live_connection_stays_fresh(cfg) -> None:
    """Push-on-change feeds: heartbeats keep an unchanged price fresh (up to spot_quiet)."""
    feeds, _ = make_feeds(cfg)
    put(feeds, "kraken", "BTC", "100", "101", recv=1_000_000, last_msg=1_020_000)  # heartbeat at +20 s
    assert feeds.is_fresh("kraken", "BTC", 1_020_500)
    assert not feeds.is_fresh("kraken", "BTC", 1_023_001)       # connection silent > 3 s
    feeds.last_msg_ms["kraken"] = 1_029_000                     # another heartbeat
    assert feeds.is_fresh("kraken", "BTC", 1_030_000)           # quote 30 s old, connection live
    feeds.last_msg_ms["kraken"] = 1_030_500
    assert not feeds.is_fresh("kraken", "BTC", 1_030_500 + 1)   # >30 s without any quote for the asset


def test_disconnected_venue_is_null(cfg) -> None:
    feeds, _ = make_feeds(cfg)
    put(feeds, "coinbase", "ETH", "10", "11", recv=1_000_000)
    feeds.connected["coinbase"] = False
    assert not feeds.is_fresh("coinbase", "ETH", 1_000_001)


def test_one_row_per_venue_and_asset_every_sample(cfg) -> None:
    feeds, _ = make_feeds(cfg)
    rows = feeds.sample(1_000_000)
    assert len(rows) == 3 * 4
    assert {(r.venue, r.asset) for r in rows} == {(v, a) for v in ("coinbase", "kraken", "bitstamp") for a in ("BTC", "ETH", "SOL", "XRP")}
    assert all(r.mid is None for r in rows)


def test_stale_fresh_transitions_logged_once(cfg) -> None:
    feeds, events = make_feeds(cfg)
    feeds.sample(1_000_000)
    initial = [e for e in events if e[0] == "spot_stale"]
    assert len(initial) == 12                      # everything starts stale, logged once each
    events.clear()
    feeds.sample(1_001_000)
    assert events == []                            # no repeat while still stale
    put(feeds, "bitstamp", "SOL", "50", "51", recv=1_001_500)
    feeds.sample(1_002_000)
    assert [(e[0], e[1], e[2]) for e in events] == [("spot_fresh", "bitstamp", "SOL")]
    events.clear()
    feeds.sample(1_002_000 + 5_000)
    assert [(e[0], e[1], e[2]) for e in events] == [("spot_stale", "bitstamp", "SOL")]


# --------------------------------------------------------------------- composite


@pytest.mark.parametrize(
    ("mids", "expected"),
    [
        (["100", "101", "105"], "101"),     # 3 venues: median ignores the outlier
        (["100", "101"], "100.5"),          # 2 venues: mean
        (["100"], "100"),
        ([], None),
    ],
)
def test_composite_median(mids, expected) -> None:
    result = composite(Decimal(m) for m in mids)
    assert (None if result is None else format(result, "f")) == expected


def test_composite_mid_uses_only_fresh_rows(cfg) -> None:
    feeds, _ = make_feeds(cfg)
    put(feeds, "coinbase", "BTC", "100", "102", recv=1_000_000)   # mid 101
    put(feeds, "kraken", "BTC", "103", "105", recv=1_000_000)     # mid 104
    feeds.connected["bitstamp"] = False
    rows = feeds.sample(1_000_100)
    assert SpotFeeds.composite_mid(rows, "BTC") == "102.5"
    assert SpotFeeds.composite_mid(rows, "XRP") is None


# -------------------------------------------------------------------- divergence


def put_btc(feeds, now, coinbase="100.01", kraken="100.01", bitstamp="100.41"):
    """Fresh BTC quotes on all venues at `now`; a venue passed as None gets no quote."""
    for venue, mid in (("coinbase", coinbase), ("kraken", kraken), ("bitstamp", bitstamp)):
        if mid is None:
            feeds.connected[venue] = False
            continue
        m = Decimal(mid)
        put(feeds, venue, "BTC", format(m - Decimal("0.01"), "f"), format(m + Decimal("0.01"), "f"), recv=now)


def divergence_events(events):
    return [(e[1], e[2]) for e in events if e[0] == "venue_divergence"]


def test_divergence_logged_and_reconnect_requested_after_hold_time(cfg) -> None:
    feeds, events = make_feeds(cfg)
    t0 = 1_000_000
    for dt in (0, 5_000, 9_999):                        # bitstamp ~40 bp off, but < 10 s so far
        put_btc(feeds, t0 + dt)
        feeds.sample(t0 + dt)
    assert divergence_events(events) == []
    assert feeds._pending_reconnect == {}
    put_btc(feeds, t0 + 10_000)
    feeds.sample(t0 + 10_000)                           # 10 s reached
    assert divergence_events(events) == [("bitstamp", "BTC")]
    assert feeds._pending_reconnect["bitstamp"][0] == "ws_reconnect"
    assert set(feeds._pending_reconnect) == {"bitstamp"}   # the agreeing venues are left alone
    put_btc(feeds, t0 + 11_000)
    feeds.sample(t0 + 11_000)
    assert len(divergence_events(events)) == 1          # not repeated every second


def test_divergence_timer_resets_when_venue_agrees_again(cfg) -> None:
    feeds, events = make_feeds(cfg)
    t0 = 1_000_000
    put_btc(feeds, t0); feeds.sample(t0)                                    # diverging from t0
    put_btc(feeds, t0 + 5_000, bitstamp="100.02"); feeds.sample(t0 + 5_000)  # agrees again: reset
    for dt in range(6_000, 16_000, 1_000):                                  # diverging from t0+6s
        put_btc(feeds, t0 + dt); feeds.sample(t0 + dt)
    assert divergence_events(events) == []              # only 9 s since the reset
    put_btc(feeds, t0 + 16_000); feeds.sample(t0 + 16_000)
    assert divergence_events(events) == [("bitstamp", "BTC")]


@pytest.mark.parametrize(
    "mids",
    [
        {"bitstamp": "100.20"},                     # ~19 bp: below the 25 bp limit
        {"bitstamp": "101.01", "kraken": None},     # 100 bp but only 2 fresh venues
        {"bitstamp": "100.41", "kraken": "100.21"}, # bitstamp is only ~20 bp from kraken
    ],
)
def test_no_divergence_cases(cfg, mids) -> None:
    feeds, events = make_feeds(cfg)
    t0 = 1_000_000
    for dt in range(0, 31_000, 1_000):
        put_btc(feeds, t0 + dt, **mids)
        feeds.sample(t0 + dt)
    assert divergence_events(events) == []
    assert feeds._pending_reconnect == {}


# ----------------------------------------------------------------------- backoff


def test_backoff_is_bounded_and_jittered() -> None:
    rng = random.Random(42)
    for attempt in range(40):
        cap = min(60.0, 1.0 * 2 ** attempt)
        delays = [backoff_delay(attempt, 1.0, 60.0, rng) for _ in range(200)]
        assert all(0.0 <= d <= cap for d in delays)
        assert len(set(delays)) > 1                # jittered, not fixed
    assert max(backoff_delay(1000, 1.0, 60.0, rng) for _ in range(200)) <= 60.0


# ---------------------------------------------------------- reconnect (local server)


class LocalKraken(KrakenVenue):
    """Kraken parser pointed at a local test server."""

    def __init__(self, url: str) -> None:
        super().__init__({"BTC": "BTC/USD"})
        self.url = url


def fast_cfg(cfg, watchdog_s=None, **ws_overrides):
    from dataclasses import replace

    ws = replace(cfg.ws, **{"backoff_base_s": 0.01, **ws_overrides})
    spot = cfg.spot if watchdog_s is None else replace(cfg.spot, watchdog_s=watchdog_s)
    return replace(cfg, ws=ws, spot=spot)


async def test_reconnects_after_server_drops_connection(cfg) -> None:
    cfg = fast_cfg(cfg)
    connections = []

    async def handler(ws):
        connections.append(json.loads(await ws.recv()))          # the subscribe message
        await ws.send(json.dumps({"channel": "ticker", "type": "snapshot",
                                  "data": [{"symbol": "BTC/USD", "bid": 100.5, "ask": 100.75,
                                            "timestamp": "2026-11-20T22:00:00.000000Z"}]}))
        await asyncio.sleep(0.05)
        # then drop the connection

    events = []
    async with websockets.serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        venue = LocalKraken(f"ws://127.0.0.1:{port}")
        feeds = SpotFeeds(cfg, lambda *e: events.append(e), venues=[venue], rng=random.Random(0))
        task = asyncio.create_task(feeds.run_venue(venue))
        try:
            for _ in range(200):
                if feeds.connects["kraken"] >= 2:
                    break
                await asyncio.sleep(0.02)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert feeds.connects["kraken"] >= 2
    assert connections[0]["params"]["event_trigger"] == "bbo"
    kinds = [e[0] for e in events]
    assert kinds[:2] == ["ws_connected", "ws_disconnected"] and "ws_connected" in kinds[2:]
    assert feeds.quotes["kraken"] == {} and feeds.connected["kraken"] is False   # cleared on cancel


class LocalCoinbase(CoinbaseVenue):
    def __init__(self, url: str) -> None:
        super().__init__({"BTC": "BTC-USD"})
        self.url = url


def streaming_handler(messages):
    """Test server: read the subscribe message, then stream `messages` in a loop."""

    async def handler(ws):
        await ws.recv()
        try:
            i = 0
            while True:
                await ws.send(json.dumps(messages[min(i, len(messages) - 1)]))
                i += 1
                await asyncio.sleep(0.005)
        except websockets.ConnectionClosed:
            pass

    return handler


async def wait_until(predicate, tries=400):
    for _ in range(tries):
        if predicate():
            return
        await asyncio.sleep(0.005)


async def stop(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_coinbase_scheduled_resync_with_fake_clock(cfg) -> None:
    clock = Clock(1_000_000)
    msgs = [
        {"type": "snapshot", "product_id": "BTC-USD", "bids": [["100.00", "1"]], "asks": [["100.10", "1"]]},
        {"type": "heartbeat", "product_id": "BTC-USD", "sequence": 1, "last_trade_id": 1,
         "time": "2026-11-20T22:00:00.000000Z"},
    ]
    events = []
    async with websockets.serve(streaming_handler(msgs), "127.0.0.1", 0) as server:
        venue = LocalCoinbase(f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        feeds = SpotFeeds(fast_cfg(cfg), lambda *e: events.append(e), venues=[venue], clock_ms=clock)
        assert feeds.resync_after_s(venue) == 1800
        task = asyncio.create_task(feeds.run_venue(venue))
        await wait_until(lambda: "BTC" in feeds.quotes["coinbase"])
        clock.t += 1_799_000                               # 29 min 59 s: no resync yet
        await asyncio.sleep(0.05)
        assert feeds.connects["coinbase"] == 1
        clock.t += 1_000                                   # 30 min: resync on the next message
        await wait_until(lambda: feeds.connects["coinbase"] >= 2)
        await stop(task)
    kinds = [e[0] for e in events]
    assert kinds.count("ws_resync") == 1
    assert "ws_disconnected" not in kinds                  # planned, not a failure
    detail = next(e[3] for e in events if e[0] == "ws_resync")
    assert "scheduled resync" in detail and "reconnecting now" in detail


def test_only_coinbase_has_scheduled_resync(cfg) -> None:
    feeds, _ = make_feeds(cfg)
    assert {v.name: feeds.resync_after_s(v) for v in feeds.venues} == {
        "coinbase": 1800, "kraken": None, "bitstamp": None}


async def test_requested_reconnect_is_planned_and_immediate(cfg) -> None:
    msg = {"channel": "ticker", "type": "update",
           "data": [{"symbol": "BTC/USD", "bid": 100.5, "ask": 100.75, "timestamp": "2026-11-20T22:00:00Z"}]}
    events = []
    # A huge backoff proves the planned reconnect does not wait for it.
    slow_backoff = fast_cfg(cfg, backoff_base_s=60, backoff_cap_s=60)
    async with websockets.serve(streaming_handler([msg]), "127.0.0.1", 0) as server:
        venue = LocalKraken(f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        feeds = SpotFeeds(slow_backoff, lambda *e: events.append(e), venues=[venue])
        task = asyncio.create_task(feeds.run_venue(venue))
        await wait_until(lambda: "BTC" in feeds.quotes["kraken"])
        feeds.request_reconnect("kraken", "ws_reconnect", "after venue_divergence on BTC")
        await wait_until(lambda: feeds.connects["kraken"] >= 2)
        assert feeds.connects["kraken"] == 2
        await stop(task)
    reconnects = [e for e in events if e[0] == "ws_reconnect"]
    assert len(reconnects) == 1 and "after venue_divergence on BTC" in reconnects[0][3]
    assert "ws_disconnected" not in [e[0] for e in events]


async def test_watchdog_reconnects_silent_server(cfg) -> None:
    fast = fast_cfg(cfg, watchdog_s=0.2)

    async def silent(ws):
        await ws.wait_closed()          # never sends; returns as soon as the client gives up

    events = []
    async with websockets.serve(silent, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        venue = LocalKraken(f"ws://127.0.0.1:{port}")
        feeds = SpotFeeds(fast, lambda *e: events.append(e), venues=[venue], rng=random.Random(0))
        task = asyncio.create_task(feeds.run_venue(venue))
        try:
            for _ in range(200):
                if any(e[0] == "ws_disconnected" for e in events):
                    break
                await asyncio.sleep(0.02)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    disc = [e for e in events if e[0] == "ws_disconnected"]
    assert disc and "watchdog" in disc[0][3]


# ------------------------------------------------- E: crossed quote drops the old one


def _kraken_msg(bid, ask):
    return json.dumps({"channel": "ticker", "type": "update",
                       "data": [{"symbol": "BTC/USD", "bid": bid, "ask": ask, "timestamp": "2026-11-21T01:00:00Z"}]})


def _bitstamp_msg(bid, ask):
    return json.dumps({"event": "data", "channel": "order_book_btcusd",
                       "data": {"bids": [[bid, "1"]], "asks": [[ask, "1"]], "microtimestamp": "1795209600000000"}})


@pytest.mark.parametrize(("venue_name", "make_msg"), [("kraken", _kraken_msg), ("bitstamp", _bitstamp_msg)])
def test_E_crossed_quote_makes_the_asset_null_until_a_valid_quote(cfg, venue_name, make_msg) -> None:
    clock = Clock(1_000_000)
    feeds, events = make_feeds(cfg, clock)
    venue = next(v for v in feeds.venues if v.name == venue_name)
    feeds.connected[venue_name] = True
    feeds._on_message(venue, make_msg("100.0", "100.5"))
    put(feeds, venue_name, "ETH", "10", "11", recv=clock())     # another asset on the same venue
    assert feeds.is_fresh(venue_name, "BTC", clock())
    clock.t += 500
    feeds._on_message(venue, make_msg("101.0", "100.9"))         # crossed: bid >= ask
    rows = {(r.venue, r.asset): r for r in feeds.sample(clock())}
    assert rows[(venue_name, "BTC")].mid is None                 # old 100.25 is NOT served as fresh
    assert rows[(venue_name, "ETH")].mid == "10.5"                # other assets unaffected
    assert any(e[0] == "crossed_quote" and e[1] == venue_name and e[2] == "BTC" for e in events)
    clock.t += 500
    feeds._on_message(venue, make_msg("100.6", "100.8"))         # valid again
    assert {(r.venue, r.asset): r for r in feeds.sample(clock())}[(venue_name, "BTC")].mid == "100.7"
