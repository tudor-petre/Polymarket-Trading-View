# Adapted from Polymarket-5min-Crypto-Bot tests/test_bookfeed.py (copied 2026-12-02)
"""view/bookfeed.py: subscriptions, fresh-or-None books, reconnects, key rejection, no secret leaks.

Offline only: local 127.0.0.1 WebSocket servers and a test-only key pair.
"""

from __future__ import annotations

import asyncio
import base64
import json
import random
from dataclasses import replace
from decimal import Decimal

import pytest
import websockets
from nacl.signing import SigningKey

from view.bookfeed import BookFeed
from view.credentials import ApiCredentials, Secret
from view.exchange import MarketDataConnector

FAKE_KEY_ID = "11111111-2222-3333-4444-555555555555"
FAKE_SECRET = base64.b64encode(bytes(SigningKey.generate())).decode()
T = 1_795_209_600_000


def creds() -> ApiCredentials:
    return ApiCredentials(key_id=Secret(FAKE_KEY_ID), secret_key=Secret(FAKE_SECRET))


class Clock:
    def __init__(self, t: int = T) -> None:
        self.t = t

    def __call__(self) -> int:
        return self.t


class FakeSession:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, list[str] | None]] = []

    async def subscribe_market_data(self, rid, slugs):
        self.sent.append(("sub", rid, list(slugs)))

    async def unsubscribe_market_data(self, rid):
        self.sent.append(("unsub", rid, None))


def md(slug: str, bid="0.55", ask="0.56") -> dict:
    return {"requestId": "x", "subscriptionType": "SUBSCRIPTION_TYPE_MARKET_DATA", "marketData": {
        "marketSlug": slug, "bids": [{"px": {"value": bid, "currency": "USD"}, "qty": "10"}],
        "offers": [{"px": {"value": ask, "currency": "USD"}, "qty": "20"}],
        "state": "MARKET_STATE_OPEN", "transactTime": "2026-11-20T21:20:00.5Z"}}


def make(cfg, clock=None, **bws):
    events = []
    c = cfg if not bws else replace(cfg, book_ws=replace(cfg.book_ws, **bws))
    feed = BookFeed(c, MarketDataConnector(creds()), lambda *e: events.append(e), clock_ms=clock or Clock(),
                    rng=random.Random(0))
    return feed, events


def kinds(events):
    return [e[0] for e in events]


# ----------------------------------------------------------------- subscriptions


async def test_reconcile_subscribes_and_unsubscribes(cfg) -> None:
    feed, _ = make(cfg)
    s = FakeSession()
    feed.set_markets(["a", "b"])
    await feed.reconcile(s, T)
    assert [(k, slugs) for k, _, slugs in s.sent] == [("sub", ["a"]), ("sub", ["b"])]
    feed.connected = True
    feed.on_message(md("a"), T)
    feed.set_markets(["b", "c"])
    s.sent.clear()
    await feed.reconcile(s, T + 1000)
    assert [k for k, _, _ in s.sent] == ["sub", "unsub"]
    assert s.sent[0][2] == ["c"]
    assert "a" not in feed.books and set(feed.subscribed) == {"b", "c"}
    await feed.reconcile(s, T + 2000)
    assert len(s.sent) == 2                                     # nothing new to send


async def test_rejected_subscription_retried_after_delay_and_logged_once(cfg) -> None:
    feed, events = make(cfg)
    s = FakeSession()
    feed.set_markets(["next"])
    await feed.reconcile(s, T)
    rid = feed.subscribed["next"]
    feed.on_message({"requestId": rid, "error": "market not open"}, T + 100)
    assert "next" not in feed.subscribed
    await feed.reconcile(s, T + 4_000)                          # within subscribe_retry_s (5 s)
    assert len(s.sent) == 1
    await feed.reconcile(s, T + 5_200)
    assert len(s.sent) == 2                                     # retried
    feed.on_message({"requestId": feed.subscribed["next"], "error": "market not open"}, T + 5_300)
    assert kinds(events).count("book_subscribe_failed") == 1    # retries are silent


async def test_books_only_kept_for_subscribed_markets(cfg) -> None:
    feed, _ = make(cfg)
    feed.set_markets(["a"])
    await feed.reconcile(FakeSession(), T)
    feed.on_message(md("a"), T)
    feed.on_message(md("zzz"), T)
    assert set(feed.books) == {"a"}
    assert feed.books["a"].best_bid == "0.55" and feed.books["a"].best_ask_sz == "20"


# ---------------------------------------------------------------- fresh-or-NULL


async def test_fresh_rules(cfg) -> None:
    clock = Clock()
    feed, events = make(cfg, clock)
    feed.set_markets(["a"])
    await feed.reconcile(FakeSession(), T)
    feed.connected = True
    feed.on_message(md("a"), T)
    assert feed.sample(["a"], T + 500)["a"] is not None
    assert feed.sample(["a"], T + 10_001)["a"] is None          # connection silent > stale_s (10 s)
    feed.on_message({"heartbeat": {}}, T + 11_000)
    assert feed.sample(["a"], T + 11_000)["a"] is not None      # heartbeat: unchanged book still fresh
    for t in range(20_000, 121_000, 9_000):
        feed.on_message({"heartbeat": {}}, T + t)
    assert feed.sample(["a"], T + 120_000)["a"] is not None
    assert feed.sample(["a"], T + 120_001)["a"] is None         # no message for this market > quiet_s
    feed.connected = False
    assert feed.sample(["a"], T)["a"] is None
    k = kinds(events)
    assert k.count("book_stale") >= 2 and k.count("book_fresh") >= 1


def test_disconnect_clears_books(cfg) -> None:
    feed, _ = make(cfg)
    feed.subscribed["a"] = "md-1"
    feed.connected = True
    feed.on_message(md("a"), T)
    feed._on_disconnect()
    assert feed.books == {} and feed.subscribed == {} and not feed.connected


def test_unknown_message_reported_once_by_keys_only(cfg) -> None:
    feed, events = make(cfg)
    feed.on_message({"surprise": {"secretish": "value"}}, T)
    feed.on_message({"surprise": {"other": 1}}, T)
    unknown = [e for e in events if e[0] == "book_ws_unknown_message"]
    assert len(unknown) == 1 and "surprise" in unknown[0][3] and "value" not in unknown[0][3]


def test_bad_book_message_is_an_event_not_a_crash(cfg) -> None:
    feed, events = make(cfg)
    feed.subscribed["a"] = "md-1"
    feed.on_message({"marketData": {"marketSlug": "a", "bids": [{"px": {"value": 0.5}, "qty": "1"}]}}, T)
    assert "book_parse_error" in kinds(events) and "a" not in feed.books


def test_numbers_are_never_floats(cfg) -> None:
    feed, _ = make(cfg)
    feed.subscribed["a"] = "md-1"
    feed.on_message(json.loads(json.dumps(md("a")), parse_float=Decimal), T)
    assert isinstance(feed.books["a"].best_bid, str)


# ---------------------------------------------------- connection loop (local server)


def fast(cfg, **bws):
    ws = replace(cfg.ws, backoff_base_s=0.01)
    b = replace(cfg.book_ws, **bws) if bws else cfg.book_ws
    return replace(cfg, ws=ws, book_ws=b)


async def wait_until(pred, tries=400):
    for _ in range(tries):
        if pred():
            return
        await asyncio.sleep(0.005)


async def stop(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_subscribes_receives_books_and_reconnects(cfg) -> None:
    async def handler(ws):
        sub = json.loads(await ws.recv())
        slug = sub["subscribe"]["marketSlugs"][0]
        await ws.send(json.dumps({"heartbeat": {}}))
        await ws.send(json.dumps(md(slug)))
        await asyncio.sleep(0.05)                               # then drop the connection

    events = []
    async with websockets.serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        conn = MarketDataConnector(creds(), url=f"ws://127.0.0.1:{port}/v1/ws/markets")
        feed = BookFeed(fast(cfg), conn, lambda *e: events.append(e), rng=random.Random(0))
        feed.set_markets(["cpc-btc-updown-5m-x"])
        task = asyncio.create_task(feed.run())
        await wait_until(lambda: "cpc-btc-updown-5m-x" in feed.books)
        assert feed.books["cpc-btc-updown-5m-x"].best_ask == "0.56"
        await wait_until(lambda: feed.connects >= 2)
        await stop(task)
    assert feed.connects >= 2 and feed.books == {} and not feed.connected
    assert kinds(events)[:2] == ["ws_connected", "ws_disconnected"]


async def test_watchdog_reconnects_silent_server(cfg) -> None:
    async def silent(ws):
        await ws.wait_closed()

    events = []
    async with websockets.serve(silent, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        conn = MarketDataConnector(creds(), url=f"ws://127.0.0.1:{port}/v1/ws/markets")
        feed = BookFeed(fast(cfg, watchdog_s=0.2, stale_s=0.1), conn, lambda *e: events.append(e))
        task = asyncio.create_task(feed.run())
        await wait_until(lambda: "ws_disconnected" in kinds(events))
        await stop(task)
    assert "watchdog" in next(e[3] for e in events if e[0] == "ws_disconnected")


async def test_rejected_handshake_logs_no_secrets(cfg) -> None:
    from websockets.datastructures import Headers
    from websockets.http11 import Response

    sigs = []

    def reject(connection, request):
        sigs.append(request.headers.get("X-PM-Signature", ""))
        return Response(401, "Unauthorized", Headers(), f"denied {sigs[-1]} {FAKE_KEY_ID}".encode())

    events = []
    async with websockets.serve(lambda ws: None, "127.0.0.1", 0, process_request=reject) as server:
        port = server.sockets[0].getsockname()[1]
        conn = MarketDataConnector(creds(), url=f"ws://127.0.0.1:{port}/v1/ws/markets")
        feed = BookFeed(fast(cfg), conn, lambda *e: events.append(e))
        task = asyncio.create_task(feed.run())
        await wait_until(lambda: kinds(events).count("ws_disconnected") >= 2)
        await stop(task)
    text = " ".join(str(e) for e in events)
    assert "ws_handshake" in text and "401" in text
    for secret in (FAKE_KEY_ID, FAKE_SECRET, *sigs):
        assert secret not in text


def test_D_unsubscribe_ack_is_recognised(cfg) -> None:
    feed, events = make(cfg)
    feed.on_message({"requestId": "md-1", "unsubscribed": {}}, T)
    assert "book_ws_unknown_message" not in kinds(events)
    assert feed.last_msg_ms == T                                 # still counts as connection activity


# ------------------------------------------------- revoked key: give up only on count AND span

from tests.conftest import ScriptedConnector, VirtualTimeLoop  # noqa: E402


def run_feed(cfg, decide, *, until_s: float, **bws) -> dict:
    """BookFeed.run() on virtual time with a scripted connector; stops at ``until_s``
    unless it gave up first. Backoff is the real full-jitter one (seeded)."""
    loop = VirtualTimeLoop()
    out: dict = {"events": []}
    feed_cfg = replace(cfg, book_ws=replace(cfg.book_ws, **bws)) if bws else cfg

    async def main() -> None:
        conn = ScriptedConnector(decide, clock=loop.time)
        feed = BookFeed(feed_cfg, conn, lambda *e: out["events"].append(e), rng=random.Random(7), mono=loop.time)
        task = asyncio.create_task(feed.run())
        done, _ = await asyncio.wait({task}, timeout=until_s)
        out.update(gave_up=bool(done), attempts=list(conn.attempts), feed=feed)
        if done:
            out["exc"] = task.exception()
            out["result"] = task.result() if out["exc"] is None else None
            await asyncio.sleep(until_s)                       # long after giving up ...
            out["attempts_later"] = list(conn.attempts)        # ... still no new handshake
        else:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    try:
        loop.run_until_complete(main())
    finally:
        loop.close()
    return out


def _detail(events, kind: str) -> list[str]:
    return [e[3] for e in events if e[0] == kind]


def test_five_401s_within_a_minute_keep_retrying(cfg) -> None:
    out = run_feed(cfg, lambda n, now: "401" if n < 5 else "hang", until_s=60)
    assert not out["gave_up"] and out["feed"].auth_failures == 5
    assert out["attempts"][4][0] < 60
    assert "ws_auth_rejected" not in kinds(out["events"])
    assert "auth rejected (5/5" in _detail(out["events"], "ws_disconnected")[-1]


def assert_stopped_cleanly(out) -> None:
    """Gave up on the key: run() RETURNED (no exception), the flag is set, the feed is
    disconnected, and connect() was never called again afterwards."""
    assert out["gave_up"] and out["exc"] is None and out["result"] is None
    assert out["feed"].key_rejected and not out["feed"].connected
    assert out["attempts_later"] == out["attempts"]


def test_401s_continuing_past_the_span_stop_the_handshake_cleanly(cfg) -> None:
    span = cfg.book_ws.auth_fail_min_span_s
    out = run_feed(cfg, lambda n, now: "401", until_s=3_000)
    assert_stopped_cleanly(out)
    first, last = out["attempts"][0][0], out["attempts"][-1][0]
    assert last - first >= span and len(out["attempts"]) >= cfg.book_ws.max_auth_failures
    (rejected,) = _detail(out["events"], "ws_auth_rejected")
    assert "API key rejected; not retrying" in rejected


def test_feed_keeps_retrying_while_not_rejected(cfg) -> None:
    out = run_feed(cfg, lambda n, now: "401" if n < 3 else "hang", until_s=600)
    assert not out["gave_up"] and not out["feed"].key_rejected


def test_a_success_after_nine_minutes_of_401s_resets_count_and_span(cfg) -> None:
    ok_at: list[float] = []

    def decide(n, now):
        if now < 540:
            return "401"
        if not ok_at:
            ok_at.append(now)
            return "ok"
        return "401"

    out = run_feed(cfg, decide, until_s=3_000, auth_fail_min_span_s=600)
    assert ok_at
    assert_stopped_cleanly(out)
    assert out["attempts"][-1][0] - ok_at[0] >= 600              # a new 600 s, counted from after the success
    assert kinds(out["events"]).count("ws_auth_rejected") == 1


def test_four_401s_a_success_four_401s_keep_retrying(cfg) -> None:
    script = ["401"] * 4 + ["ok"] + ["401"] * 4
    out = run_feed(cfg, lambda n, now: script[n] if n < len(script) else "hang", until_s=600,
                   auth_fail_min_span_s=0)
    assert not out["gave_up"] and out["feed"].auth_failures == 4


def test_timeouts_5xx_and_cloudflare_403s_never_count_or_reset(cfg) -> None:
    script = ["401", "timeout", "503", "403cf", "403json", "timeout", "401", "503", "401", "403cf", "401"]
    out = run_feed(cfg, lambda n, now: script[n] if n < len(script) else "hang", until_s=600,
                   auth_fail_min_span_s=0)
    assert_stopped_cleanly(out)
    assert len(out["attempts"]) == len(script)                   # gave up exactly on the 5th auth rejection
    assert "5 times in a row" in _detail(out["events"], "ws_auth_rejected")[0]


def test_max_auth_failures_from_config_is_respected(cfg) -> None:
    out = run_feed(cfg, lambda n, now: "401", until_s=600, max_auth_failures=2, auth_fail_min_span_s=0)
    assert_stopped_cleanly(out)
    assert len(out["attempts"]) == 2


def test_cloudflare_5xx_and_timeouts_never_stop_the_feed(cfg) -> None:
    out = run_feed(cfg, lambda n, now: ["403cf", "503", "timeout"][n % 3], until_s=3_000,
                   auth_fail_min_span_s=0)
    assert not out["gave_up"] and not out["feed"].key_rejected and out["feed"].auth_failures == 0
    assert len(out["attempts"]) > 50                             # kept reconnecting (with backoff)


# ----------------------------------------------- on_book: detection on every update


def test_on_book_called_for_every_subscribed_book_as_it_arrives(cfg) -> None:
    got = []
    feed = BookFeed(cfg, MarketDataConnector(creds()), lambda *e: None, clock_ms=Clock(), on_book=got.append)
    feed.subscribed["a"] = "md-1"
    feed.on_message(md("a", ask="0.88"), T + 1)
    feed.on_message(md("a", ask="0.89"), T + 2)
    feed.on_message(md("zzz"), T + 3)                           # not subscribed: not stored, not passed on
    feed.on_message({"heartbeat": {}}, T + 4)
    assert [(b.slug, b.best_ask, b.recv_ms) for b in got] == [("a", "0.88", T + 1), ("a", "0.89", T + 2)]
    assert got[-1] is feed.books["a"]


def test_a_failing_on_book_never_breaks_the_feed(cfg) -> None:
    events = []

    def broken(book):
        raise RuntimeError("consumer bug")

    feed = BookFeed(cfg, MarketDataConnector(creds()), lambda *e: events.append(e), clock_ms=Clock(),
                    on_book=broken)
    feed.subscribed["a"] = "md-1"
    feed.on_message(md("a"), T)
    feed.on_message(md("a", ask="0.60"), T + 1)
    assert feed.books["a"].best_ask == "0.60"                   # books still stored
    assert kinds(events).count("book_callback_error") == 2
