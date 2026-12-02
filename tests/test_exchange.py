# Adapted from Polymarket-5min-Crypto-Bot tests/test_exchange.py (copied 2026-12-02)
"""view/exchange.py: parsing real responses, error mapping, rate limiting, the 60 s list
guard, read-only surface. Offline: fake clients, httpx.MockTransport, 127.0.0.1 servers."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import httpx
import pytest

from view.exchange import (
    ExchangeError,
    ListRepeatRefused,
    NotAvailable,
    PolymarketReader,
    parse_book,
    parse_candles,
    parse_market,
)
from view.timeutil import iso_to_ms
from polymarket_us import (
    APIConnectionError,
    APITimeoutError,
    BadRequestError,
    InternalServerError,
    NotFoundError,
    RateLimitError,
)
from tests.conftest import FakeClient, load_fixture

VIEW = Path(__file__).resolve().parents[1] / "view"
MARKET = load_fixture("market_resolved_btc_5m.json")            # a GET /v1/market/slug/{slug} answer


# --------------------------------------------------------------------- parsing


def test_parse_resolved_market() -> None:
    info = parse_market(load_fixture("market_resolved_btc_5m.json")["market"])
    assert info is not None
    assert info.slug == "cpc-btc-updown-5m-2026-11-20-2120z"
    assert info.asset_symbol == "btc"
    assert info.index_symbol == "BRTI"
    assert info.horizon == "5m"
    assert info.window_start_ms == iso_to_ms("2026-11-20T21:20:00Z")
    assert info.window_end_ms - info.window_start_ms == 300_000
    assert info.price_decimals == 2
    assert info.price_to_beat == "58211.20"
    assert info.settlement_price == "58557.28"
    assert info.status == "MARKET_STATUS_RESOLVED"
    assert info.fee_coefficient == "0.095"
    assert isinstance(info.price_to_beat, str) and isinstance(info.settlement_price, str)


def test_parse_pre_open_market_has_no_prices() -> None:
    info = parse_market(load_fixture("market_next_btc_5m.json")["market"])
    assert info is not None
    assert info.status == "MARKET_STATUS_CLOSED"
    assert info.price_to_beat is None and info.settlement_price is None


def test_parse_market_ignores_non_updown() -> None:
    m = load_fixture("market_resolved_btc_5m.json")["market"]
    assert parse_market({**m, "assetPriceTerms": None}) is None
    terms = {**m["assetPriceTerms"], "marketType": "ASSET_PRICE_MARKET_TYPE_ABOVE_BELOW"}
    assert parse_market({**m, "assetPriceTerms": terms}) is None


@pytest.mark.parametrize(
    "patch",
    [
        {"priceToBeat": {"value": 58211.2, "currency": "USD"}},   # float value is refused
        {"priceToBeat": {"value": "58211.20", "currency": "EUR"}},
        {"windowStart": "not a time"},
        {"priceDecimals": "2"},
        {"asset": None},
    ],
)
def test_parse_market_rejects_malformed_terms(patch: dict) -> None:
    m = load_fixture("market_resolved_btc_5m.json")["market"]
    with pytest.raises(ExchangeError) as exc:
        parse_market({**m, "assetPriceTerms": {**m["assetPriceTerms"], **patch}})
    assert exc.value.kind == "parse"


def test_parse_book_fixture() -> None:
    raw = load_fixture("book_open_xrp_5m.json")
    top = parse_book(raw, recv_ms=123)
    md = raw["marketData"]
    assert top.slug == md["marketSlug"]
    assert top.state == "MARKET_STATE_OPEN"
    assert top.best_bid == md["bids"][0]["px"]["value"]
    assert top.best_bid_sz == md["bids"][0]["qty"]
    assert top.book_ts_ms == iso_to_ms(md["transactTime"])
    assert top.recv_ms == 123
    if not md["offers"]:
        assert top.best_ask is None and top.best_ask_sz is None


def test_parse_book_empty_and_missing_time() -> None:
    top = parse_book({"marketData": {"marketSlug": "s", "bids": [], "offers": [], "transactTime": None}}, 1)
    assert (top.best_bid, top.best_ask, top.book_ts_ms) == (None, None, None)
    with pytest.raises(ExchangeError):
        parse_book({"nope": {}}, 1)


def test_parse_candles_fixture_matches_by_asset() -> None:
    candles = parse_candles(load_fixture("asset_prices_1s.json"))
    assets = {c.price_asset for c in candles}
    assert assets == {"crypto:btc", "crypto:eth", "crypto:sol", "crypto:xrp"}
    assert all(c.ts_ms % 1000 == 0 for c in candles)
    assert all(isinstance(c.close, str) for c in candles)
    assert {c.tick_count for c in candles} == {60}


# ---------------------------------------------------------------- error mapping


def _resp(status: int) -> httpx.Response:
    return httpx.Response(status, request=httpx.Request("GET", "https://gateway.polymarket.us/x"))


@pytest.mark.parametrize(
    ("exc", "kind", "status", "cls"),
    [
        (NotFoundError("missing", response=_resp(404)), "not_found", 404, NotAvailable),
        (RateLimitError("slow down", response=_resp(429)), "rate_limited", 429, ExchangeError),
        (APITimeoutError(), "timeout", None, ExchangeError),
        (APIConnectionError(message="reset"), "connection", None, ExchangeError),
        (InternalServerError("boom", response=_resp(503)), "http", 503, ExchangeError),
        (BadRequestError("bad", response=_resp(400)), "http", 400, ExchangeError),
    ],
)
async def test_sdk_errors_are_mapped(exc, kind, status, cls) -> None:
    reader = PolymarketReader(0.001, timeout_s=5, client=FakeClient(raises=exc))
    with pytest.raises(cls) as caught:
        await reader.get_market("slug")
    assert caught.value.kind == kind
    assert caught.value.status == status


async def test_list_updown_paginates_and_filters() -> None:
    m = load_fixture("market_resolved_btc_5m.json")["market"]
    page1 = [m] * 100
    page2 = [m, {**m, "assetPriceTerms": None}]
    pages = iter([{"markets": page1}, {"markets": page2}])
    fake = FakeClient({"/v1/markets": lambda q: next(pages)})
    reader = PolymarketReader(0.001, timeout_s=5, client=fake)
    found = await reader.list_updown(iso_to_ms("2026-11-20T21:55:00Z"), iso_to_ms("2026-11-20T21:55:00Z"))
    assert len(found) == 101                       # non-Up/Down market dropped
    assert [q["offset"] for _, q in fake.calls] == [0, 100]
    q = fake.calls[0][1]
    assert q["endDateMin"] == "2026-11-20T21:55:00Z" and q["endDateMax"] == "2026-11-20T21:55:00Z"
    assert q["categories"] == ["crypto"]


async def test_index_history_query_and_limits() -> None:
    fake = FakeClient({"/v1/asset-prices/history": load_fixture("asset_prices_1s.json")})
    reader = PolymarketReader(0.001, timeout_s=5, client=fake)
    candles = await reader.get_index_history(["crypto:btc", "crypto:eth"], 100, 0)
    assert candles
    assert fake.calls[0][1]["bucket"] == "ASSET_PRICE_BUCKET_1S"
    assert fake.calls[0][1]["assets"] == ["crypto:btc", "crypto:eth"]
    with pytest.raises(ValueError):
        await reader.get_index_history([f"crypto:{i}" for i in range(11)], 0)


async def test_reader_closes_client() -> None:
    fake = FakeClient()
    async with PolymarketReader(0.001, timeout_s=5, client=fake):
        pass
    assert fake.closed


# ------------------------------------------------------------------ rate limit


async def test_every_reader_call_goes_through_the_one_limiter() -> None:
    fake = FakeClient({
        "/v1/asset-prices/history": {"series": []},
        "/v1/market/slug/s": {"market": {"slug": "s", "assetPriceTerms": None}},
        "/v1/markets": {"markets": []},
    })
    reader = PolymarketReader(0.001, timeout_s=5, client=fake)
    await reader.get_index_history(["crypto:btc"], 0)
    await reader.get_market("s")
    await reader.list_updown(0, 0)
    assert reader.requests_made == len(fake.calls) == 3


# ------------------------------------------------------------- read-only guard


def test_reader_exposes_only_read_methods() -> None:
    public = {n for n in dir(PolymarketReader) if not n.startswith("_")}
    assert public == {"close", "list_updown", "get_market", "get_index_history",
                      "requests_made", "rate_limit_pause_s", "list_retry_after_s"}
    banned = re.compile(r"order|cancel|portfolio|account|balance|position|ws|websocket|private|trade", re.I)
    assert not [n for n in public if banned.search(n)]


async def test_default_client_has_no_keys() -> None:
    reader = PolymarketReader(0.001, timeout_s=5)
    try:
        assert reader._client.key_id is None
        assert reader._client.secret_key is None
        assert reader._client.max_retries == 0
        assert reader._client.timeout == 5                 # the SDK's per-phase timeout comes from timeout_s
    finally:
        await reader.close()


def test_exchange_source_never_touches_trading_or_keys() -> None:
    src = (VIEW / "exchange.py").read_text(encoding="utf-8")
    for pattern in (r"\.orders\b", r"\.portfolio\b", r"\.account\b", r"\.ws\b", r"key_id\s*=", r"secret_key\s*=", r"\.post\(", r"\.delete\("):
        assert not re.search(pattern, src), pattern


def test_only_exchange_imports_the_sdk() -> None:
    importers = [
        p.name for p in VIEW.rglob("*.py")
        if re.search(r"^\s*(from|import)\s+polymarket_us\b", p.read_text(encoding="utf-8"), re.M)
    ]
    assert importers == ["exchange.py"]


def test_reader_cannot_be_given_credentials() -> None:
    import inspect

    params = set(inspect.signature(PolymarketReader.__init__).parameters)
    assert params == {"self", "min_interval_s", "timeout_s", "client", "limiter", "clock", "on_request",
                      "normal_max_wait_s", "rate_limit_pause_s", "list_repeat_guard_s"}


# ------------------------------------------- authenticated market data (WebSocket)

import base64  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402

import websockets  # noqa: E402
from nacl.signing import SigningKey  # noqa: E402

from view.credentials import ApiCredentials, Secret  # noqa: E402
from view.exchange import MARKET_DATA, MarketDataConnector, MarketDataSession  # noqa: E402

# Test-only key pair, generated here; never a real credential.
FAKE_KEY_ID = "11111111-2222-3333-4444-555555555555"
FAKE_SECRET = base64.b64encode(bytes(SigningKey.generate())).decode()


def fake_creds() -> ApiCredentials:
    return ApiCredentials(key_id=Secret(FAKE_KEY_ID), secret_key=Secret(FAKE_SECRET))


async def test_markets_ws_path_and_url_match_the_sdk(monkeypatch) -> None:
    """Our signing uses the SDK's create_auth_headers with OUR path constant, so that
    constant must equal the path the SDK's own markets WebSocket signs. Read it from
    the SDK (never hard-coded here): build the SDK's markets socket with a test-only
    key, intercept its connect, and verify its signature against MARKETS_WS_PATH."""
    from polymarket_us import AsyncPolymarketUS
    import polymarket_us.websocket.base as sdk_base

    from view.exchange import MARKETS_WS_PATH, MARKETS_WS_URL

    captured = {}

    async def fake_connect(url, additional_headers=None, **kw):      # no network
        captured["url"], captured["headers"] = url, dict(additional_headers)
        raise ConnectionRefusedError("intercepted by test")

    monkeypatch.setattr(sdk_base, "connect", fake_connect)
    client = AsyncPolymarketUS(key_id=FAKE_KEY_ID, secret_key=FAKE_SECRET)
    try:
        sdk_ws = client.ws.markets()
        assert sdk_ws.path == MARKETS_WS_PATH                         # the SDK's own attribute
        with pytest.raises(ConnectionRefusedError):
            await sdk_ws.connect()
    finally:
        await client.close()
    assert captured["url"] == MARKETS_WS_URL
    h = captured["headers"]
    vk = SigningKey(base64.b64decode(FAKE_SECRET)).verify_key
    vk.verify((h["X-PM-Timestamp"] + "GET" + MARKETS_WS_PATH).encode(), base64.b64decode(h["X-PM-Signature"]))


def test_connector_exposes_only_market_data() -> None:
    public = {n for n in dir(MarketDataConnector) if not n.startswith("_")}
    assert public == {"connect", "redact"}
    session = {n for n in dir(MarketDataSession) if not n.startswith("_")}
    assert session == {"subscribe_market_data", "unsubscribe_market_data", "recv"}
    banned = re.compile(r"order|cancel|portfolio|account|balance|position|private|trade|rfq", re.I)
    assert not [n for n in public | session if banned.search(n)]


def test_connector_does_not_expose_credentials() -> None:
    c = MarketDataConnector(fake_creds())
    assert FAKE_SECRET not in repr(c) and FAKE_SECRET not in str(vars(c))
    assert not hasattr(c, "credentials") and not hasattr(c, "key_id") and not hasattr(c, "secret_key")


def test_secrets_revealed_only_in_handshake_signing() -> None:
    src = (VIEW / "exchange.py").read_text(encoding="utf-8")
    reveal_lines = [i for i, line in enumerate(src.splitlines()) if ".reveal()" in line]
    assert len(reveal_lines) == 1
    before = src.splitlines()[: reveal_lines[0]]
    enclosing = next(line for line in reversed(before) if line.lstrip().startswith("def "))
    assert "def _handshake_headers" in enclosing
    for other in VIEW.rglob("*.py"):
        if other.name != "exchange.py":
            assert ".reveal()" not in other.read_text(encoding="utf-8"), other.name


def test_subscription_only_requests_market_data() -> None:
    assert MARKET_DATA == "SUBSCRIPTION_TYPE_MARKET_DATA"
    src = (VIEW / "exchange.py").read_text(encoding="utf-8")
    assert "/v1/ws/private" not in src
    for t in ("SUBSCRIPTION_TYPE_ORDER", "SUBSCRIPTION_TYPE_POSITION", "SUBSCRIPTION_TYPE_ACCOUNT", "SUBSCRIPTION_TYPE_RFQ"):
        assert t not in src


async def test_handshake_is_signed_and_subscribe_is_market_data() -> None:
    seen = {}

    async def handler(ws):
        seen["headers"] = dict(ws.request.headers)
        seen["path"] = ws.request.path
        seen["sub"] = json.loads(await ws.recv())
        seen["unsub"] = json.loads(await ws.recv())
        await ws.send(json.dumps({"heartbeat": {}}))
        await ws.wait_closed()

    async with websockets.serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        conn = MarketDataConnector(fake_creds(), url=f"ws://127.0.0.1:{port}/v1/ws/markets")
        async with conn.connect() as session:
            await session.subscribe_market_data("md-1", ["cpc-btc-updown-5m-x"])
            await session.unsubscribe_market_data("md-1")
            assert await session.recv() == {"heartbeat": {}}
    h = {k.lower(): v for k, v in seen["headers"].items()}
    assert h["x-pm-access-key"] == FAKE_KEY_ID
    assert h["x-pm-timestamp"].isdigit() and h["x-pm-signature"]
    # the signature verifies against timestamp + "GET" + path with the matching public key
    vk = SigningKey(base64.b64decode(FAKE_SECRET)).verify_key
    vk.verify((h["x-pm-timestamp"] + "GET/v1/ws/markets").encode(), base64.b64decode(h["x-pm-signature"]))
    assert seen["sub"] == {"subscribe": {"requestId": "md-1", "subscriptionType": "SUBSCRIPTION_TYPE_MARKET_DATA",
                                         "marketSlugs": ["cpc-btc-updown-5m-x"]}}
    assert seen["unsub"] == {"unsubscribe": {"requestId": "md-1"}}


async def test_failed_handshake_error_contains_no_secrets(caplog) -> None:
    """The server rejects the handshake and echoes our auth headers back in the body."""
    from websockets.datastructures import Headers
    from websockets.http11 import Response

    captured = {}

    def reject(connection, request):
        sig = request.headers.get("X-PM-Signature", "")
        captured["sig"] = sig
        body = (f"bad key {request.headers.get('X-PM-Access-Key')} sig {sig} "
                f"X-PM-Signature: {sig}").encode()
        return Response(401, "Unauthorized", Headers([("Content-Type", "text/plain")]), body)

    async with websockets.serve(lambda ws: None, "127.0.0.1", 0, process_request=reject) as server:
        port = server.sockets[0].getsockname()[1]
        conn = MarketDataConnector(fake_creds(), url=f"ws://127.0.0.1:{port}/v1/ws/markets")
        with pytest.raises(ExchangeError) as caught:
            async with conn.connect():
                pass
    err = caught.value
    text = f"{err} {err!r} {err.args}"
    assert err.kind == "ws_handshake" and "401" in text
    for secret in (FAKE_KEY_ID, FAKE_SECRET, captured["sig"]):
        assert secret not in text
    assert err.__cause__ is None and err.__suppress_context__      # no chained exception to leak


def test_redact_masks_auth_header_values_even_if_unknown() -> None:
    conn = MarketDataConnector(fake_creds())
    text = "X-PM-Access-Key: abc X-PM-Signature: zzzz== x-pm-timestamp=123 {'X-PM-Signature': 'qq'}"
    out = conn.redact(text)
    assert "abc" not in out and "zzzz==" not in out and "123" not in out and "qq" not in out


async def test_connector_cannot_reach_rest() -> None:
    """The authenticated object has no HTTP client at all."""
    conn = MarketDataConnector(fake_creds())
    assert not any(hasattr(v, "get") and hasattr(v, "post") for v in vars(conn).values())


# ------------------------------------------- lane limiter (live / normal)

from view.exchange import LIVE, NORMAL, PriorityLimiter  # noqa: E402


class FakeTime:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    async def sleep(self, dt: float) -> None:
        for _ in range(5):              # let woken waiters run (and record the time) first
            await asyncio.sleep(0)
        self.t += dt


def lane_limiter(normal_max_wait_s=None) -> tuple[FakeTime, PriorityLimiter]:
    clk = FakeTime()
    return clk, PriorityLimiter(3, clock=clk, sleep=clk.sleep, normal_max_wait_s=normal_max_wait_s)


async def served(lim: PriorityLimiter, clk: FakeTime, requests: list[tuple[str, str]]) -> list[tuple[str, float]]:
    """Enqueue (name, lane) in this order (all at the same instant); return (name, start time) in service order."""
    order: list[tuple[str, float]] = []

    async def req(name: str, lane: str) -> None:
        await lim.acquire(lane)
        order.append((name, clk.t))

    await asyncio.gather(*(req(n, lane) for n, lane in requests))
    return order


async def test_live_requests_jump_the_queue_at_the_same_rate() -> None:
    clk, lim = lane_limiter()
    order = await served(lim, clk, [("first", NORMAL)])                      # takes the slot at t=0
    order += await served(lim, clk, [("clock", NORMAL), ("discovery", NORMAL), ("discovery2", NORMAL),
                                     ("ptb", LIVE)])                         # live arrives last ...
    assert [n for n, _ in order] == ["first", "ptb", "clock", "discovery", "discovery2"]  # ... served first
    assert [t for _, t in order] == pytest.approx([0, 3, 6, 9, 12])                       # spacing unchanged
    assert lim.acquired == 5 and lim.acquired_by_lane == {LIVE: 1, NORMAL: 4}


async def test_fifo_within_each_lane_and_lane_order() -> None:
    clk, lim = lane_limiter()
    await lim.acquire()                                                      # t=0
    reqs = [("n1", NORMAL), ("l1", LIVE), ("n2", NORMAL), ("l2", LIVE)]
    order = await served(lim, clk, reqs)
    assert [n for n, _ in order] == ["l1", "l2", "n1", "n2"]


async def test_normal_lane_anti_starvation() -> None:
    clk, lim = lane_limiter(normal_max_wait_s=10)
    await lim.acquire()                                                      # t=0
    order = await served(lim, clk, [("index", NORMAL)] + [(f"live{i}", LIVE) for i in range(10)])
    start = dict(order)["index"]
    assert start == pytest.approx(12)                # waited 3, 6, 9 < 10 behind live; at 12 (>= 10) it goes first
    assert start <= 10 + lim.interval_s              # bound: max wait + one slot
    assert [n for n, _ in order][:4] == ["live0", "live1", "live2", "index"]


async def test_starved_normal_slots_alternate_with_live() -> None:
    """6 normal requests all older than 10 s plus 3 live: N, L, N, L, N, L, then the rest."""
    clk, lim = lane_limiter(normal_max_wait_s=10)
    await lim.acquire()                                          # t=0
    lim.penalize(20)                                             # next slot at t=20: every normal is >= 10 s old
    reqs = [(f"N{i}", NORMAL) for i in range(6)] + [(f"L{i}", LIVE) for i in range(3)]
    order = await served(lim, clk, reqs)
    assert [n[0] for n, _ in order] == ["N", "L", "N", "L", "N", "L", "N", "N", "N"]
    assert [n for n, _ in order] == ["N0", "L0", "N1", "L1", "N2", "L2", "N3", "N4", "N5"]   # FIFO in each lane
    assert [t for _, t in order] == pytest.approx([20 + 3 * k for k in range(9)])


async def test_live_is_served_within_two_slots_after_a_rate_limit_pause() -> None:
    clk, lim = lane_limiter(normal_max_wait_s=10)
    await lim.acquire()                                          # t=0
    lim.penalize(30)                                             # a 429: nothing before t=30
    order: list[tuple[str, float]] = []

    async def req(name: str, lane: str) -> None:
        await lim.acquire(lane)
        order.append((name, clk.t))

    tasks = [asyncio.create_task(req(f"normal{i}", NORMAL)) for i in range(8)]
    await asyncio.sleep(0)
    clk.t = 12.0                                                 # live requests arrive later, during the pause
    tasks += [asyncio.create_task(req(f"live{i}", LIVE)) for i in range(2)]
    await asyncio.gather(*tasks)
    first_live = min(t for n, t in order if n.startswith("live"))
    assert first_live <= 30 + 2 * lim.interval_s - 1e-9          # within 2 slots of the pause ending
    assert order[0][0] == "normal0" and order[1][0] == "live0"   # one starved normal, then live
    normal_waits = [t for n, t in order if n.startswith("normal")]
    assert normal_waits == sorted(normal_waits)                  # normal stays FIFO


async def test_without_anti_starvation_normal_waits_for_all_live() -> None:
    clk, lim = lane_limiter(normal_max_wait_s=None)
    await lim.acquire()
    order = await served(lim, clk, [("index", NORMAL)] + [(f"live{i}", LIVE) for i in range(10)])
    assert order[-1][0] == "index"


async def test_priority_limiter_skips_cancelled_waiters() -> None:
    clk, lim = lane_limiter()
    await lim.acquire()
    doomed = asyncio.create_task(lim.acquire(LIVE))
    survivor_done = []

    async def survivor():
        await lim.acquire(NORMAL)
        survivor_done.append(clk.t)

    s = asyncio.create_task(survivor())
    await asyncio.sleep(0)
    doomed.cancel()                                              # e.g. a wait_for timeout
    await asyncio.gather(s, doomed, return_exceptions=True)
    assert survivor_done == pytest.approx([3])                   # took the next slot, not the one after
    assert lim.acquired == 2


async def test_priority_limiter_idle_then_immediate() -> None:
    clk, lim = lane_limiter()
    await lim.acquire()
    clk.t = 100.0                                                # long idle
    await lim.acquire(LIVE)
    assert clk.t == 100.0                                        # no needless wait


async def test_priority_limiter_rejects_bad_settings() -> None:
    with pytest.raises(ValueError):
        PriorityLimiter(0)
    with pytest.raises(ValueError):
        PriorityLimiter(3, normal_max_wait_s=0)
    with pytest.raises(ValueError):
        await PriorityLimiter(3).acquire("urgent")


# ------------------------------------------------- penalize: rate-limit pause for every lane


@pytest.mark.parametrize("lane", [LIVE, NORMAL])
async def test_penalize_pushes_the_next_slot_for_every_lane(lane) -> None:
    clk, lim = lane_limiter()
    await lim.acquire()                                          # t=0; next slot would be t=3
    lim.penalize(30)
    order = await served(lim, clk, [("x", lane)])
    assert order == [("x", pytest.approx(30))]
    assert lim.penalties == 1


async def test_penalize_never_shortens_the_wait() -> None:
    clk, lim = lane_limiter()
    await lim.acquire()
    lim.penalize(30)
    lim.penalize(5)                                              # later, shorter: no effect
    lim.penalize(0)
    assert (await served(lim, clk, [("x", NORMAL)]))[0][1] == pytest.approx(30)
    assert lim.penalties == 2


async def test_lane_order_holds_after_the_pause() -> None:
    clk, lim = lane_limiter(normal_max_wait_s=10)
    await lim.acquire()
    lim.penalize(30)
    order = await served(lim, clk, [("n", NORMAL), ("l", LIVE)])
    # the normal request has waited 30 s >= 10 s by the time the pause ends, so it goes first
    assert [n for n, _ in order] == ["n", "l"]
    assert [t for _, t in order] == pytest.approx([30, 33])
    clk2, lim2 = lane_limiter(normal_max_wait_s=None)
    await lim2.acquire()
    lim2.penalize(30)
    assert [n for n, _ in await served(lim2, clk2, [("n", NORMAL), ("l", LIVE)])] == ["l", "n"]


def _reader_on(lim, client, *, pause=30.0) -> PolymarketReader:
    return PolymarketReader(3, timeout_s=5, client=client, limiter=lim, rate_limit_pause_s=pause)


class ScriptedClient:
    """Raises the scripted errors in order, then answers; records each start time."""

    def __init__(self, clk: FakeTime, errors: list[BaseException]) -> None:
        self.clk, self.errors, self.starts = clk, list(errors), []

    async def get(self, path, *, query=None):
        self.starts.append(self.clk.t)
        if self.errors:
            raise self.errors.pop(0)
        return MARKET

    async def close(self):
        pass


@pytest.mark.parametrize("exc", [
    RateLimitError("slow down", response=_resp(429)),
    BadRequestError("<html>error code: 1015</html>", response=httpx.Response(
        403, text="<html>error code: 1015</html>", request=httpx.Request("GET", "https://gateway.polymarket.us/x"))),
])
async def test_rate_limited_response_pauses_the_whole_limiter(exc) -> None:
    """A 429 / 1015 on one request pushes out the slot of a request already waiting
    (even while the dispatcher is sleeping toward its normal 3 s slot)."""
    clk, lim = lane_limiter()
    client = ScriptedClient(clk, [exc])
    reader = _reader_on(lim, client)
    results = await asyncio.gather(reader.get_market("a", lane=LIVE), reader.get_market("b", lane=NORMAL),
                                   return_exceptions=True)
    assert isinstance(results[0], ExchangeError) and results[0].kind == "rate_limited"
    assert results[1].slug == MARKET["market"]["slug"]
    assert client.starts == pytest.approx([0, 30])               # not 3: paused for rate_limit_pause_s
    assert lim.penalties == 1


@pytest.mark.parametrize("exc", [BadRequestError("bad", response=_resp(400)), APITimeoutError(),
                                 InternalServerError("boom", response=_resp(503)),
                                 NotFoundError("no", response=_resp(404))])
async def test_other_errors_do_not_pause_the_limiter(exc) -> None:
    clk, lim = lane_limiter()
    client = ScriptedClient(clk, [exc])
    reader = _reader_on(lim, client)
    await asyncio.gather(reader.get_market("a"), reader.get_market("b"), return_exceptions=True)
    assert client.starts == pytest.approx([0, 3])
    assert lim.penalties == 0


async def test_no_pause_configured_means_no_penalty() -> None:
    clk, lim = lane_limiter()
    client = ScriptedClient(clk, [RateLimitError("slow down", response=_resp(429))])
    reader = _reader_on(lim, client, pause=None)
    await asyncio.gather(reader.get_market("a"), reader.get_market("b"), return_exceptions=True)
    assert client.starts == pytest.approx([0, 3]) and lim.penalties == 0


async def test_reader_passes_the_lane_to_the_limiter() -> None:
    clk, lim = lane_limiter()
    fake = FakeClient({
        "/v1/asset-prices/history": {"series": []},
        "/v1/market/slug/s": {"market": {"slug": "s", "assetPriceTerms": None}},
    })
    reader = PolymarketReader(3, timeout_s=5, client=fake, limiter=lim)
    await reader.get_index_history(["crypto:btc"], 0)            # occupies t=0
    await asyncio.gather(reader.get_index_history(["crypto:btc"], 0), reader.get_market("s", lane=LIVE))
    assert [p for p, _ in fake.calls] == ["/v1/asset-prices/history", "/v1/market/slug/s",
                                          "/v1/asset-prices/history"]
    assert lim.acquired_by_lane == {LIVE: 1, NORMAL: 2}
    with pytest.raises(ValueError):
        await reader.get_market("s", lane="urgent")


def test_default_reader_uses_the_lane_limiter_with_config_values() -> None:
    reader = PolymarketReader(3, timeout_s=5, client=FakeClient(), normal_max_wait_s=10)
    assert isinstance(reader._limiter, PriorityLimiter)
    assert reader._limiter.normal_max_wait_s == 10 and reader._limiter.interval_s == 3


# ------------------------------------------- REST timing, total deadline, error kinds

from polymarket_us import APIStatusError, AsyncPolymarketUS  # noqa: E402

from view.exchange import EP_MARKET, RestTiming  # noqa: E402


class StepClock:
    """Fake monotonic clock that fakes advance explicitly."""

    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


class AdvancingLimiter:
    """Limiter stand-in: 'waits' by advancing the fake clock."""

    def __init__(self, clk: StepClock, wait_s: float) -> None:
        self.clk, self.wait_s, self.acquired = clk, wait_s, 0

    async def acquire(self, lane: str = "normal") -> None:
        self.clk.t += self.wait_s
        self.acquired += 1


class TimedClient:
    """SDK stand-in: each call takes `duration_s` of fake time, then answers or raises."""

    def __init__(self, clk: StepClock, duration_s: float, response=None, raises=None) -> None:
        self.clk, self.duration_s, self.response, self.raises = clk, duration_s, response, raises
        self.calls: list[str] = []

    async def get(self, path, *, query=None):
        self.calls.append(path)
        self.clk.t += self.duration_s
        if self.raises is not None:
            raise self.raises
        return self.response

    async def close(self):
        pass


def timed_reader(*, wait_s=0.0, duration_s=0.0, response=None, raises=None, timeout_s=5.0):
    clk = StepClock()
    seen: list[RestTiming] = []
    client = TimedClient(clk, duration_s, response, raises)
    reader = PolymarketReader(3, timeout_s=timeout_s, client=client, limiter=AdvancingLimiter(clk, wait_s),
                              clock=clk, on_request=seen.append)
    return reader, client, seen


def _status_resp(status: int, text: str = "") -> httpx.Response:
    return httpx.Response(status, text=text, request=httpx.Request("GET", "https://gateway.polymarket.us/x"))


async def test_queue_wait_and_duration_are_measured_separately() -> None:
    reader, _, seen = timed_reader(wait_s=2.5, duration_s=0.7, response=MARKET)
    assert (await reader.get_market("s")).slug == MARKET["market"]["slug"]
    (t,) = seen
    assert (t.queue_wait_ms, t.duration_ms) == (2500, 700)
    assert (t.path, t.endpoint, t.slug) == ("/v1/market/slug/s", EP_MARKET, "s")
    assert (t.status, t.error, t.kind, t.attempt, t.ok) == ("2xx", None, None, 1, True)


async def test_failed_request_is_timed_with_class_and_status() -> None:
    reader, _, seen = timed_reader(wait_s=1.0, duration_s=0.4,
                                   raises=InternalServerError("boom", response=_resp(503)))
    with pytest.raises(ExchangeError):
        await reader.get_market("s")
    (t,) = seen
    assert (t.queue_wait_ms, t.duration_ms) == (1000, 400)
    assert (t.status, t.error, t.kind, t.ok) == ("503", "InternalServerError", "http", False)


async def test_hung_request_hits_the_total_deadline_and_the_limiter_stays_usable() -> None:
    release = asyncio.Event()

    class HangsOnce:
        def __init__(self) -> None:
            self.calls = 0

        async def get(self, path, *, query=None):
            self.calls += 1
            if self.calls == 1:
                await release.wait()                 # never set: a hung request
            return MARKET

    seen: list[RestTiming] = []
    reader = PolymarketReader(0.001, timeout_s=0.05, client=HangsOnce(), on_request=seen.append)
    with pytest.raises(ExchangeError) as caught:
        await reader.get_market("s")
    assert caught.value.kind == "timeout"
    assert seen[0].error == "TimeoutError" and seen[0].kind == "timeout"
    assert (await reader.get_market("s")) is not None  # next request goes through the same limiter
    assert reader.requests_made == 2


@pytest.mark.parametrize("exc", [APITimeoutError(), httpx.ReadTimeout("slow"), httpx.ConnectTimeout("slow")])
async def test_every_timeout_type_maps_to_timeout(exc) -> None:
    reader, _, seen = timed_reader(raises=exc)
    with pytest.raises(ExchangeError) as caught:
        await reader.get_market("s")
    assert caught.value.kind == "timeout"
    assert seen[0].kind == "timeout" and seen[0].error == type(exc).__name__


async def test_raw_httpx_transport_error_maps_to_connection() -> None:
    reader, _, _ = timed_reader(raises=httpx.ConnectError("refused"))
    with pytest.raises(ExchangeError) as caught:
        await reader.get_market("s")
    assert caught.value.kind == "connection"


@pytest.mark.parametrize(
    ("exc", "kind", "status"),
    [
        (RateLimitError("slow down", response=_status_resp(429)), "rate_limited", 429),
        (RateLimitError("<html>...</html>", response=_status_resp(429, "<html>error code: 1015</html>")),
         "rate_limited", 429),
        (APIStatusError("error code: 1015", response=_status_resp(403, "error code: 1015")), "rate_limited", 403),
        (BadRequestError("bad", response=_status_resp(400)), "http", 400),
    ],
)
async def test_rate_limit_detection(exc, kind, status) -> None:
    reader, _, seen = timed_reader(raises=exc)
    with pytest.raises(ExchangeError) as caught:
        await reader.get_market("s")
    assert (caught.value.kind, caught.value.status) == (kind, status)
    assert seen[0].rate_limited is (kind == "rate_limited")


@pytest.mark.parametrize("text", ['{"message": "market 1015 not found"}', "error 1015", "code: 1015"])
async def test_a_400_mentioning_1015_is_not_rate_limited(text) -> None:
    exc = BadRequestError("market 1015 not found", response=_status_resp(400, text), body=text)
    reader, _, seen = timed_reader(raises=exc)
    with pytest.raises(ExchangeError) as caught:
        await reader.get_market("s")
    assert (caught.value.kind, caught.value.status) == ("http", 400)
    assert seen[0].rate_limited is False


async def test_long_error_pages_are_shortened_in_messages() -> None:
    page = "<html>" + "x" * 5000 + "error code: 1015</html>"
    reader, _, _ = timed_reader(raises=RateLimitError(page, response=_status_resp(429, page)))
    with pytest.raises(ExchangeError) as caught:
        await reader.get_market("s")
    assert len(str(caught.value)) < 300


def test_timeout_s_is_required_and_validated() -> None:
    with pytest.raises(TypeError):
        PolymarketReader(3, client=FakeClient())    # type: ignore[call-arg]
    for bad in (0, -1, True, "20"):
        with pytest.raises(ValueError):
            PolymarketReader(3, timeout_s=bad, client=FakeClient())


async def test_observer_errors_never_break_a_request() -> None:
    def broken(_t):
        raise RuntimeError("observer bug")

    reader = PolymarketReader(0.001, timeout_s=5, client=FakeClient({"/v1/market/slug/s": MARKET}),
                              on_request=broken)
    assert (await reader.get_market("s")) is not None


async def test_cancelled_request_is_not_reported() -> None:
    gate = asyncio.Event()

    class Hangs:
        async def get(self, path, *, query=None):
            await gate.wait()

    seen: list[RestTiming] = []
    reader = PolymarketReader(0.001, timeout_s=5, client=Hangs(), on_request=seen.append)
    task = asyncio.create_task(reader.get_market("s"))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert seen == []


async def test_list_updown_records_the_attempt_number() -> None:
    reader, _, seen = timed_reader(response={"markets": []})
    await reader.list_updown(0, 0, attempt=3)
    assert seen[0].attempt == 3 and seen[0].endpoint == "/v1/markets"


async def test_timing_log_line_has_no_query_or_headers(caplog) -> None:
    reader, _, _ = timed_reader(wait_s=0.25, duration_s=0.1, response={"markets": []})
    with caplog.at_level(logging.INFO, logger="view.exchange"):
        await reader.list_updown(iso_to_ms("2026-11-20T21:55:00Z"), iso_to_ms("2026-11-20T21:55:00Z"))
    lines = [r.getMessage() for r in caplog.records if r.name == "view.exchange"]
    assert lines == ["rest GET /v1/markets status=2xx error=- queue_wait_ms=250 duration_ms=100 attempt=1 lane=normal"]
    for banned in ("?", "endDate", "crypto", "User-Agent", "X-PM", "Authorization", "Content-Type"):
        assert banned.lower() not in lines[0].lower(), banned


# --------------------------------------------- the real SDK, offline (httpx.MockTransport)


async def _reader_with_transport(handler, *, timeout_s: float = 5) -> PolymarketReader:
    reader = PolymarketReader(0.001, timeout_s=timeout_s)
    sdk = reader._client
    assert isinstance(sdk, AsyncPolymarketUS)
    await sdk._http.aclose()
    sdk._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=timeout_s)
    return reader


async def test_real_sdk_rest_carries_no_auth_headers_and_is_never_retried_by_the_sdk() -> None:
    seen: list[httpx.Request] = []
    status = [200]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status[0], json=MARKET if status[0] == 200 else {"message": "down"})

    reader = await _reader_with_transport(handler)
    try:
        assert (await reader.get_market("s")).slug == MARKET["market"]["slug"]
        status[0] = 503
        with pytest.raises(ExchangeError):
            await reader.get_market("s")
    finally:
        await reader.close()
    assert len(seen) == 2                                         # one transport call per _get: no SDK retry
    for req in seen:
        names = {k.lower() for k in req.headers}
        assert not {n for n in names if n.startswith("x-pm-")}
        assert "authorization" not in names
        assert req.headers["user-agent"].startswith("polymarket-us-python")   # SDK User-Agent unchanged
        assert req.url.host == "gateway.polymarket.us"


async def test_real_sdk_hung_response_hits_the_total_deadline() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(200, json={})

    reader = await _reader_with_transport(handler, timeout_s=0.05)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    try:
        with pytest.raises(ExchangeError) as caught:
            await reader.get_market("s")
    finally:
        await reader.close()
    assert caught.value.kind == "timeout"
    assert loop.time() - t0 < 2


# ------------------------------------------- index range worked out at send time (Step 3b-2)


class OrderLimiter:
    """Records the order of limiter grants and range computations."""

    acquired = 0

    def __init__(self, log: list) -> None:
        self.log = log

    async def acquire(self, lane: str = "normal") -> None:
        self.log.append(("acquire", lane))
        self.acquired += 1


async def test_index_range_at_send_is_computed_after_the_slot_and_logged(caplog) -> None:
    import logging

    order: list = []
    series = {"series": [{"asset": {"assetClass": "ASSET_CLASS_CRYPTO", "symbol": "btc"},
                          "candles": [{"close": "1.00", "timestamp": ts, "tickCount": 60} for ts in (100, 101, 102)]}]}

    class Client(FakeClient):
        async def get(self, path, *, query=None):
            order.append(("get", query["from"], query["to"]))
            return series

    def range_at_send():
        order.append(("range",))
        return 100, 102

    reader = PolymarketReader(0.001, timeout_s=5, client=Client(), limiter=OrderLimiter(order))
    with caplog.at_level(logging.INFO, logger="view.exchange"):
        candles = await reader.get_index_history(["crypto:btc"], lane="live", range_at_send=range_at_send)
    assert order == [("acquire", "live"), ("range",), ("get", 100, 102)]
    assert len(candles) == 3
    line = [r.getMessage() for r in caplog.records if r.getMessage().startswith("index GET")]
    assert line == ["index GET from=100 (1970-01-01T00:01:40.000Z) to=102 (1970-01-01T00:01:42.000Z) candles=3 "
                    "first=1970-01-01T00:01:40.000Z last=1970-01-01T00:01:42.000Z lane=live"]


async def test_index_range_at_send_with_nothing_to_fetch_sends_no_request() -> None:
    order: list = []
    client = FakeClient()
    reader = PolymarketReader(0.001, timeout_s=5, client=client, limiter=OrderLimiter(order))
    assert await reader.get_index_history(["crypto:btc"], range_at_send=lambda: (200, 199)) == []
    assert client.calls == [] and order == [("acquire", "normal")]


async def test_index_fixed_range_still_works_and_to_zero_means_now() -> None:
    client = FakeClient({"/v1/asset-prices/history": {"series": []}})
    reader = PolymarketReader(0.001, timeout_s=5, client=client, limiter=OrderLimiter([]))
    await reader.get_index_history(["crypto:btc"], 500, 0)
    assert (client.calls[0][1]["from"], client.calls[0][1]["to"]) == (500, 0)


def test_reader_exposes_the_rate_limit_pause() -> None:
    assert PolymarketReader(1, timeout_s=5, client=FakeClient(), rate_limit_pause_s=30).rate_limit_pause_s == 30
    assert PolymarketReader(1, timeout_s=5, client=FakeClient()).rate_limit_pause_s is None


# ---------------------------------------- handshake status and auth classification (Step 3d)

from view.exchange import HandshakeRejected, is_auth_rejection  # noqa: E402

CF_1015 = b"<!DOCTYPE html><html><title>Access denied | gateway.polymarket.us used Cloudflare</title>error code: 1015</html>"
CF_1020 = b"<html><body>Access denied. error code: 1020</body></html>"
CF_CHALLENGE = b"<!DOCTYPE html><html><head><title>Just a moment...</title></head><body></body></html>"


@pytest.mark.parametrize("status, body, counts", [
    (401, b"", True),
    (401, CF_1015, True),                                         # 401 always counts
    (403, b'{"code":"unauthenticated","message":"invalid key"}', True),
    (403, CF_1015, False),
    (403, CF_1020, False),
    (403, CF_CHALLENGE, False),
    (403, b"", False),
    (403, None, False),
    (403, b"forbidden", False),                                   # not JSON
    (403, b'["not", "an", "object"]', False),
    (403, b'{"message":"blocked by Cloudflare"}', False),
    (403, b'{"error":"error code: 1015"}', False),
    (403, b'{"message":"' + b"x" * 3000 + b'"}', False),          # over 2 KB
    (503, b'{"message":"unavailable"}', False),
    (429, b'{"message":"slow down"}', False),
], ids=["401", "401-html", "403-json", "403-1015", "403-1020", "403-challenge", "403-empty", "403-none",
        "403-text", "403-list", "403-json-cloudflare", "403-json-error-code", "403-big", "503", "429"])
def test_is_auth_rejection(status, body, counts) -> None:
    assert is_auth_rejection(status, body) is counts


@pytest.mark.parametrize("status, body, auth", [
    (401, b"bad key", True),
    (403, b'{"code":"unauthenticated","message":"invalid key"}', True),
    (403, CF_1015, False),
], ids=["401", "403-json", "403-cloudflare"])
async def test_handshake_rejection_carries_status_but_no_body(status, body, auth) -> None:
    from websockets.datastructures import Headers
    from websockets.http11 import Response

    captured = {}

    def reject(connection, request):
        captured["sig"] = request.headers.get("X-PM-Signature", "")
        echoed = body if body.startswith(b"{") else \
            body + f" key {request.headers.get('X-PM-Access-Key')} sig {captured['sig']}".encode()
        return Response(status, "Rejected", Headers([("Content-Type", "text/plain")]), echoed)

    async with websockets.serve(lambda ws: None, "127.0.0.1", 0, process_request=reject) as server:
        port = server.sockets[0].getsockname()[1]
        conn = MarketDataConnector(fake_creds(), url=f"ws://127.0.0.1:{port}/v1/ws/markets")
        with pytest.raises(HandshakeRejected) as caught:
            async with conn.connect():
                pass
    err = caught.value
    assert (err.kind, err.status, err.auth_rejected) == ("ws_handshake", status, auth)
    text = f"{err} {err!r} {err.args}"
    for leaked in (FAKE_KEY_ID, FAKE_SECRET, captured["sig"], "invalid key", "error code", "bad key"):
        assert leaked not in text
    assert err.__cause__ is None and err.__suppress_context__


# ------------------------------------------- the 60 s list-repeat guard (CLAUDE.md hard rule 4)

T0 = iso_to_ms("2026-11-20T21:25:00Z")


def guarded_reader(clk: StepClock, client, **kw) -> tuple[PolymarketReader, AdvancingLimiter]:
    lim = AdvancingLimiter(clk, 0.0)
    return PolymarketReader(3, timeout_s=5, client=client, limiter=lim, clock=clk, **kw), lim


async def test_identical_list_within_60s_is_refused_before_anything_is_sent() -> None:
    clk = StepClock()
    fake = FakeClient({"/v1/markets": {"markets": []}})
    reader, lim = guarded_reader(clk, fake)
    await reader.list_updown(T0, T0 + 3_600_000)
    clk.t += 59.0
    with pytest.raises(ListRepeatRefused) as caught:
        await reader.list_updown(T0, T0 + 3_600_000)
    assert caught.value.kind == "repeat_refused"
    assert caught.value.retry_after_s == pytest.approx(1.0)
    assert len(fake.calls) == 1 and lim.acquired == 1            # no request, no limiter slot used
    assert reader.list_retry_after_s(T0, T0 + 3_600_000) == pytest.approx(1.0)
    clk.t += 1.0                                                 # exactly 60 s after the first send
    assert reader.list_retry_after_s(T0, T0 + 3_600_000) == 0.0
    await reader.list_updown(T0, T0 + 3_600_000)
    assert len(fake.calls) == 2


async def test_a_different_range_is_a_different_url_and_goes_out() -> None:
    clk = StepClock()
    fake = FakeClient({"/v1/markets": {"markets": []}})
    reader, _ = guarded_reader(clk, fake)
    await reader.list_updown(T0, T0 + 3_600_000)
    await reader.list_updown(T0 + 300_000, T0 + 3_900_000)      # next slot's range: new URL
    assert len(fake.calls) == 2


async def test_a_failed_list_request_still_counts_as_sent() -> None:
    """A 429 / 1015 answer means the URL went out: retrying it early is refused too."""
    clk = StepClock()
    fake = FakeClient(raises=RateLimitError("slow down", response=_resp(429)))
    reader, _ = guarded_reader(clk, fake)
    with pytest.raises(ExchangeError) as first:
        await reader.list_updown(T0, T0)
    assert first.value.kind == "rate_limited"
    clk.t += 15.0
    with pytest.raises(ListRepeatRefused):
        await reader.list_updown(T0, T0)
    assert len(fake.calls) == 1


async def test_two_identical_requests_queued_together_send_only_one() -> None:
    gate = asyncio.Event()

    class Slow(FakeClient):
        async def get(self, path, *, query=None):
            self.calls.append((path, query))
            await gate.wait()
            return {"markets": []}

    clk = StepClock()
    fake = Slow()
    reader, _ = guarded_reader(clk, fake)
    first = asyncio.create_task(reader.list_updown(T0, T0))
    await asyncio.sleep(0)
    with pytest.raises(ListRepeatRefused):                        # claimed before the first even finished
        await reader.list_updown(T0, T0)
    gate.set()
    await first
    assert len(fake.calls) == 1


async def test_pages_of_one_list_are_distinct_queries() -> None:
    m = MARKET["market"]
    pages = iter([{"markets": [m] * 100}, {"markets": [m]}])
    fake = FakeClient({"/v1/markets": lambda q: next(pages)})
    reader, _ = guarded_reader(StepClock(), fake)
    assert len(await reader.list_updown(T0, T0)) == 101
    assert [q["offset"] for _, q in fake.calls] == [0, 100]


async def test_guard_does_not_apply_to_single_market_or_index_requests() -> None:
    fake = FakeClient({"/v1/market/slug/s": MARKET, "/v1/asset-prices/history": {"series": []}})
    reader, _ = guarded_reader(StepClock(), fake)
    for _ in range(3):
        await reader.get_market("s")
        await reader.get_index_history(["crypto:btc"], 100, 0)
    assert len(fake.calls) == 6


@pytest.mark.parametrize("bad", [0, 30, 59.9, True, "60"])
def test_guard_cannot_be_set_below_60s(bad) -> None:
    with pytest.raises(ValueError):
        PolymarketReader(3, timeout_s=5, client=FakeClient(), list_repeat_guard_s=bad)


def test_guard_can_be_longer() -> None:
    assert PolymarketReader(3, timeout_s=5, client=FakeClient(), list_repeat_guard_s=90)._list_repeat_guard_s == 90
