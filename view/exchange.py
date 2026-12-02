# Adapted from Polymarket-5min-Crypto-Bot bot/exchange.py (copied 2026-12-02)
"""Read-only wrapper over the Polymarket US SDK (the only module that imports it).

Two strictly separate access paths:

1. :class:`PolymarketReader`: KEYLESS public REST on https://gateway.polymarket.us.
   Its SDK client is created without keys, so no REST call can ever be authenticated.
   Every call goes through one rate limiter (at most 1 request per 3 s; Cloudflare
   limits SDK traffic to ~5 requests per 10-15 s, measured 2026-11-20), has a TOTAL
   deadline (``timeout_s``; the SDK's own ``timeout`` is per httpx phase, not total),
   and is timed: limiter queue wait and request duration separately, one log line and
   one :class:`RestTiming` per request. An identical ``GET /v1/markets`` query is never
   sent twice within ``list_repeat_guard_s`` (>= 60 s; the exchange caches that list per
   exact URL): a repeat is refused with :class:`ListRepeatRefused` before anything is sent.
   - GET /v1/markets                       list markets (filtered by endDate range)
   - GET /v1/market/slug/{slug}            one market, with assetPriceTerms (price to beat)
   - GET /v1/asset-prices/history          per-second official rolling 60 s average
                                           (used once, to check the local clock)

2. :class:`MarketDataConnector`: the ONLY authenticated object. It can do exactly one
   thing: open the markets WebSocket and subscribe/unsubscribe MARKET DATA. The API
   key is revealed only inside :meth:`MarketDataConnector._handshake_headers`, which
   signs the handshake. Handshake errors are re-raised with every key, secret and
   signature scrubbed. There are no order, cancel, portfolio, account or private
   WebSocket methods anywhere in this module.

Everything returned is plain frozen dataclasses or dicts of strings/ints, so no SDK
type leaks into the rest of the code and no price ever becomes a float.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx                      # only for its exception types (a safety net; the SDK wraps them)
import websockets
from websockets.exceptions import InvalidStatus
from polymarket_us import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncPolymarketUS,
    NotFoundError,
    PolymarketUSError,
    RateLimitError,
)
from polymarket_us.auth import create_auth_headers

from view.timeutil import iso_to_ms, ms_to_iso

if TYPE_CHECKING:
    from view.credentials import ApiCredentials

log = logging.getLogger("view.exchange")

UP_DOWN = "ASSET_PRICE_MARKET_TYPE_UP_DOWN"
CLOUDFLARE_1015 = "error code: 1015"    # body of Cloudflare's rate-limit page
MAX_ERROR_TEXT = 200                    # error pages can be long HTML; keep messages short

# Limiter lanes, in service order (see PriorityLimiter).
LIVE, NORMAL = "live", "normal"
LANES = (LIVE, NORMAL)

# Path templates (throttle keys for timing events; never contain query strings).
EP_MARKETS = "/v1/markets"
EP_MARKET = "/v1/market/slug/{slug}"
EP_INDEX = "/v1/asset-prices/history"
PAGE_LIMIT = 100
MAX_PAGES = 30          # 3,000 markets: far above the ~600 listed 5m/15m/1h/1d windows
MAX_INDEX_ASSETS = 10   # Asset Prices API limit per request
LIST_REPEAT_GUARD_MIN_S = 60.0   # CLAUDE.md hard rule 4


# ------------------------------------------------------------------------- errors


class ExchangeError(Exception):
    """A failed exchange request. ``kind`` is one of: not_found, rate_limited,
    timeout, connection, http, sdk, parse."""

    def __init__(self, kind: str, message: str, status: int | None = None) -> None:
        super().__init__(f"{kind}: {message}" + (f" (HTTP {status})" if status else ""))
        self.kind = kind
        self.status = status


class HandshakeRejected(ExchangeError):
    """The markets WebSocket handshake got an HTTP status instead of an upgrade. Carries
    only the status and whether it is an authentication rejection (see
    :func:`is_auth_rejection`); never the response body or headers."""

    def __init__(self, message: str, status: int, auth_rejected: bool) -> None:
        super().__init__("ws_handshake", message, status)
        self.auth_rejected = auth_rejected


AUTH_BODY_MAX_BYTES = 2048


def is_auth_rejection(status: int, body: bytes | None) -> bool:
    """True only when the exchange itself rejected our key. When unsure, False (keep
    retrying): giving up means exit 2 and no automatic restart.

    401 always counts. A 403 counts only with the exchange's own short JSON error: a 403
    from Cloudflare (HTML, any ``error code:``, a mention of cloudflare) or with an empty
    or non-JSON body never counts. Nothing else counts."""
    if status == 401:
        return True
    if status != 403 or not body or len(body) > AUTH_BODY_MAX_BYTES:
        return False
    text = body.decode("utf-8", errors="replace").strip()
    low = text.lower()
    if not text or "<" in text or "error code:" in low or "cloudflare" in low:
        return False
    try:
        return isinstance(json.loads(text), dict)
    except ValueError:
        return False


class NotAvailable(ExchangeError):
    """HTTP 404: the market does not exist (yet)."""


class ListRepeatRefused(ExchangeError):
    """An identical ``GET /v1/markets`` query was sent less than the guard ago. Nothing
    was sent and no limiter slot was used. ``retry_after_s``: when it may be sent."""

    def __init__(self, message: str, retry_after_s: float) -> None:
        super().__init__("repeat_refused", message)
        self.retry_after_s = retry_after_s


@dataclass(frozen=True)
class RestTiming:
    """One keyless REST request, measured on a monotonic clock.

    ``queue_wait_ms``: time waiting for the limiter. ``duration_ms``: send to response
    or error. ``status``: ``"2xx"`` on success (the SDK returns only the body), the HTTP
    status on a status error, None otherwise. ``error``: exception class, or None.
    ``kind``: the :class:`ExchangeError` kind, or None on success.
    """

    path: str                  # no query string, no headers
    endpoint: str              # path template, e.g. /v1/market/slug/{slug}
    slug: str | None
    status: str | None
    error: str | None
    kind: str | None
    queue_wait_ms: int
    duration_ms: int
    attempt: int
    lane: str                  # limiter lane: live / normal

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def rate_limited(self) -> bool:
        return self.kind == "rate_limited"


def _short(text: str) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= MAX_ERROR_TEXT else text[:MAX_ERROR_TEXT] + "..."


def _is_cloudflare_1015(exc: APIStatusError) -> bool:
    """Only the Cloudflare page body counts, not any text that happens to contain 1015."""
    texts: list[str] = []
    with contextlib.suppress(Exception):
        texts.append(exc.response.text)
    if isinstance(exc.body, str):
        texts.append(exc.body)
    return any(CLOUDFLARE_1015 in t for t in texts)


def map_error(path: str, exc: BaseException, timeout_s: float) -> ExchangeError | None:
    """Map an SDK / transport / deadline exception to :class:`ExchangeError`; None if unknown.

    Every timeout (our deadline, the SDK's APITimeoutError, a raw httpx timeout) is
    kind ``timeout``. ``rate_limited`` is HTTP 429, or a status error whose body is
    Cloudflare's ``error code: 1015`` page.
    """
    if isinstance(exc, NotFoundError):
        return NotAvailable("not_found", _short(exc.message), 404)
    if isinstance(exc, RateLimitError):
        return ExchangeError("rate_limited", f"{path}: {_short(exc.message)}", 429)
    if isinstance(exc, APITimeoutError):
        return ExchangeError("timeout", path)
    if isinstance(exc, APIConnectionError):
        return ExchangeError("connection", f"{path}: {_short(exc.message)}")
    if isinstance(exc, APIStatusError):
        kind = "rate_limited" if _is_cloudflare_1015(exc) else "http"
        return ExchangeError(kind, f"{path}: {_short(exc.message)}", exc.status_code)
    if isinstance(exc, PolymarketUSError):
        return ExchangeError("sdk", f"{path}: {type(exc).__name__}")
    if isinstance(exc, TimeoutError):                     # our total deadline (asyncio.wait_for)
        return ExchangeError("timeout", f"{path}: no response within {timeout_s:g}s")
    if isinstance(exc, httpx.TimeoutException):
        return ExchangeError("timeout", path)
    if isinstance(exc, httpx.TransportError):
        return ExchangeError("connection", f"{path}: {type(exc).__name__}")
    return None


# ---------------------------------------------------------------- data classes


@dataclass(frozen=True)
class MarketInfo:
    """Typed terms of one Up/Down market, as published (strings, not floats)."""

    slug: str
    market_id: str
    asset_symbol: str          # assetPriceTerms.asset.symbol, e.g. "btc"
    index_symbol: str          # e.g. "BRTI"
    horizon: str               # e.g. "5m"
    window_start_ms: int
    window_end_ms: int
    price_decimals: int
    price_to_beat: str | None  # raw Amount.value, or None until stamped
    settlement_price: str | None
    status: str                # e.g. MARKET_STATUS_OPEN
    fee_coefficient: str | None


@dataclass(frozen=True)
class BookTop:
    """Top of the single (Up) book. Sizes and prices are exchange strings.

    ``book_ts_ms`` (exchange ``transactTime``) is when the book last CHANGED, not when
    the response was produced: it was 6.7 s older than ``recv_ms`` on a quiet book in a
    live check (2026-11-20). Judge freshness by ``recv_ms``.
    """

    slug: str
    state: str | None
    best_bid: str | None
    best_bid_sz: str | None
    best_ask: str | None
    best_ask_sz: str | None
    book_ts_ms: int | None     # exchange transactTime
    recv_ms: int


@dataclass(frozen=True)
class Candle:
    """One 1-second Asset Prices candle. ``close`` is the official rolling 60 s average."""

    price_asset: str           # e.g. "crypto:btc"
    ts_ms: int
    close: str
    tick_count: int


# ------------------------------------------------------------------ rate limiter


class PriorityLimiter:
    """At most one request every ``interval_s``, shared by two lanes, FIFO within each:

    - ``live``: the price to beat of the window that just opened;
    - ``normal``: discovery and the startup clock check.

    Live goes before normal, except that a normal request waiting at least
    ``normal_max_wait_s`` goes first (anti-starvation, so steady live polling cannot
    stall discovery). Starved slots alternate with live: after a slot was given to a
    normal request BECAUSE it was starved, the next slot goes to live if a live request
    is waiting. So a normal request waits at most ``normal_max_wait_s`` + one slot, and
    live is delayed by at most one slot per starved normal (e.g. after a rate-limit
    pause, when every normal request queued during the pause has aged: N, L, N, L, ...).

    :meth:`penalize` pushes the next slot out for EVERY lane (a rate limit applies to
    the whole client). One dispatcher hands out the slots: no polling loop, no
    floating-point spin; cancelled waiters are skipped.
    """

    def __init__(self, interval_s: float, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Any] = asyncio.sleep, normal_max_wait_s: float | None = None) -> None:
        if interval_s <= 0:
            raise ValueError("interval_s must be > 0")
        if normal_max_wait_s is not None and not normal_max_wait_s > 0:
            raise ValueError("normal_max_wait_s must be > 0")
        self.interval_s = float(interval_s)
        self.normal_max_wait_s = normal_max_wait_s
        self._clock = clock
        self._sleep = sleep
        self._next_at = clock()              # earliest time the next request may start
        self._lanes: dict[str, collections.deque[tuple[float, asyncio.Future]]] = {
            lane: collections.deque() for lane in LANES}
        self._dispatcher: asyncio.Task | None = None
        self.acquired = 0
        self.acquired_by_lane: dict[str, int] = dict.fromkeys(LANES, 0)
        self.penalties = 0
        self._live_owed = False              # last slot went to a starved normal request

    async def acquire(self, lane: str = NORMAL) -> None:
        if lane not in LANES:
            raise ValueError(f"unknown lane {lane!r}; expected one of {LANES}")
        fut = asyncio.get_running_loop().create_future()
        self._lanes[lane].append((self._clock(), fut))
        if self._dispatcher is None or self._dispatcher.done():
            self._dispatcher = asyncio.create_task(self._dispatch())
        await fut                            # cancelling the caller cancels fut; it is then skipped

    def penalize(self, seconds: float) -> None:
        """No request in any lane starts before ``now + seconds`` (e.g. after a 429 / 1015)."""
        if seconds > 0:
            self._next_at = max(self._next_at, self._clock() + seconds)
            self.penalties += 1

    def waiting(self, lane: str) -> int:
        return sum(1 for _, f in self._lanes[lane] if not f.done())

    def _next_lane(self) -> tuple[str, bool] | None:
        """(lane to serve next, whether that is a starved-normal slot); None if nobody waits.
        Pure apart from dropping cancelled waiters, so it can be called to peek."""
        for q in self._lanes.values():
            while q and q[0][1].done():      # drop cancelled waiters at the head
                q.popleft()
        live, normal = (self._lanes[lane] for lane in LANES)
        if live and self._live_owed:
            return LIVE, False               # alternate: live gets the slot after a starved normal
        if normal and self.normal_max_wait_s is not None \
                and self._clock() - normal[0][0] >= self.normal_max_wait_s - 1e-9:
            return NORMAL, True              # starved normal request goes before live
        if live:
            return LIVE, False
        if normal:
            return NORMAL, False
        return None

    async def _dispatch(self) -> None:
        while self._next_lane() is not None:
            # Re-checked after every sleep: a penalty may have moved _next_at meanwhile.
            while (wait := self._next_at - self._clock()) > 1e-9:
                await self._sleep(wait)
            choice = self._next_lane()       # chosen after sleeping: newer live waiters win
            if choice is None:               # every waiter was cancelled while we slept
                return
            lane, starved = choice
            self._live_owed = starved
            _, fut = self._lanes[lane].popleft()
            fut.set_result(None)
            self.acquired += 1
            self.acquired_by_lane[lane] += 1
            self._next_at = max(self._clock(), self._next_at) + self.interval_s


# ----------------------------------------------------------------------- parsing


def _amount(obj: Any, where: str) -> str | None:
    """Extract Amount.value (a decimal string); None when the Amount is null."""
    if obj is None:
        return None
    if not isinstance(obj, Mapping) or not isinstance(obj.get("value"), str):
        raise ExchangeError("parse", f"{where}: expected an Amount with a string value, got {obj!r}")
    if obj.get("currency", "USD") != "USD":
        raise ExchangeError("parse", f"{where}: unexpected currency {obj.get('currency')!r}")
    return obj["value"]


def _number_str(value: Any) -> str | None:
    """JSON numbers arrive as float/int from the SDK; keep their shortest exact text."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ExchangeError("parse", f"expected a number, got {value!r}")
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return value
    raise ExchangeError("parse", f"expected a number, got {value!r}")


def parse_market(market: Mapping[str, Any]) -> MarketInfo | None:
    """Parse one market object. Returns None if it is not an asset-price Up/Down market."""
    terms = market.get("assetPriceTerms")
    if not isinstance(terms, Mapping) or terms.get("marketType") != UP_DOWN:
        return None
    slug = market.get("slug")
    try:
        asset = terms["asset"]["symbol"]
        start = iso_to_ms(terms["windowStart"])
        end = iso_to_ms(terms["windowEnd"])
        decimals = terms["priceDecimals"]
    except (KeyError, TypeError, ValueError) as exc:
        raise ExchangeError("parse", f"{slug}: incomplete assetPriceTerms ({exc})") from exc
    if not isinstance(slug, str) or not slug:
        raise ExchangeError("parse", "market without a slug")
    if isinstance(decimals, bool) or not isinstance(decimals, int):
        raise ExchangeError("parse", f"{slug}: priceDecimals is not an int: {decimals!r}")
    return MarketInfo(
        slug=slug,
        market_id=str(market.get("id", "")),
        asset_symbol=str(asset),
        index_symbol=str(terms.get("indexSymbol") or ""),
        horizon=str(terms.get("horizon") or ""),
        window_start_ms=start,
        window_end_ms=end,
        price_decimals=decimals,
        price_to_beat=_amount(terms.get("priceToBeat"), f"{slug}.priceToBeat"),
        settlement_price=_amount(terms.get("settlementPrice"), f"{slug}.settlementPrice"),
        status=str(market.get("status") or ""),
        fee_coefficient=_number_str(market.get("feeCoefficient")),
    )


def _level(levels: Any, where: str) -> tuple[str | None, str | None]:
    if not levels:
        return None, None
    top = levels[0]
    qty = top.get("qty") if isinstance(top, Mapping) else None
    if not isinstance(qty, str):
        raise ExchangeError("parse", f"{where}: level without a string qty: {top!r}")
    return _amount(top.get("px"), where), qty


def parse_book(response: Mapping[str, Any], recv_ms: int) -> BookTop:
    """Parse GET /book. Levels are sorted best first: highest bid, lowest offer."""
    md = response.get("marketData")
    if not isinstance(md, Mapping):
        raise ExchangeError("parse", "book response without marketData")
    slug = str(md.get("marketSlug") or "")
    bid, bid_sz = _level(md.get("bids"), f"{slug}.bids[0]")
    ask, ask_sz = _level(md.get("offers"), f"{slug}.offers[0]")
    ts = md.get("transactTime")
    try:
        book_ts = iso_to_ms(ts) if ts else None
    except ValueError as exc:
        raise ExchangeError("parse", f"{slug}: bad transactTime {ts!r}") from exc
    return BookTop(
        slug=slug,
        state=md.get("state"),
        best_bid=bid,
        best_bid_sz=bid_sz,
        best_ask=ask,
        best_ask_sz=ask_sz,
        book_ts_ms=book_ts,
        recv_ms=recv_ms,
    )


def parse_candles(response: Mapping[str, Any]) -> list[Candle]:
    """Parse GET /v1/asset-prices/history. Series are matched by asset, never by position."""
    out: list[Candle] = []
    for series in response.get("series") or []:
        asset = series.get("asset") or {}
        cls, sym = asset.get("assetClass"), asset.get("symbol")
        if cls != "ASSET_CLASS_CRYPTO" or not sym:
            continue
        key = f"crypto:{sym}"
        for c in series.get("candles") or []:
            close, ts, ticks = c.get("close"), c.get("timestamp"), c.get("tickCount")
            if not isinstance(close, str) or isinstance(ts, bool) or not isinstance(ts, int):
                raise ExchangeError("parse", f"{key}: malformed candle {c!r}")
            out.append(Candle(key, ts * 1000, close, int(ticks or 0)))
    return out


def _iso_seconds(ms: int) -> str:
    """``2026-11-20T21:25:00Z`` (the list filters take whole-second ISO-8601)."""
    return ms_to_iso(ms)[:19] + "Z"


# ----------------------------------------------------------------------- reader


class PolymarketReader:
    """Read-only, KEYLESS access to the public Polymarket US API.

    Never receives credentials: the SDK client below is built without key_id or
    secret_key, so the SDK cannot sign (and the API cannot authenticate) any request.
    """

    def __init__(self, min_interval_s: float, *, timeout_s: float, client: Any | None = None,
                 limiter: Any | None = None, clock: Callable[[], float] = time.monotonic,
                 on_request: Callable[[RestTiming], None] | None = None,
                 normal_max_wait_s: float | None = None, rate_limit_pause_s: float | None = None,
                 list_repeat_guard_s: float = LIST_REPEAT_GUARD_MIN_S) -> None:
        # timeout_s has no default on purpose: config.yaml (rest.timeout_s) is its only source.
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not timeout_s > 0:
            raise ValueError("timeout_s must be a number > 0")
        self._timeout_s = float(timeout_s)
        # max_retries=0: an SDK retry would bypass our limiter's spacing. Callers
        # decide whether and when to try again. The SDK's timeout is per httpx phase;
        # _get adds the total deadline on top.
        self._client = client if client is not None else AsyncPolymarketUS(timeout=self._timeout_s, max_retries=0)
        self._clock = clock                     # monotonic: durations only, never stored as timestamps
        # ONE limiter for every call, two lanes (live / normal; see PriorityLimiter).
        self._limiter = limiter if limiter is not None else PriorityLimiter(
            min_interval_s, clock=clock, normal_max_wait_s=normal_max_wait_s)
        # After a 429 / 1015 the whole limiter (every lane) pauses this long; None = no pause.
        self._rate_limit_pause_s = rate_limit_pause_s
        self._on_request = on_request
        if isinstance(list_repeat_guard_s, bool) or not isinstance(list_repeat_guard_s, (int, float)) \
                or list_repeat_guard_s < LIST_REPEAT_GUARD_MIN_S:
            raise ValueError(f"list_repeat_guard_s must be a number >= {LIST_REPEAT_GUARD_MIN_S:g}")
        self._list_repeat_guard_s = float(list_repeat_guard_s)
        self._list_sent: dict[str, float] = {}  # canonical list query -> monotonic time it was (last) claimed

    @property
    def requests_made(self) -> int:
        return self._limiter.acquired

    @property
    def rate_limit_pause_s(self) -> float | None:
        """How long every lane pauses after a 429 / 1015 (None or 0: no pause)."""
        return self._rate_limit_pause_s

    def _pause_after_rate_limit(self) -> None:
        penalize = getattr(self._limiter, "penalize", None)
        if self._rate_limit_pause_s and penalize is not None:
            penalize(self._rate_limit_pause_s)
            log.warning("rate limited: every REST lane paused for %gs", self._rate_limit_pause_s)

    def _report(self, t: RestTiming) -> None:
        log.info("rest GET %s status=%s error=%s queue_wait_ms=%d duration_ms=%d attempt=%d lane=%s",
                 t.path, t.status or "-", t.error or "-", t.queue_wait_ms, t.duration_ms, t.attempt, t.lane)
        if self._on_request is not None:
            try:
                self._on_request(t)
            except Exception:                       # an observer bug must never break a request
                log.exception("rest observer failed for %s", t.path)

    @staticmethod
    def _list_key(query: Mapping[str, Any]) -> str:
        """The query as the exchange's cache sees it (order-independent, lists kept in order)."""
        return json.dumps(sorted((k, v) for k, v in query.items()), separators=(",", ":"), default=str)

    def _claim_list_query(self, query: Mapping[str, Any]) -> None:
        """Refuse an identical list query within the guard; otherwise claim it NOW (before
        the limiter wait), so two identical requests queued together cannot both go out.
        A claim is kept even if the request then fails: a failed send is still a send."""
        key = self._list_key(query)
        now = self._clock()
        last = self._list_sent.get(key)
        if last is not None and now - last < self._list_repeat_guard_s:
            wait = self._list_repeat_guard_s - (now - last)
            raise ListRepeatRefused(f"{EP_MARKETS}: identical query sent {now - last:.1f}s ago; "
                                    f"allowed again in {wait:.1f}s", wait)
        self._list_sent[key] = now
        for k in [k for k, t in self._list_sent.items() if now - t >= self._list_repeat_guard_s]:
            del self._list_sent[k]                 # forget expired claims (keeps the dict small)

    def list_retry_after_s(self, end_min_ms: int, end_max_ms: int) -> float:
        """Seconds until :meth:`list_updown` for this range may be sent (0 if now)."""
        last = self._list_sent.get(self._list_key(self._updown_query(end_min_ms, end_max_ms, 0)))
        return 0.0 if last is None else max(0.0, self._list_repeat_guard_s - (self._clock() - last))

    async def __aenter__(self) -> PolymarketReader:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        close = getattr(self._client, "close", None)
        if close is not None:
            await close()

    async def _get(self, path: str, query: dict[str, Any] | Callable[[], dict[str, Any] | None] | None = None,
                   *, lane: str = NORMAL, endpoint: str | None = None, slug: str | None = None,
                   attempt: int = 1) -> Any:
        """One request: limiter wait, then the SDK call under a TOTAL deadline. Timed
        on the monotonic clock (queue wait and duration separately) and reported once,
        success or failure. A cancelled caller (shutdown) is not reported.

        ``query`` may be a function: it is called AFTER the limiter grants the slot, so
        a time range can be worked out at send time. If it returns None nothing is sent
        (the slot is used up anyway, which only makes spacing more conservative) and
        None is returned."""
        if lane not in LANES:
            raise ValueError(f"unknown lane {lane!r}; expected one of {LANES}")
        t0 = self._clock()
        await self._limiter.acquire(lane)
        t1 = self._clock()
        if callable(query):
            query = query()
            if query is None:
                log.info("rest GET %s skipped at send time: nothing to fetch (lane=%s)", path, lane)
                return None

        def timing(t2: float, status: str | None, error: str | None, kind: str | None) -> RestTiming:
            return RestTiming(path=path, endpoint=endpoint or path, slug=slug, status=status, error=error,
                              kind=kind, queue_wait_ms=round((t1 - t0) * 1000), duration_ms=round((t2 - t1) * 1000),
                              attempt=attempt, lane=lane)

        try:
            result = await asyncio.wait_for(self._client.get(path, query=query), self._timeout_s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            t2 = self._clock()
            mapped = map_error(path, exc, self._timeout_s)
            if mapped is not None and mapped.kind == "rate_limited":
                self._pause_after_rate_limit()
            status = str(mapped.status) if mapped is not None and mapped.status else None
            self._report(timing(t2, status, type(exc).__name__, mapped.kind if mapped is not None else None))
            if mapped is None:
                raise                                # not an exchange error: a bug, surface it as is
            raise mapped from None                   # no chained SDK exception (it carries the request)
        self._report(timing(self._clock(), "2xx", None, None))
        return result

    @staticmethod
    def _updown_query(end_min_ms: int, end_max_ms: int, page: int) -> dict[str, Any]:
        return {
            "categories": ["crypto"],
            "endDateMin": _iso_seconds(end_min_ms),
            "endDateMax": _iso_seconds(end_max_ms),
            "limit": PAGE_LIMIT,
            "offset": page * PAGE_LIMIT,
        }

    async def list_updown(self, end_min_ms: int, end_max_ms: int, *, lane: str = NORMAL,
                          attempt: int = 1) -> list[MarketInfo]:
        """All asset-price Up/Down markets whose instrument ``endDate`` is in the range.

        ``endDate`` is the instrument expiry, set 30 minutes after the settlement
        instant (Crypto FAQs), so window close T maps to endDate T + 30 min. Pre-open
        (status CLOSED) future windows are included; already resolved ones are not.
        Bounds are whole seconds, inclusive. ``attempt`` is only recorded in the timing;
        this method never retries by itself. Raises :class:`ListRepeatRefused` (nothing
        sent) if the same query went out less than ``list_repeat_guard_s`` ago.
        """
        found: list[MarketInfo] = []
        for page in range(MAX_PAGES):
            query = self._updown_query(end_min_ms, end_max_ms, page)
            self._claim_list_query(query)            # raises ListRepeatRefused: nothing sent
            resp = await self._get(EP_MARKETS, query, lane=lane, attempt=attempt)
            markets = resp.get("markets") if isinstance(resp, Mapping) else None
            if not isinstance(markets, list):
                raise ExchangeError("parse", "markets list response without 'markets'")
            for m in markets:
                info = parse_market(m)
                if info is not None:
                    found.append(info)
            if len(markets) < PAGE_LIMIT:
                return found
        raise ExchangeError("parse", f"more than {MAX_PAGES} pages of markets; narrow the range")

    async def get_market(self, slug: str, *, lane: str = NORMAL) -> MarketInfo | None:
        """One market by slug, or None if it is not an asset-price Up/Down market."""
        resp = await self._get(f"/v1/market/slug/{slug}", lane=lane, endpoint=EP_MARKET, slug=slug)
        market = resp.get("market") if isinstance(resp, Mapping) else None
        if not isinstance(market, Mapping):
            raise ExchangeError("parse", f"{slug}: response without 'market'")
        return parse_market(market)

    async def get_index_history(self, price_assets: Iterable[str], from_s: int = 0, to_s: int = 0, *,
                                lane: str = NORMAL,
                                range_at_send: Callable[[], tuple[int, int]] | None = None) -> list[Candle]:
        """1-second candles for up to 10 assets. ``to_s=0`` means now.

        ``range_at_send``: instead of ``from_s``/``to_s``, a function returning
        ``(from_s, to_s)``, called when the limiter grants the slot (not when the request
        is queued). If it gives ``from_s > to_s`` there is nothing to fetch: no request
        is sent and ``[]`` is returned. Every request logs the range sent and what came back.
        """
        assets = list(price_assets)
        if not 1 <= len(assets) <= MAX_INDEX_ASSETS:
            raise ValueError(f"between 1 and {MAX_INDEX_ASSETS} assets per request")
        sent: list[tuple[int, int]] = []

        def query() -> dict[str, Any] | None:
            f, t = (from_s, to_s) if range_at_send is None else range_at_send()
            f, t = int(f), int(t)
            if t != 0 and f > t:
                return None
            sent.append((f, t))
            return {"assets": assets, "from": f, "to": t, "bucket": "ASSET_PRICE_BUCKET_1S"}

        resp = await self._get(EP_INDEX, query, lane=lane)
        if resp is None:
            return []
        candles = parse_candles(resp)
        f, t = sent[0]
        first = min((c.ts_ms for c in candles), default=None)
        last = max((c.ts_ms for c in candles), default=None)
        log.info("index GET from=%d (%s) to=%s candles=%d first=%s last=%s lane=%s",
                 f, ms_to_iso(f * 1000), "0 (now)" if t == 0 else f"{t} ({ms_to_iso(t * 1000)})", len(candles),
                 "-" if first is None else ms_to_iso(first), "-" if last is None else ms_to_iso(last), lane)
        return candles


# ------------------------------------------- authenticated market data (WebSocket)

MARKETS_WS_URL = "wss://api.polymarket.us/v1/ws/markets"
MARKETS_WS_PATH = "/v1/ws/markets"
MARKET_DATA = "SUBSCRIPTION_TYPE_MARKET_DATA"
MAX_SLUGS_PER_SUBSCRIPTION = 100   # Markets WebSocket docs
# Belt and braces: any "X-PM-...: value" text is masked even if its value is unknown.
_AUTH_HEADER_RE = re.compile(r"(?i)(x-pm-(?:access-key|signature|timestamp)['\"]?\s*[:=,]\s*['\"]?)([^\s'\",}]+)")


class MarketDataSession:
    """An open markets WebSocket. Market-data subscriptions only."""

    def __init__(self, ws: Any) -> None:
        self._ws = ws

    async def subscribe_market_data(self, request_id: str, slugs: Iterable[str]) -> None:
        slugs = list(slugs)
        if not 1 <= len(slugs) <= MAX_SLUGS_PER_SUBSCRIPTION:
            raise ValueError(f"between 1 and {MAX_SLUGS_PER_SUBSCRIPTION} slugs per subscription")
        await self._ws.send(json.dumps({"subscribe": {
            "requestId": request_id, "subscriptionType": MARKET_DATA, "marketSlugs": slugs}}))

    async def unsubscribe_market_data(self, request_id: str) -> None:
        await self._ws.send(json.dumps({"unsubscribe": {"requestId": request_id}}))

    async def recv(self) -> Any:
        """Next message, parsed (numbers as Decimal, never float)."""
        return json.loads(await self._ws.recv(), parse_float=Decimal)


class MarketDataConnector:
    """The ONLY object that holds API credentials. It can only open the markets
    WebSocket for market data; it has no REST client and no trading methods."""

    def __init__(self, credentials: ApiCredentials, *, url: str = MARKETS_WS_URL,
                 connect: Callable[..., Any] = websockets.connect) -> None:
        self.__credentials = credentials          # name-mangled: not part of the interface
        self._url = url
        self._connect = connect
        self._recent_signatures: list[str] = []

    def _handshake_headers(self) -> dict[str, str]:
        """The one place the key and secret are revealed: to sign the handshake."""
        c = self.__credentials
        headers = create_auth_headers(c.key_id.reveal(), c.secret_key.reveal(), "GET", MARKETS_WS_PATH)
        self._recent_signatures = (self._recent_signatures + [headers["X-PM-Signature"]])[-8:]
        return headers

    def redact(self, text: str) -> str:
        """Mask the key id, the secret, recent signatures and any X-PM-* header value."""
        c = self.__credentials
        text = c.secret_key.scrub(c.key_id.scrub(text))
        for sig in self._recent_signatures:
            text = text.replace(sig, "***")
        return _AUTH_HEADER_RE.sub(r"\1***", text)

    @contextlib.asynccontextmanager
    async def connect(self, **ws_kwargs: Any) -> AsyncIterator[MarketDataSession]:
        """Open the authenticated markets WebSocket. Any handshake failure is raised as
        ``ExchangeError("ws_handshake")`` with secrets scrubbed and no chained exception
        (``from None``), so tracebacks cannot carry headers or signatures."""
        try:
            ws = await self._connect(self._url, additional_headers=self._handshake_headers(), **ws_kwargs)
        except asyncio.CancelledError:
            raise
        except InvalidStatus as exc:                     # an HTTP answer: keep the status, never the body
            status = int(exc.response.status_code)
            raise HandshakeRejected(self.redact(f"{type(exc).__name__}: {exc}"), status,
                                    is_auth_rejection(status, exc.response.body)) from None
        except Exception as exc:
            raise ExchangeError("ws_handshake", self.redact(f"{type(exc).__name__}: {exc}")) from None
        try:
            yield MarketDataSession(ws)
        finally:
            with contextlib.suppress(Exception):
                await ws.close()
