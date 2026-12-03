"""view/app.py: discovery waits out the 60 s guard, price-to-beat polling, the clock check
fails closed, alerts reach the notifier, a rejected key keeps the app alive.

Fakes stand in for the book feed, spot feeds, notifier and SDK client; loops run on the
virtual-time event loop, so minutes pass instantly and timings are exact.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from decimal import Decimal

import pytest
from polymarket_us import RateLimitError

from view.app import ERROR_RETRY_S, App
from view.exchange import BookTop, PolymarketReader, PriorityLimiter, parse_market
from view.feeds import SpotFeeds, SpotSample
from view.markets import window_from_market
from view.state import BOOK_CLOCK_SKEW, BOOK_CLOCK_UNCHECKED, BOOK_CONNECTED, BOOK_KEY_REJECTED
from view.timeutil import iso_to_ms, ms_to_iso
from tests.conftest import FakeClient, VirtualTimeLoop, load_fixture
from tests.test_exchange import _resp

W = iso_to_ms("2026-11-20T21:20:00Z")          # a window open
BASE = load_fixture("market_resolved_btc_5m.json")["market"]


def market(asset: str, open_ms: int, ptb: str | None) -> dict:
    """A listed 5m Up/Down market for `asset` opening at `open_ms` (built from a real one)."""
    m = copy.deepcopy(BASE)
    t = m["assetPriceTerms"]
    t["asset"]["symbol"] = asset.lower()
    t["indexSymbol"] = {"BTC": "BRTI", "ETH": "ETHUSD_RTI"}[asset]
    t["windowStart"] = ms_to_iso(open_ms)
    t["windowEnd"] = ms_to_iso(open_ms + 300_000)
    t["priceToBeat"] = None if ptb is None else {"value": ptb, "currency": "USD"}
    t["settlementPrice"] = None
    m["slug"] = f"{asset.lower()}-{open_ms}"
    m["status"] = "MARKET_STATUS_OPEN"
    return m


# -------------------------------------------------------------------- fakes


class FakeBooks:
    def __init__(self) -> None:
        self.desired: set[str] = set()
        self.books: dict = {}
        self.fresh: dict = {}
        self.connected = False
        self.connects = 0
        self.key_rejected = False
        self.runs = 0
        self.reject_key = False

    def set_markets(self, slugs) -> None:
        self.desired = set(slugs)

    def sample(self, slugs, now=None) -> dict:
        return {s: self.fresh.get(s) for s in slugs}

    async def run(self) -> None:
        self.runs += 1
        if self.reject_key:
            self.key_rejected = True
            return
        self.connected, self.connects = True, self.connects + 1
        await asyncio.Event().wait()


class FakeSpots:
    composite_mid = staticmethod(SpotFeeds.composite_mid)

    def __init__(self) -> None:
        self.rows: list[SpotSample] = []
        self.connected = {"coinbase": True}

    def sample(self, now=None) -> list[SpotSample]:
        return self.rows

    async def run(self) -> None:
        await asyncio.Event().wait()


class FakeNotifier:
    def __init__(self) -> None:
        self.levels: list = []
        self.clocks: list = []
        self.gos: list = []
        self.fadings: list = []

    def level_alert(self, ev) -> None:
        self.levels.append(ev.message)

    def clock_alert(self, ev) -> None:
        self.clocks.append(ev.say)

    def go_alert(self, ev) -> None:
        self.gos.append(ev.message)

    def fading_alert(self, ev) -> None:
        self.fadings.append(ev.message)


def make_app(cfg, client, *, now_ms=None, loop_time=None):
    """App wired to fakes. With `loop_time` (virtual loop), every clock shares it."""
    if loop_time is not None:
        start = now_ms
        clock = lambda: int(start + loop_time() * 1000)                       # noqa: E731
        reader = PolymarketReader(3, timeout_s=5, client=client, clock=loop_time, rate_limit_pause_s=15,
                                  limiter=PriorityLimiter(3, clock=loop_time, normal_max_wait_s=15))
        app = App(cfg, reader=reader, notifier=FakeNotifier(), books=FakeBooks(), spots=FakeSpots(),
                  clock_ms=clock, mono=loop_time)
    else:
        t = {"now": now_ms}
        reader = PolymarketReader(0.001, timeout_s=5, client=client)
        app = App(cfg, reader=reader, notifier=FakeNotifier(), books=FakeBooks(), spots=FakeSpots(),
                  clock_ms=lambda: t["now"])
        app.t = t
    return app


def on_virtual_time(main):
    loop = VirtualTimeLoop()
    try:
        return loop.run_until_complete(main(loop))
    finally:
        loop.close()


# ----------------------------------------------------- discovery and the guard


def test_discovery_after_rate_limit_waits_for_the_guard_then_sends_once(cfg, caplog) -> None:
    """Revision 4. The first list request gets a 429. The retry 15 s later is the SAME URL,
    so the guard refuses it without sending; discovery logs ONE line, sleeps until the
    guard allows it, and sends it exactly once at >= 60 s. The loop never exits."""
    sends: list[float] = []

    async def main(loop):
        listing = {"markets": [market("BTC", W, "58211.20"), market("ETH", W, "3000.00")]}
        answers = iter([RateLimitError("slow down", response=_resp(429))] + [listing] * 10)

        class Client(FakeClient):
            async def get(self, path, *, query=None):
                self.calls.append((path, query))
                if path == "/v1/markets":
                    sends.append(loop.time())
                nxt = next(answers)
                if isinstance(nxt, BaseException):
                    raise nxt
                return nxt

        app = make_app(cfg, Client(), now_ms=W + 10_000, loop_time=loop.time)
        task = asyncio.create_task(app._forever("discovery", app.discovery_step, None))
        await asyncio.sleep(200)
        alive = not task.done()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return app, alive

    with caplog.at_level(logging.INFO, logger="view.app"):
        app, alive = on_virtual_time(main)
    assert alive
    assert len(sends) == 2                                     # the failed one, then exactly one retry
    assert sends[0] == pytest.approx(0, abs=0.01)
    assert sends[1] >= 60 - 1e-6 and sends[1] == pytest.approx(60, abs=0.1)
    refusals = [r for r in caplog.records if "identical query" in r.getMessage()]
    assert len(refusals) == 1                                  # one line per wait, not a flood
    failures = [r for r in caplog.records if "discovery failed" in r.getMessage()]
    assert len(failures) == 1 and f"retrying in {ERROR_RETRY_S:g}s" in failures[0].getMessage()
    assert set(app.current(W + 70_000)) == {"BTC", "ETH"}     # and the windows did arrive


def test_discovery_range_is_grid_anchored_and_changes_each_slot(cfg) -> None:
    app = make_app(cfg, FakeClient(), now_ms=W + 10_000)
    a = app.discovery_range(W + 10_000)
    assert a == app.discovery_range(W + 299_999)               # same slot: same URL
    assert a[0] == W + 300_000 and a[1] == W + 60 * 60_000
    assert app.discovery_range(W + 300_000)[0] == a[0] + 300_000


async def test_maintenance_gap_is_logged_not_fatal(cfg, caplog) -> None:
    app = make_app(cfg, FakeClient({"/v1/markets": {"markets": []}}), now_ms=W + 10_000)
    with caplog.at_level(logging.WARNING, logger="view.app"):
        delay = await app.discovery_step()
    assert delay > 0 and "maintenance" in caplog.text
    app.tick()
    assert [c["status"] for c in app.snapshot_data["coins"]] == ["no_window"] * 4


# ------------------------------------------------------------- price to beat


def test_price_to_beat_slot_list_then_by_slug_until_found(cfg) -> None:
    requests: list[tuple[float, str]] = []

    async def main(loop):
        polls = {"n": 0}

        class Client(FakeClient):
            async def get(self, path, *, query=None):
                requests.append((loop.time(), path))
                if path == "/v1/markets":
                    return {"markets": [market("BTC", W, None)]}
                polls["n"] += 1
                return {"market": market("BTC", W, "58211.20" if polls["n"] >= 3 else None)}

        app = make_app(cfg, Client(), now_ms=W, loop_time=loop.time)
        app.track([window_from_market(parse_market(market("BTC", W, None)), cfg)[0]])
        task = asyncio.create_task(app._forever("ptb", app.ptb_step, 1.0))
        await asyncio.sleep(90)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return app

    app = on_virtual_time(main)
    assert requests[0][1] == "/v1/markets" and requests[0][0] >= 2 - 1e-6        # not before open + 2 s
    by_slug = [t for t, p in requests if p.startswith("/v1/market/slug/")]
    assert len(by_slug) == 3                                   # stopped as soon as it arrived
    assert all(b - a >= 3 - 1e-6 for a, b in zip(by_slug, by_slug[1:]))         # >= poll_s apart
    assert app.current(W + 30_000)["BTC"].price_to_beat == "58211.20"


def test_price_to_beat_gives_up_after_60s(cfg) -> None:
    requests: list[float] = []

    async def main(loop):
        class Client(FakeClient):
            async def get(self, path, *, query=None):
                requests.append(loop.time())
                if path == "/v1/markets":
                    return {"markets": [market("BTC", W, None)]}
                return {"market": market("BTC", W, None)}

        app = make_app(cfg, Client(), now_ms=W, loop_time=loop.time)
        app.track([window_from_market(parse_market(market("BTC", W, None)), cfg)[0]])
        task = asyncio.create_task(app._forever("ptb", app.ptb_step, 1.0))
        await asyncio.sleep(200)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        app.tick(W + 61_000)
        return app

    app = on_virtual_time(main)
    assert requests and max(requests) <= 60 + 1e-6
    assert app.snapshot_data["coins"][0]["ptb_state"] == "given_up"


# --------------------------------------------------------------- clock check


@pytest.mark.parametrize(("series", "ok", "state"), [
    ({"series": []}, False, BOOK_CLOCK_UNCHECKED),             # no candles: fail closed
    ("skewed", False, BOOK_CLOCK_SKEW),                        # 20 s off: fail closed
    ("good", True, BOOK_CONNECTED),
])
async def test_clock_check_fails_closed(cfg, series, ok, state) -> None:
    now = W + 100_000
    candle_ts = None if isinstance(series, dict) else \
        {"skewed": (now - 20_000) // 1000 - 1, "good": now // 1000 - 2}[series]
    answer = series if isinstance(series, dict) else {"series": [{
        "asset": {"assetClass": "ASSET_CLASS_CRYPTO", "symbol": "btc"},
        "candles": [{"close": "1.00", "timestamp": candle_ts, "tickCount": 60}]}]}
    app = make_app(cfg, FakeClient({"/v1/asset-prices/history": answer}), now_ms=now)
    assert await app.clock_check() is ok
    app.clock_ok = ok
    if ok:
        app.start_books()
        await asyncio.sleep(0)
    assert app.books.runs == (1 if ok else 0)                  # keyed socket only after a passing check
    assert app.book_state() == state
    if app.books_task:
        app.books_task.cancel()
        await asyncio.gather(app.books_task, return_exceptions=True)


async def test_clock_check_error_fails_closed(cfg) -> None:
    app = make_app(cfg, FakeClient(raises=RateLimitError("x", response=_resp(429))), now_ms=W)
    assert await app.clock_check() is False and app.books.runs == 0


# ------------------------------------------------------------- tick and alerts


def _top(slug, bid, ask, recv):
    return BookTop(slug, "MARKET_STATE_OPEN", bid, "10", ask, "10", recv, recv)


def ready_app(cfg):
    app = make_app(cfg, FakeClient(), now_ms=W)
    app.track([window_from_market(parse_market(market("BTC", W, "58211.20")), cfg)[0],
               window_from_market(parse_market(market("BTC", W + 300_000, None)), cfg)[0]])
    app.books_task = object()                                  # pretend the feed was started
    app.clock_ok = True
    app.books.connected = True
    return app


def test_tick_fires_level_and_clock_alerts_and_logs_them(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    for t, ask in [(W + 110_000, "0.89"), (W + 115_000, "0.90"), (W + 121_000, "0.92")]:
        app.books.fresh[slug] = _top(slug, "0.88", ask, t)
        app.books.books[slug] = app.books.fresh[slug]
        app.tick(t)
    assert app.notifier.levels == ["BTC Up 91"]                # 0.89 was the silent baseline
    assert app.notifier.clocks == ["Risk window"]              # 120 s crossed between 115 s and 121 s
    assert [a["text"] for a in app.snapshot_data["alerts"]] == ["Risk window", "BTC Up 91 (ask 0.92)"]
    c = app.snapshot_data["coins"][0]
    assert c["status"] == "ok" and c["up"]["ask"] == "0.92" and c["down"]["ask"] == "0.12"


def test_reconnect_rebaselines_through_the_app(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    app.books.fresh[slug] = _top(slug, "0.80", "0.85", W + 10_000)
    app.tick(W + 10_000)
    app.books.connects += 1                                    # the markets WebSocket reconnected
    app.books.fresh[slug] = _top(slug, "0.90", "0.93", W + 12_000)
    app.tick(W + 12_000)
    app.books.fresh[slug] = _top(slug, "0.84", "0.85", W + 13_000)
    app.tick(W + 13_000)
    app.books.fresh[slug] = _top(slug, "0.90", "0.92", W + 14_000)
    app.tick(W + 14_000)
    assert app.notifier.levels == []


def test_stale_book_shows_stale_and_no_prices(cfg) -> None:
    app = ready_app(cfg)
    app.tick(W + 10_000)
    c = app.snapshot_data["coins"][0]
    assert c["status"] == "stale" and c["up"]["ask"] is None


def test_next_window_subscribed_only_within_the_lead(cfg) -> None:
    app = ready_app(cfg)
    lead = int(cfg.book_ws.subscribe_lead_s * 1000)
    app.tick(W + 300_000 - lead - 1)
    assert app.books.desired == {f"btc-{W}"}
    app.tick(W + 300_000 - lead)
    assert app.books.desired == {f"btc-{W}", f"btc-{W + 300_000}"}


async def test_rejected_key_keeps_the_app_running(cfg) -> None:
    app = ready_app(cfg)
    app.books_task = None
    app.books.reject_key = True
    app.start_books()
    await app.books_task                                       # returns cleanly (no exception)
    assert app.book_state() == BOOK_KEY_REJECTED
    app.tick(W + 20_000)                                       # the app still ticks and builds snapshots
    assert app.snapshot_data["feeds"]["book"] == BOOK_KEY_REJECTED
    assert app.snapshot_data["coins"][0]["status"] == "key_rejected"


def test_closed_windows_are_forgotten(cfg) -> None:
    app = ready_app(cfg)
    app.tick(W + 300_001)
    assert set(app.windows["BTC"]) == {W + 300_000}


def test_spot_proxy_and_lead_in_the_snapshot(cfg) -> None:
    app = ready_app(cfg)
    now = W + 30_000
    app.spots.rows = [SpotSample("coinbase", "BTC", "58250", "58251", "58250.5", now, now - 100),
                      SpotSample("kraken", "BTC", "58249", "58251", "58250", now, now - 50),
                      SpotSample("bitstamp", "BTC", None, None, None, None, None)]
    app.tick(now)
    c = app.snapshot_data["coins"][0]
    assert (c["spot"], c["lead"], c["spot_venues"], c["spot_age_ms"]) == ("58250.25", "39.05", 2, 50)


async def test_unexpected_loop_error_is_logged_and_the_loop_restarts(cfg, caplog) -> None:
    app = make_app(cfg, FakeClient(), now_ms=W)
    calls = {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("bug")
        return 0.0

    sleeps: list[float] = []

    async def fast_sleep(s):
        sleeps.append(s)
        await asyncio.sleep(0)

    app._sleep = fast_sleep
    with caplog.at_level(logging.ERROR, logger="view.app"):
        task = asyncio.create_task(app._forever("x", flaky, 1.0))
        for _ in range(20):
            await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert calls["n"] > 2 and "x loop failed" in caplog.text and sleeps[0] == 5


def test_snapshot_has_exact_decimal_strings_only(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    app.books.fresh[slug] = _top(slug, "0.1", "0.3", W + 1)
    app.tick(W + 1)
    c = app.snapshot_data["coins"][0]
    assert c["down"] == {"bid": "0.7", "ask": "0.9", "bid_c": "70", "ask_c": "90"}           # 1 - 0.3, 1 - 0.1 exactly
    assert Decimal(c["down"]["bid"]) + Decimal(c["up"]["ask"]) == 1


def test_clock_check_retries_transient_failures_then_starts_books_once(cfg) -> None:
    """429, timeout, empty candles and a skewed clock all fail CLOSED (no keyed socket),
    and the check is retried through the limiter every CLOCK_RECHECK_S; the books start
    exactly once, right after the first passing check."""
    from view.app import CLOCK_RECHECK_S

    attempts: list[float] = []
    runs_at_attempt: list[int] = []

    async def main(loop):
        start_ms = W + 100_000
        clock = lambda: int(start_ms + loop.time() * 1000)            # noqa: E731

        def candles(offset_s: float) -> dict:
            ts = (clock() - int(offset_s * 1000)) // 1000 - 2
            return {"series": [{"asset": {"assetClass": "ASSET_CLASS_CRYPTO", "symbol": "btc"},
                                "candles": [{"close": "1.00", "timestamp": ts, "tickCount": 60}]}]}

        script = [RateLimitError("slow down", response=_resp(429)),   # 429 / Cloudflare 1015
                  asyncio.TimeoutError(),                              # no answer
                  {"series": []},                                      # empty candles
                  "skewed",                                            # 20 s off
                  "good", "good"]

        class Client(FakeClient):
            async def get(self, path, *, query=None):
                attempts.append(loop.time())
                runs_at_attempt.append(app.books.runs)
                step = script[len(attempts) - 1]
                if isinstance(step, BaseException):
                    raise step
                return candles(20) if step == "skewed" else candles(0) if step == "good" else step

        app = make_app(cfg, Client(), now_ms=start_ms, loop_time=loop.time)
        task = asyncio.create_task(app.clock_loop())
        await asyncio.sleep(1000)
        done = task.done()
        if app.books_task:
            app.books_task.cancel()
            await asyncio.gather(app.books_task, return_exceptions=True)
        return app, done

    app, done = on_virtual_time(main)
    assert len(attempts) == 5                                  # 4 failures, 1 success, then it stops
    assert runs_at_attempt == [0, 0, 0, 0, 0]                  # books never ran while the check failed
    assert app.books.runs == 1 and app.clock_ok and done       # started exactly once, after success
    gaps = [b - a for a, b in zip(attempts, attempts[1:])]
    assert all(g >= CLOCK_RECHECK_S - 1e-6 for g in gaps)       # paced: no tight loop
    assert app.clock_info.offset_ms is not None and abs(app.clock_info.offset_ms) <= 10_000


# --------------------------------------------- level detection on every book update


def test_book_update_fires_without_waiting_for_a_tick(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    app.on_book(_top(slug, "0.80", "0.85", W + 10_000))          # silent baseline
    app.on_book(_top(slug, "0.80", "0.89", W + 10_250))          # crosses 0.88: fires NOW
    assert app.notifier.levels == ["BTC Up 88"]
    assert [a.text for a in app.alert_log] == ["BTC Up 88 (ask 0.89)"]
    assert app.alert_log[-1].t_ms == W + 10_250                  # stamped with the book's arrival


def test_tick_after_an_update_does_not_fire_again(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    app.on_book(_top(slug, "0.80", "0.85", W + 10_000))
    top = _top(slug, "0.80", "0.89", W + 10_250)
    app.on_book(top)
    app.books.fresh[slug] = app.books.books[slug] = top
    app.tick(W + 10_300)                                         # same book seen by the tick
    app.tick(W + 10_550)
    assert app.notifier.levels == ["BTC Up 88"]


def test_further_updates_above_the_level_do_not_fire_again_in_the_window(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    for i, ask in enumerate(["0.85", "0.89", "0.90", "0.87", "0.89", "0.895"]):
        app.on_book(_top(slug, "0.80", ask, W + 10_000 + i * 100))
    assert app.notifier.levels == ["BTC Up 88"]


def test_update_and_tick_interleaved_fire_each_level_once(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    app.on_book(_top(slug, "0.80", "0.85", W + 10_000))
    app.books.fresh[slug] = app.books.books[slug] = _top(slug, "0.80", "0.92", W + 10_100)
    app.tick(W + 10_100)                                         # the tick sees 0.92 first: 88 and 91
    app.on_book(_top(slug, "0.80", "0.92", W + 10_150))          # the same book via the update path
    app.on_book(_top(slug, "0.80", "0.97", W + 10_200))          # only 96 is new
    assert app.notifier.levels == ["BTC Up 88", "BTC Up 91", "BTC Up 96"]


def test_book_for_the_next_window_is_ignored_until_it_opens(cfg) -> None:
    app = ready_app(cfg)
    nxt = f"btc-{W + 300_000}"
    app.on_book(_top(nxt, "0.10", "0.50", W + 295_000))          # subscribed early, window not open yet
    app.on_book(_top(nxt, "0.10", "0.95", W + 296_000))
    assert app.notifier.levels == [] and all(s.window_open_ms == W for s in app.level_states.values())
    app.on_book(_top(nxt, "0.10", "0.50", W + 300_500))          # now it is the current window
    app.on_book(_top(nxt, "0.10", "0.90", W + 301_000))
    assert app.notifier.levels == ["BTC Up 88"]


def test_unknown_slug_is_ignored(cfg) -> None:
    app = ready_app(cfg)
    app.on_book(_top("someone-else", "0.1", "0.99", W + 10_000))
    assert app.level_states == {} and app.notifier.levels == []


def test_reconnect_is_still_a_silent_baseline_on_the_update_path(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    app.on_book(_top(slug, "0.80", "0.85", W + 10_000))
    app.books.connects += 1                                      # the markets WebSocket reconnected
    app.on_book(_top(slug, "0.80", "0.93", W + 12_000))          # first book after it: baseline
    app.on_book(_top(slug, "0.80", "0.85", W + 13_000))
    app.on_book(_top(slug, "0.80", "0.92", W + 14_000))
    assert app.notifier.levels == []


def test_real_book_feed_drives_detection_end_to_end(cfg) -> None:
    """A marketData message into the REAL BookFeed (wired by App) fires the alert at once."""
    from view.credentials import ApiCredentials, Secret
    from view.exchange import MarketDataConnector

    conn = MarketDataConnector(ApiCredentials(Secret("fake-key"), Secret("ZmFrZQ==")))
    app = App(cfg, reader=PolymarketReader(0.001, timeout_s=5, client=FakeClient()), notifier=FakeNotifier(),
              connector=conn, spots=FakeSpots(), clock_ms=lambda: W + 10_000)
    assert app.books.on_book == app.on_book
    app.track([window_from_market(parse_market(market("BTC", W, "58211.20")), cfg)[0]])
    slug = f"btc-{W}"
    app.books.subscribed[slug] = "md-1"

    def msg(ask: str) -> dict:
        return {"marketData": {"marketSlug": slug, "bids": [{"px": {"value": "0.80", "currency": "USD"}, "qty": "5"}],
                               "offers": [{"px": {"value": ask, "currency": "USD"}, "qty": "5"}],
                               "state": "MARKET_STATE_OPEN", "transactTime": "2026-11-20T21:20:10Z"}}

    app.books.on_message(msg("0.85"), W + 10_000)
    app.books.on_message(msg("0.89"), W + 10_100)
    assert app.notifier.levels == ["BTC Up 88"]                  # no tick ran at all


# ------------------------------------------------ latest alert and levels hit (UI Step 2)


def test_startup_baseline_counts_in_levels_hit_but_is_never_the_latest_alert(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    app.on_book(_top(slug, "0.80", "0.92", W + 10_000))          # first book: silent baseline at 0.92
    app.tick(W + 10_100)
    s = app.snapshot_data
    assert s["levels_hit"]["BTC"]["Up"] == ["0.88", "0.91"]      # reached silently: shown in the grid
    assert s["latest_price_alert"] is None and app.latest_price is None
    assert [a for a in s["alerts"] if a["kind"] == "price"] == [] and app.notifier.levels == []


def test_reconnect_baseline_counts_in_levels_hit_but_never_replaces_the_latest_alert(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    app.on_book(_top(slug, "0.80", "0.85", W + 10_000))
    app.on_book(_top(slug, "0.80", "0.89", W + 11_000))          # announced: BTC Up 88
    app.books.connects += 1                                      # reconnect ...
    app.on_book(_top(slug, "0.80", "0.97", W + 12_000))          # ... baseline at 0.97: 91 and 96 silent
    app.tick(W + 12_100)
    s = app.snapshot_data
    assert s["levels_hit"]["BTC"]["Up"] == ["0.88", "0.91", "0.96"]
    assert s["latest_price_alert"]["label"] == "88" and s["latest_price_alert"]["next_label"] == "91"
    assert app.notifier.levels == ["BTC Up 88"]


def test_latest_alert_is_set_by_announced_alerts_with_full_fields(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    app.on_book(_top(slug, "0.80", "0.85", W + 10_000))
    app.on_book(_top(slug, "0.80", "0.92", W + 10_500))          # announces 88 then 91
    app.tick(W + 10_600)
    latest = app.snapshot_data["latest_price_alert"]
    assert {k: latest[k] for k in ("kind", "coin", "side", "level", "label", "ask", "ask_c", "t_ms",
                                    "window_open_ms", "next_label", "in_current_window")} == {
        "kind": "price", "coin": "BTC", "side": "Up", "level": "0.91", "label": "91", "ask": "0.92",
        "ask_c": "92", "t_ms": W + 10_500, "window_open_ms": W, "next_label": "96", "in_current_window": True}


def test_clock_alerts_never_replace_the_latest_price_alert(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    app.on_book(_top(slug, "0.80", "0.85", W + 110_000))
    app.on_book(_top(slug, "0.80", "0.89", W + 115_000))
    app.tick(W + 115_000)
    app.tick(W + 121_000)                                        # "Risk window" fires
    s = app.snapshot_data
    assert app.notifier.clocks == ["Risk window"]
    assert s["alerts"][0]["kind"] == "clock" and s["alerts"][0]["at_s"] == 120
    assert s["latest_price_alert"]["text"] == "BTC Up 88 (ask 0.89)"


def test_latest_alert_keeps_its_window_after_it_closes_and_levels_hit_resets(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    app.on_book(_top(slug, "0.80", "0.85", W + 10_000))
    app.on_book(_top(slug, "0.80", "0.89", W + 11_000))
    app.tick(W + 11_100)
    assert app.snapshot_data["latest_price_alert"]["in_current_window"] is True
    app.tick(W + 300_500)                                        # the next window is open
    s = app.snapshot_data
    assert s["latest_price_alert"]["window_open_ms"] == W         # still shown, marked as last window
    assert s["latest_price_alert"]["in_current_window"] is False
    assert s["levels_hit"]["BTC"] == {"Up": [], "Down": []}      # the grid starts over each window


def test_voice_flag_in_snapshot(cfg) -> None:
    app = ready_app(cfg)
    app.notifier.voice_on = True
    app.tick(W + 1_000)
    assert app.snapshot_data["voice_on"] is True
    app.notifier.voice_on = False
    app.tick(W + 1_250)
    assert app.snapshot_data["voice_on"] is False


# ------------------------------------------------------------------ risk indicator


def test_risk_indicator_samples_fresh_books_once_per_second_into_the_snapshot(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    top = _top(slug, "0.94", "0.96", W + 1_000)
    for i in range(12):                                          # 12 seconds, 4 ticks per second
        app.books.fresh[slug] = app.books.books[slug] = top
        for q in range(4):
            app.tick(W + 1_000 + i * 1000 + q * 250)
    r = app.snapshot_data["coins"][0]["risk"]
    assert r == {"level": "Low", "risk_pct": "5", "samples": 12}
    assert len(app.risk_states["BTC"].samples) == 12             # not 48: once per second


def test_risk_indicator_skips_stale_books_and_needs_ten_samples(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    for i in range(15):
        app.books.fresh[slug] = _top(slug, "0.94", "0.96", W + i * 1000) if i % 2 == 0 else None
        app.tick(W + 1_000 + i * 1000)
    r = app.snapshot_data["coins"][0]["risk"]
    assert r == {"level": None, "risk_pct": None, "samples": 8}  # 8 fresh of 15: below 10 -> "—"


def test_risk_indicator_resets_at_the_new_window(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    for i in range(12):
        app.books.fresh[slug] = _top(slug, "0.94", "0.96", W + i * 1000)
        app.tick(W + 1_000 + i * 1000)
    assert app.snapshot_data["coins"][0]["risk"]["level"] == "Low"
    nxt = f"btc-{W + 300_000}"
    app.books.fresh[nxt] = _top(nxt, "0.50", "0.52", W + 300_500)
    app.tick(W + 300_500)
    assert app.snapshot_data["coins"][0]["risk"] == {"level": None, "risk_pct": None, "samples": 1}


# ------------------------------------------------------------------ strategy indicator


def _spot_rows(asset: str, price: str, now: int) -> list[SpotSample]:
    return [SpotSample("coinbase", asset, price, price, price, now, now)]


def _feed_seconds(app, start_ms: int, seconds: int, *, prices: dict[str, tuple[str, str]], ticks_per_s: int = 1):
    """One tick (or more) per second; each coin's spot alternates between its two prices."""
    for i in range(seconds):
        for q in range(ticks_per_s):
            now = start_ms + i * 1000 + q * (1000 // ticks_per_s)
            app.spots.rows = [r for a, (p0, p1) in prices.items() for r in _spot_rows(a, (p0, p1)[i % 2], now)]
            app.tick(now)


BTC_UP = {"BTC": ("58300.00", "58300.10")}                     # ~15 bps above the price to beat, sigma tiny


def test_strategy_needs_120_s_of_spot_history(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    app.books.fresh[slug] = _top(slug, "0.88", "0.90", W)
    _feed_seconds(app, W + 1_000, 60, prices=BTC_UP)
    st = app.snapshot_data["coins"][0]["strategy"]
    assert st["state"] == "NO DATA" and st["reason"] == "sigma history 59/120 s"
    assert app.snapshot_data["slot"] == {"go": [], "same_direction": []}


def test_spot_buffer_samples_before_the_window_and_go_reaches_the_slot(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    app.books.fresh[slug] = _top(slug, "0.88", "0.90", W)
    _feed_seconds(app, W - 200_000, 200, prices=BTC_UP)         # no current window yet: buffer only
    assert "BTC" not in app.strategy_states and len(app.spot_buffers["BTC"].samples) == 200
    assert app.snapshot_data["coins"][0]["strategy"] is None
    _feed_seconds(app, W + 1_000, 5, prices=BTC_UP, ticks_per_s=4)
    assert len(app.spot_buffers["BTC"].samples) == 205              # 4 ticks per second, 1 sample each
    st = app.snapshot_data["coins"][0]["strategy"]
    assert (st["state"], st["side"], st["ask_c"]) == ("GO", "Up", "90")
    assert app.snapshot_data["slot"]["go"][0]["coin"] == "BTC"


def test_stale_book_is_no_data(cfg) -> None:
    app = ready_app(cfg)
    _feed_seconds(app, W - 200_000, 200, prices=BTC_UP)
    _feed_seconds(app, W + 1_000, 2, prices=BTC_UP)                 # no fresh book at all
    st = app.snapshot_data["coins"][0]["strategy"]
    assert (st["state"], st["reason"]) == ("NO DATA", "book stale")


def test_spot_buffer_survives_the_window_change_state_does_not(cfg) -> None:
    app = ready_app(cfg)
    slug = f"btc-{W}"
    app.books.fresh[slug] = _top(slug, "0.88", "0.90", W)
    _feed_seconds(app, W + 100_000, 199, prices=BTC_UP)
    assert app.strategy_states["BTC"].first_go_z
    n = len(app.spot_buffers["BTC"].samples)
    app.windows["BTC"][W + 300_000] = window_from_market(parse_market(market("BTC", W + 300_000, "58211.20")), cfg)[0]
    _feed_seconds(app, W + 300_000, 1, prices=BTC_UP)
    assert len(app.spot_buffers["BTC"].samples) == n + 1          # kept across the boundary (still < 301)
    assert app.strategy_states["BTC"].window_open_ms == W + 300_000
    assert app.strategy_states["BTC"].first_go_z == ()
    assert app.snapshot_data["coins"][0]["strategy"]["reason"] == "book stale"   # next window's book not fresh


def test_two_coins_go_up_make_one_bet_with_the_best(cfg) -> None:
    app = ready_app(cfg)
    app.track([window_from_market(parse_market(market("ETH", W, "3000.00")), cfg)[0]])
    for asset in ("BTC", "ETH"):
        slug = f"{asset.lower()}-{W}"
        app.books.fresh[slug] = _top(slug, "0.88", "0.90", W)
    prices = {**BTC_UP, "ETH": ("3000.60", "3000.61")}              # ETH ~2 bps up, more noise: lower z
    _feed_seconds(app, W - 200_000, 330, prices=prices)
    slot = app.snapshot_data["slot"]
    assert [g["coin"] for g in slot["go"]] == ["BTC", "ETH"]
    assert slot["same_direction"] == [{"side": "Up", "count": 2, "best_coin": "BTC", "best_z": slot["go"][0]["z"]}]


# ------------------------------------------------------------------ push after each tick


def test_on_snapshot_runs_once_per_tick_after_the_snapshot_is_built(cfg) -> None:
    app = ready_app(cfg)
    seen = []
    app.on_snapshot = lambda: seen.append(app.snapshot_data["now_ms"])
    for t in (W + 1_000, W + 1_250, W + 1_500):
        app.tick(t)
    assert seen == [W + 1_000, W + 1_250, W + 1_500]          # once per tick, with THAT tick's snapshot


def test_a_failing_push_is_logged_and_never_breaks_the_tick(cfg, caplog) -> None:
    app = ready_app(cfg)

    def boom() -> None:
        raise RuntimeError("page gone")

    app.on_snapshot = boom
    with caplog.at_level(logging.ERROR, logger="view.app"):
        app.tick(W + 2_000)
        app.tick(W + 2_250)
    assert app.snapshot_data["now_ms"] == W + 2_250
    assert caplog.text.count("snapshot push failed") == 2


def test_no_push_hook_by_default(cfg) -> None:
    app = ready_app(cfg)
    assert app.on_snapshot is None
    app.tick(W + 3_000)                                         # no error without a page server
    assert app.snapshot_data["now_ms"] == W + 3_000



# ------------------------------------------------------------------ GO alerts


def _go_app(cfg, *, fading: bool = False):
    from dataclasses import replace

    if fading:
        cfg = replace(cfg, strategy=replace(cfg.strategy, alert_fading=True))
    app = ready_app(cfg)
    _feed_seconds(app, W - 200_000, 200, prices=BTC_UP)        # sigma history before the window
    return app


def _book(app, ask: str | None, t: int) -> None:
    slug = f"btc-{W}"
    app.books.fresh[slug] = None if ask is None else _top(slug, "0.80", ask, t)


def test_go_alert_fires_once_and_becomes_the_latest_alert(cfg) -> None:
    app = _go_app(cfg)
    _book(app, "0.99", W)
    _feed_seconds(app, W + 1_000, 2, prices=BTC_UP)            # WATCH (ask too high): the baseline
    assert app.notifier.gos == []
    _book(app, "0.90", W + 3_000)
    _feed_seconds(app, W + 3_000, 3, prices=BTC_UP)            # GO, then still GO
    assert app.notifier.gos == ["BTC Up GO"]
    latest = app.snapshot_data["latest_price_alert"]
    assert (latest["kind"], latest["coin"], latest["side"], latest["ask_c"]) == ("go", "BTC", "Up", "90")
    assert latest["z"] is not None and latest["in_current_window"] and latest["next_level"] is None
    assert app.snapshot_data["alerts"][0]["kind"] == "go"


def test_go_already_on_at_startup_is_silent(cfg) -> None:
    app = _go_app(cfg)
    _book(app, "0.90", W)
    _feed_seconds(app, W + 1_000, 3, prices=BTC_UP)
    assert app.snapshot_data["coins"][0]["strategy"]["state"] == "GO"
    assert app.notifier.gos == [] and app.snapshot_data["latest_price_alert"] is None


def test_go_right_after_a_reconnect_is_silent_and_does_not_return(cfg) -> None:
    app = _go_app(cfg)
    _book(app, "0.99", W)
    _feed_seconds(app, W + 1_000, 2, prices=BTC_UP)            # baseline (WATCH) at connects 0
    app.books.connects += 1                                    # the markets WebSocket reconnected ...
    _book(app, "0.90", W + 3_000)
    _feed_seconds(app, W + 3_000, 2, prices=BTC_UP)            # ... and the coin is GO at once: silent
    _book(app, "0.99", W + 5_000)
    _feed_seconds(app, W + 5_000, 2, prices=BTC_UP)            # drops (WATCH) ...
    _book(app, "0.90", W + 7_000)
    _feed_seconds(app, W + 7_000, 2, prices=BTC_UP)            # ... and returns: still silent
    assert app.notifier.gos == []


def test_fading_is_off_by_default_and_fires_when_on(cfg) -> None:
    for fading, expected in ((False, []), (True, ["BTC Up fading"])):
        app = _go_app(cfg, fading=fading)
        _book(app, "0.99", W)
        _feed_seconds(app, W + 1_000, 1, prices=BTC_UP)
        _book(app, "0.90", W + 2_000)
        _feed_seconds(app, W + 2_000, 1, prices=BTC_UP)        # GO
        _feed_seconds(app, W + 3_000, 1, prices={"BTC": ("58211.20", "58211.25")})   # lead ~0: z far below 2.3
        assert app.notifier.gos == ["BTC Up GO"] and app.notifier.fadings == expected
        kinds = [a["kind"] for a in app.snapshot_data["alerts"]]
        assert kinds.count("fading") == len(expected)
        assert app.snapshot_data["latest_price_alert"]["kind"] == "go"   # fading never replaces the card


# ------------------------------------------------------------------ strategy CSV log

import csv as _csv  # noqa: E402

from view.strategylog import ROW_COLUMNS, StrategyLog  # noqa: E402


def _rows(app) -> list[dict]:
    return list(app.strategy_log.rows)


def test_one_csv_row_per_coin_per_second(cfg, tmp_path) -> None:
    app = ready_app(cfg)
    app.track([window_from_market(parse_market(market("ETH", W, "3000.00")), cfg)[0]])
    app.strategy_log = StrategyLog(tmp_path)
    _feed_seconds(app, W + 1_000, 3, prices={**BTC_UP, "ETH": ("3000.60", "3000.61")}, ticks_per_s=4)
    rows = _rows(app)
    assert len(rows) == 6 and sorted({r["coin"] for r in rows}) == ["BTC", "ETH"]
    assert [r["ts_ms"] for r in rows if r["coin"] == "BTC"] == [W + 1_000, W + 2_000, W + 3_000]
    r = rows[0]
    assert set(r) == set(ROW_COLUMNS) and r["window_start"] == W and r["p0"] == "58211.20"
    assert r["seconds_left"] == Decimal("299.000") and r["spot"] in ("58300.00", "58300.10")


def test_csv_rows_carry_book_prices_as_exact_strings(cfg, tmp_path) -> None:
    app = ready_app(cfg)
    app.strategy_log = StrategyLog(tmp_path)
    slug = f"btc-{W}"
    app.books.fresh[slug] = _top(slug, "0.885", "0.905", W)
    _feed_seconds(app, W + 1_000, 1, prices=BTC_UP)
    r = _rows(app)[0]
    assert (r["up_bid"], r["up_ask"], r["down_bid"], r["down_ask"]) == ("0.885", "0.905", "0.095", "0.115")
    app.strategy_log.write(app.strategy_log.take())
    line = list(_csv.reader((tmp_path / f"{__import__('view.strategylog', fromlist=['utc_day']).utc_day(W)}.csv").open()))
    assert "0.905" in line[1] and not any("e" in c.lower() and c[0].isdigit() for c in line[1])


def test_no_row_for_a_coin_without_a_window(cfg, tmp_path) -> None:
    app = ready_app(cfg)
    app.strategy_log = StrategyLog(tmp_path)
    _feed_seconds(app, W - 10_000, 3, prices=BTC_UP)                     # before W: no current window
    assert _rows(app) == []


def _outcome_app(cfg, tmp_path, *, next_open: int, next_p0: str | None):
    app = make_app(cfg, FakeClient(), now_ms=W)
    app.track([window_from_market(parse_market(market("BTC", W, "58211.20")), cfg)[0]])
    app.strategy_log = StrategyLog(tmp_path)
    app.tick(W + 10_000)                                                  # window N current, p0 known
    app.track([window_from_market(parse_market(market("BTC", next_open, next_p0)), cfg)[0]])
    return app


@pytest.mark.parametrize(("next_p0", "outcome"), [("58211.20", "Up"), ("58211.19", "Down"), ("58300.00", "Up")])
def test_outcome_from_the_next_windows_price_to_beat_ties_go_up(cfg, tmp_path, next_p0, outcome) -> None:
    app = _outcome_app(cfg, tmp_path, next_open=W + 300_000, next_p0=next_p0)
    app.tick(W + 300_500)
    app.tick(W + 301_500)                                                 # a later tick does not write it again
    outs = app.strategy_log.outcomes
    assert outs == [{"window_start": W, "coin": "BTC", "p0": "58211.20", "settlement_price": next_p0,
                     "outcome": outcome, "source": "next_p0"}]


def test_no_outcome_until_the_next_price_to_beat_arrives_then_dropped(cfg, tmp_path) -> None:
    app = _outcome_app(cfg, tmp_path, next_open=W + 300_000, next_p0=None)
    app.tick(W + 300_500)
    assert app.strategy_log.outcomes == [] and ("BTC", W + 300_000) in app.pending_outcomes
    app.tick(W + 900_500)                                                 # two windows later: given up
    assert app.strategy_log.outcomes == [] and ("BTC", W + 300_000) not in app.pending_outcomes


def test_no_outcome_after_a_gap_even_if_a_later_window_has_a_price_to_beat(cfg, tmp_path) -> None:
    later = W + 2 * 3_600_000                                             # the next window seen opens 2 h later
    app = _outcome_app(cfg, tmp_path, next_open=later, next_p0="58211.20")
    app.tick(later + 500)
    assert app.strategy_log.outcomes == []
    assert ("BTC", W + 300_000) not in app.pending_outcomes              # N's entry dropped as stale, not matched
    assert list(app.pending_outcomes) == [("BTC", later + 300_000)]       # only the later window's own entry


def test_a_failing_log_never_breaks_the_tick(cfg, tmp_path, caplog) -> None:
    app = ready_app(cfg)

    class Broken(StrategyLog):
        def add_row(self, row):
            raise RuntimeError("disk on fire")

    app.strategy_log = Broken(tmp_path)
    with caplog.at_level(logging.ERROR, logger="view.app"):
        for t in (W + 1_000, W + 2_000, W + 3_000):
            app.tick(t)
    assert app.snapshot_data["now_ms"] == W + 3_000                      # the tick still built its snapshot
    assert caplog.text.count("strategy log row failed") == 1


async def _run_briefly(app, *, cancel: bool) -> None:
    task = asyncio.create_task(app.run())
    await asyncio.sleep(0.05)
    app.strategy_log.add_row({"ts_ms": W, "window_start": W, "coin": "BTC"})   # buffered, not flushed yet
    if cancel:
        task.cancel()                                                     # what Ctrl-C does to asyncio.run's task
    else:
        app.stop()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("cancel", [False, True])
async def test_final_flush_runs_on_stop_and_on_ctrl_c(cfg, tmp_path, cancel: bool) -> None:
    from view.strategylog import utc_day

    app = make_app(cfg, FakeClient(), now_ms=W)
    app.strategy_log = StrategyLog(tmp_path)
    await _run_briefly(app, cancel=cancel)
    lines = (tmp_path / f"{utc_day(W)}.csv").read_text().splitlines()
    assert lines[0].startswith("ts_ms,") and lines[1].startswith(f"{W},{W},BTC")



def test_fresh_book_with_no_ask_on_the_leader_logs_no_not_no_data(cfg, tmp_path) -> None:
    app = _go_app(cfg)
    app.strategy_log = StrategyLog(tmp_path)
    slug = f"btc-{W}"
    app.books.fresh[slug] = _top(slug, "0.97", None, W)                  # Up leads; nobody offers Up
    _feed_seconds(app, W + 1_000, 2, prices=BTC_UP)
    st = app.snapshot_data["coins"][0]["strategy"]
    assert (st["state"], st["reason"]) == ("NO", "no ask") and st["z"] is not None
    rows = [r for r in app.strategy_log.rows if r["coin"] == "BTC"]
    assert [r["state"] for r in rows] == ["NO", "NO"] and all(r["z"] is not None for r in rows)
    assert rows[0]["up_ask"] is None and rows[0]["up_bid"] == "0.97"
    app.books.fresh[slug] = None                                          # the book goes stale
    _feed_seconds(app, W + 3_000, 1, prices=BTC_UP)
    assert app.snapshot_data["coins"][0]["strategy"]["reason"] == "book stale"


# ------------------------------------------------------------------ GO-transition log


BTC_DOWN = {"BTC": ("57900.00", "57900.10")}                   # ~53 bps below the price to beat


def _logged(cfg, tmp_path):
    app = _go_app(cfg)
    app.strategy_log = StrategyLog(tmp_path)
    return app


def test_go_transitions_are_logged_with_the_alert_decision(cfg, tmp_path) -> None:
    app = _logged(cfg, tmp_path)
    _book(app, "0.99", W)
    _feed_seconds(app, W + 1_000, 2, prices=BTC_UP)            # WATCH: the silent baseline
    _book(app, "0.90", W + 3_000)
    _feed_seconds(app, W + 3_000, 3, prices=BTC_UP, ticks_per_s=4)   # GO, then held for 11 more ticks
    gos = app.strategy_log.gos
    assert len(gos) == 1 and app.notifier.gos == ["BTC Up GO"]
    g = gos[0]
    assert (g["ts_ms"], g["coin"], g["side"], g["ask"], g["bid"], g["alerted"]) == \
        (W + 3_000, "BTC", "Up", "0.90", "0.80", "true")
    assert g["seconds_left"] == Decimal("297.000") and g["z"] is not None and g["z_blend"] == g["z"]
    _book(app, "0.99", W + 6_000)
    _feed_seconds(app, W + 6_000, 1, prices=BTC_UP)            # drops out (ask out of band)
    _book(app, "0.90", W + 7_000)
    _feed_seconds(app, W + 7_000, 2, prices=BTC_UP)            # re-fires: logged, but the voice stays silent
    assert [x["alerted"] for x in app.strategy_log.gos] == ["true", "false"]
    assert app.notifier.gos == ["BTC Up GO"]


def test_a_coin_already_go_at_startup_is_logged_as_not_alerted(cfg, tmp_path) -> None:
    app = _logged(cfg, tmp_path)
    _book(app, "0.90", W)
    _feed_seconds(app, W + 1_000, 3, prices=BTC_UP)
    assert [(x["side"], x["alerted"]) for x in app.strategy_log.gos] == [("Up", "false")]
    assert app.notifier.gos == []


def test_a_flip_to_the_other_side_logs_and_alerts_once_per_side(cfg, tmp_path) -> None:
    app = _logged(cfg, tmp_path)
    slug = f"btc-{W}"
    _book(app, "0.99", W)
    _feed_seconds(app, W + 1_000, 254, prices=BTC_UP)          # WATCH baseline, continuous spot history
    _book(app, "0.90", W + 255_000)
    _feed_seconds(app, W + 255_000, 10, prices=BTC_UP)         # GO Up (alerted), then held
    app.books.fresh[slug] = _top(slug, "0.10", "0.12", W + 265_000)   # Down ask 0.90, Down bid 0.88
    _feed_seconds(app, W + 265_000, 3, prices=BTC_DOWN)        # spot falls below p0: GO Down in the last minute
    flips = [(x["side"], x["alerted"], x["ask"], x["bid"]) for x in app.strategy_log.gos]
    assert flips == [("Up", "true", "0.90", "0.80"), ("Down", "true", "0.90", "0.88")]
    assert app.notifier.gos == ["BTC Up GO", "BTC Down GO"]


def test_a_go_in_the_next_window_is_a_new_transition(cfg, tmp_path) -> None:
    app = _logged(cfg, tmp_path)
    app.windows["BTC"][W + 300_000] = window_from_market(parse_market(market("BTC", W + 300_000, "58211.20")), cfg)[0]
    _book(app, "0.99", W)
    _feed_seconds(app, W + 1_000, 2, prices=BTC_UP)
    _book(app, "0.90", W + 3_000)
    _feed_seconds(app, W + 3_000, 2, prices=BTC_UP)            # GO in window W (alerted)
    _feed_seconds(app, W + 5_000, 296, prices=BTC_UP)          # held to the end (NO under 20 s), continuous
    nxt = f"btc-{W + 300_000}"
    app.books.fresh[nxt] = _top(nxt, "0.88", "0.90", W + 301_000)
    _feed_seconds(app, W + 301_000, 2, prices=BTC_UP)          # GO again, new window
    rows = [(x["window_start"], x["alerted"]) for x in app.strategy_log.gos]
    assert rows == [(W, "true"), (W + 300_000, "true")]
