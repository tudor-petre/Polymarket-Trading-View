# Adapted from Polymarket-5min-Crypto-Bot bot/feeds.py (copied 2026-12-02)
"""Spot price feeds from public WebSockets of CF Benchmarks constituent venues.

Venues (constituents of all four RTIs, all four USD pairs, no auth), formats
verified against live connections on 2026-11-20:

- Coinbase  ``level2_batch`` + ``heartbeat``: snapshot, then ``l2update`` changes;
  we keep a local book. (The ``ticker`` channel only updates on trades, with gaps of
  up to 6 s on ETH/SOL/XRP, so it cannot give a per-second best bid/ask.)
- Kraken v2 ``ticker`` with ``event_trigger: bbo``: pushed on every best bid/ask
  change; prices are JSON numbers, parsed straight to Decimal. Symbols ``BTC/USD``
  (``XBT/USD`` is rejected by v2).
- Bitstamp ``order_book_<pair>``: a top-100 book on every change.

All three push on change, so a quiet price is an UNCHANGED price, not a stale one.
Freshness therefore means: the venue's connection has sent any message (heartbeats
included) within ``spot.stale_s``, and the asset itself has had a quote within
``spot.quiet_s`` (catches one dead subscription on a live connection).
Anything else is reported as NULL, never as the last known price.

Each venue runs in its own task with a watchdog and reconnects with exponential
backoff and full jitter. Two planned reconnects guard against a silently wrong book:
- Coinbase is reconnected every ``coinbase_resync_s`` for a fresh snapshot, because
  level2_batch carries no sequence numbers and a lost update would go unnoticed.
- Any venue whose mid differs from BOTH other fresh venues by more than
  ``divergence_bp`` for ``divergence_s`` is logged (``venue_divergence``) and reconnected. Every connect, disconnect and stale/fresh transition is
reported through the event sink (a console log line). Stop by cancelling the task.

The median of the fresh venue mids is a PROXY for the settlement index (the CF
Benchmarks RTI), never the settlement value itself (market-rules.md section 3).
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import statistics
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

import websockets
from websockets.exceptions import WebSocketException

from view.config import Config
from view.timeutil import iso_to_ms, now_ms

log = logging.getLogger(__name__)

# (kind, source, asset, detail) -> one console log line
EventSink = Callable[[str, str, "str | None", str], None]


class FeedProtocolError(Exception):
    """The venue's data can no longer be trusted on this connection: reconnect."""


@dataclass(frozen=True)
class Quote:
    bid: Decimal
    ask: Decimal
    venue_ts_ms: int | None
    recv_ms: int


@dataclass(frozen=True)
class Notice:
    kind: str
    asset: str | None
    detail: str


@dataclass
class HandleResult:
    quotes: list[tuple[str, Quote]] = field(default_factory=list)
    notices: list[Notice] = field(default_factory=list)


@dataclass(frozen=True)
class SpotSample:
    """One venue/asset sample. All price fields None when not fresh."""

    venue: str
    asset: str
    bid: str | None
    ask: str | None
    mid: str | None
    venue_ts_ms: int | None
    recv_ms: int | None

    @property
    def fresh(self) -> bool:
        return self.mid is not None


# ------------------------------------------------------------------------ helpers


def _dec(value: Any, where: str) -> Decimal:
    """Price/size from a feed: str or Decimal (Kraken numbers parsed as Decimal). Never float."""
    if isinstance(value, bool) or not isinstance(value, (str, Decimal)):
        raise FeedProtocolError(f"{where}: expected a decimal, got {value!r}")
    try:
        d = Decimal(value)
    except InvalidOperation as exc:
        raise FeedProtocolError(f"{where}: not a number: {value!r}") from exc
    if not d.is_finite() or d < 0:
        raise FeedProtocolError(f"{where}: invalid number {value!r}")
    return d


def _text(d: Decimal | None) -> str | None:
    return None if d is None else format(d, "f")


def backoff_delay(attempt: int, base_s: float, cap_s: float, rng: random.Random) -> float:
    """Full-jitter exponential backoff: uniform in [0, min(cap, base * 2^attempt)]."""
    return rng.uniform(0.0, min(cap_s, base_s * (2 ** min(attempt, 30))))


def composite(mids: Iterable[Decimal]) -> Decimal | None:
    """Median of the fresh venue mids (2 venues -> their mean, 1 -> itself, 0 -> None)."""
    values = list(mids)
    return statistics.median(values) if values else None


# ------------------------------------------------------------------------ venues


class Venue:
    """One exchange: its URL, subscribe messages and a parser for its messages."""

    name = ""
    url = ""

    def __init__(self, symbols: Mapping[str, str]) -> None:
        """``symbols`` maps our asset name (``BTC``) to the venue's symbol."""
        self.symbols = dict(symbols)
        self.assets_by_symbol = {s: a for a, s in self.symbols.items()}

    def subscribe_messages(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    def reset(self) -> None:
        """Called on every (re)connect, before subscribing."""

    def handle(self, msg: Any, recv_ms: int) -> HandleResult:
        raise NotImplementedError


class CoinbaseBook:
    """Local level-2 book for one product (prices as Decimal keys).

    The best bid/ask are cached; a full scan happens only when the best level
    itself is removed (BTC snapshots hold ~35k levels).
    """

    def __init__(self) -> None:
        self.bids: dict[Decimal, Decimal] = {}
        self.asks: dict[Decimal, Decimal] = {}
        self.ready = False
        self._best_bid: Decimal | None = None
        self._best_ask: Decimal | None = None

    def snapshot(self, bids: list, asks: list) -> None:
        self.bids, self.asks = {}, {}
        self._best_bid = self._best_ask = None
        for side, levels in ((self.bids, bids), (self.asks, asks)):
            for px, sz in levels:
                size = _dec(sz, "snapshot size")
                if size > 0:
                    side[_dec(px, "snapshot price")] = size
        self.ready = True

    def apply(self, changes: list) -> None:
        if not self.ready:
            raise FeedProtocolError("l2update before snapshot")
        for change in changes:
            if not isinstance(change, list) or len(change) != 3:
                raise FeedProtocolError(f"malformed l2update change {change!r}")
            side_name, px, sz = change
            price, size = _dec(px, "l2update price"), _dec(sz, "l2update size")
            if side_name == "buy":
                if size == 0:
                    self.bids.pop(price, None)
                    if price == self._best_bid:
                        self._best_bid = None
                else:
                    self.bids[price] = size
                    if self._best_bid is not None and price > self._best_bid:
                        self._best_bid = price
            elif side_name == "sell":
                if size == 0:
                    self.asks.pop(price, None)
                    if price == self._best_ask:
                        self._best_ask = None
                else:
                    self.asks[price] = size
                    if self._best_ask is not None and price < self._best_ask:
                        self._best_ask = price
            else:
                raise FeedProtocolError(f"unknown l2update side {side_name!r}")

    def top(self) -> tuple[Decimal, Decimal] | None:
        if not (self.ready and self.bids and self.asks):
            return None
        if self._best_bid is None:
            self._best_bid = max(self.bids)
        if self._best_ask is None:
            self._best_ask = min(self.asks)
        bid, ask = self._best_bid, self._best_ask
        if bid >= ask:
            raise FeedProtocolError(f"crossed local book: bid {bid} >= ask {ask}")
        return bid, ask


class CoinbaseVenue(Venue):
    name = "coinbase"
    url = "wss://ws-feed.exchange.coinbase.com"

    def __init__(self, symbols: Mapping[str, str]) -> None:
        super().__init__(symbols)
        self.books: dict[str, CoinbaseBook] = {}

    def reset(self) -> None:
        self.books = {s: CoinbaseBook() for s in self.symbols.values()}

    def subscribe_messages(self) -> list[dict[str, Any]]:
        # Coinbase disconnects clients that do not subscribe within 5 s of connecting.
        return [{"type": "subscribe", "product_ids": list(self.symbols.values()),
                 "channels": ["level2_batch", "heartbeat"]}]

    def handle(self, msg: Any, recv_ms: int) -> HandleResult:
        out = HandleResult()
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind in ("subscriptions", "heartbeat"):
            return out
        if kind == "error":
            raise FeedProtocolError(f"coinbase error: {msg.get('message')} {msg.get('reason', '')}".strip())
        if kind not in ("snapshot", "l2update"):
            return out
        product = msg.get("product_id")
        asset = self.assets_by_symbol.get(product)
        if asset is None:
            out.notices.append(Notice("feed_unexpected", None, f"coinbase: unknown product {product!r}"))
            return out
        book = self.books.setdefault(product, CoinbaseBook())
        if kind == "snapshot":
            book.snapshot(msg.get("bids") or [], msg.get("asks") or [])
            venue_ts = None
        else:
            book.apply(msg.get("changes") or [])
            ts = msg.get("time")
            venue_ts = iso_to_ms(ts) if ts else None
        top = book.top()
        if top is not None:
            out.quotes.append((asset, Quote(top[0], top[1], venue_ts, recv_ms)))
        return out


class KrakenVenue(Venue):
    name = "kraken"
    url = "wss://ws.kraken.com/v2"

    def subscribe_messages(self) -> list[dict[str, Any]]:
        return [{"method": "subscribe", "params": {"channel": "ticker", "symbol": list(self.symbols.values()),
                                                   "event_trigger": "bbo"}}]

    def handle(self, msg: Any, recv_ms: int) -> HandleResult:
        out = HandleResult()
        if not isinstance(msg, dict):
            return out
        if msg.get("method") == "subscribe":
            if msg.get("success") is False:
                symbol = msg.get("symbol")
                out.notices.append(Notice("subscribe_failed", self.assets_by_symbol.get(symbol),
                                          f"kraken {symbol}: {msg.get('error')}"))
            return out
        if msg.get("channel") != "ticker" or msg.get("type") not in ("snapshot", "update"):
            return out  # heartbeat, status, pong
        for item in msg.get("data") or []:
            asset = self.assets_by_symbol.get(item.get("symbol"))
            if asset is None:
                continue
            bid, ask = _dec(item.get("bid"), "kraken bid"), _dec(item.get("ask"), "kraken ask")
            if bid >= ask:
                out.notices.append(Notice("crossed_quote", asset, f"kraken bid {bid} >= ask {ask}"))
                continue
            ts = item.get("timestamp")
            out.quotes.append((asset, Quote(bid, ask, iso_to_ms(ts) if ts else None, recv_ms)))
        return out


class BitstampVenue(Venue):
    name = "bitstamp"
    url = "wss://ws.bitstamp.net"
    _PREFIX = "order_book_"

    def subscribe_messages(self) -> list[dict[str, Any]]:
        return [{"event": "bts:subscribe", "data": {"channel": f"{self._PREFIX}{s}"}} for s in self.symbols.values()]

    def handle(self, msg: Any, recv_ms: int) -> HandleResult:
        out = HandleResult()
        if not isinstance(msg, dict):
            return out
        event = msg.get("event")
        if event == "bts:request_reconnect":
            raise FeedProtocolError("bitstamp requested a reconnect")
        if event == "bts:error":
            out.notices.append(Notice("feed_error", None, f"bitstamp: {msg.get('data')}"))
            return out
        if event != "data":
            return out
        channel = str(msg.get("channel") or "")
        asset = self.assets_by_symbol.get(channel.removeprefix(self._PREFIX))
        data = msg.get("data") or {}
        if asset is None or not data.get("bids") or not data.get("asks"):
            return out
        bid, ask = _dec(data["bids"][0][0], "bitstamp bid"), _dec(data["asks"][0][0], "bitstamp ask")
        if bid >= ask:
            out.notices.append(Notice("crossed_quote", asset, f"bitstamp bid {bid} >= ask {ask}"))
            return out
        micro = data.get("microtimestamp")
        venue_ts = int(micro) // 1000 if isinstance(micro, str) and micro.isdigit() else None
        out.quotes.append((asset, Quote(bid, ask, venue_ts, recv_ms)))
        return out


VENUE_CLASSES: dict[str, type[Venue]] = {
    "coinbase": CoinbaseVenue,
    "kraken": KrakenVenue,
    "bitstamp": BitstampVenue,
}


def build_venues(cfg: Config) -> list[Venue]:
    return [
        VENUE_CLASSES[v]({a.name: a.venues[v] for a in cfg.assets.values()})
        for v in cfg.spot.venues
    ]


# -------------------------------------------------------------------- the feeds


class SpotFeeds:
    """Runs all venue connections and serves per-second fresh-or-NULL samples."""

    def __init__(
        self,
        cfg: Config,
        sink: EventSink,
        *,
        venues: list[Venue] | None = None,
        rng: random.Random | None = None,
        connect: Callable[..., Any] = websockets.connect,
        clock_ms: Callable[[], int] = now_ms,
    ) -> None:
        self.cfg = cfg
        self.sink = sink
        self.venues = venues if venues is not None else build_venues(cfg)
        self.assets = [a.name for a in cfg.assets.values()]
        self._rng = rng or random.Random()
        self._connect = connect
        self._clock_ms = clock_ms
        self.last_msg_ms: dict[str, int | None] = {v.name: None for v in self.venues}
        self.quotes: dict[str, dict[str, Quote]] = {v.name: {} for v in self.venues}
        self.connected: dict[str, bool] = {v.name: False for v in self.venues}
        self.connects: dict[str, int] = {v.name: 0 for v in self.venues}
        self._was_fresh: dict[tuple[str, str], bool] = {}
        self._pending_reconnect: dict[str, tuple[str, str]] = {}   # venue -> (event kind, detail)
        self._diverging_since: dict[tuple[str, str], int] = {}     # (venue, asset) -> ms

    # ----------------------------------------------------------- connection loop

    async def run(self) -> None:
        """Run every venue until cancelled."""
        await asyncio.gather(*(self.run_venue(v) for v in self.venues))

    def resync_after_s(self, venue: Venue) -> float | None:
        """Scheduled session length. Only Coinbase: level2_batch has no sequence
        numbers, so a lost update could leave the local book silently wrong."""
        return self.cfg.spot.coinbase_resync_s if venue.name == "coinbase" else None

    def request_reconnect(self, venue: str, kind: str, detail: str) -> None:
        """Ask a venue's loop to reconnect after its next message (planned, no backoff)."""
        self._pending_reconnect.setdefault(venue, (kind, detail))

    async def run_venue(self, venue: Venue) -> None:
        ws_cfg, watchdog_s = self.cfg.ws, self.cfg.spot.watchdog_s
        resync_s = self.resync_after_s(venue)
        attempt = 0
        while True:
            reason = "closed"
            connected = False
            planned: tuple[str, str] | None = None
            try:
                async with self._connect(venue.url, open_timeout=10, close_timeout=2,
                                         ping_interval=20, ping_timeout=20, max_size=2**25) as ws:
                    connected = True
                    venue.reset()
                    self.quotes[venue.name] = {}
                    self._pending_reconnect.pop(venue.name, None)
                    self.connected[venue.name] = True
                    self.connects[venue.name] += 1
                    up_since = self._clock_ms()
                    self.last_msg_ms[venue.name] = up_since
                    self.sink("ws_connected", venue.name, None, venue.url)
                    for message in venue.subscribe_messages():
                        await ws.send(json.dumps(message))
                    while planned is None:
                        raw = await asyncio.wait_for(ws.recv(), timeout=watchdog_s)
                        self._on_message(venue, raw)
                        up_ms = self._clock_ms() - up_since
                        if attempt and up_ms >= ws_cfg.healthy_reset_s * 1000:
                            attempt = 0
                        planned = self._pending_reconnect.pop(venue.name, None)
                        if planned is None and resync_s is not None and up_ms >= resync_s * 1000:
                            planned = ("ws_resync", f"scheduled resync after {up_ms / 1000:.0f}s "
                                                    "(fresh snapshot; level2_batch has no sequence numbers)")
            except asyncio.CancelledError:
                self._mark_down(venue)
                raise
            except TimeoutError:
                reason = (f"no message for {watchdog_s:g}s (watchdog)" if connected
                          else "connect timed out")
            except FeedProtocolError as exc:
                reason = f"protocol: {exc}"
            except (WebSocketException, OSError, ValueError) as exc:
                reason = f"{type(exc).__name__}: {exc}"
            self._mark_down(venue)
            if planned is not None:
                # Planned reconnect (scheduled resync or divergence): log it, reconnect
                # at once, and do not count it as a failure for the backoff.
                kind, detail = planned
                self.sink(kind, venue.name, None, f"{detail}; reconnecting now")
                continue
            delay = backoff_delay(attempt, ws_cfg.backoff_base_s, ws_cfg.backoff_cap_s, self._rng)
            attempt += 1
            self.sink("ws_disconnected", venue.name, None,
                      f"{reason}; reconnecting in {delay:.1f}s (attempt {attempt})")
            await asyncio.sleep(delay)

    def _mark_down(self, venue: Venue) -> None:
        self.connected[venue.name] = False
        self.quotes[venue.name] = {}  # never serve pre-disconnect prices after a reconnect

    def _on_message(self, venue: Venue, raw: str | bytes) -> None:
        recv = self._clock_ms()
        self.last_msg_ms[venue.name] = recv
        msg = json.loads(raw, parse_float=Decimal)  # ValueError -> reconnect
        result = venue.handle(msg, recv)
        for asset, quote in result.quotes:
            self.quotes[venue.name][asset] = quote
        for n in result.notices:
            if n.kind == "crossed_quote" and n.asset is not None:
                # The venue's latest view is invalid: drop its previous quote too, so the
                # asset is NULL until a valid quote arrives (never serve the older price).
                self.quotes[venue.name].pop(n.asset, None)
            self.sink(n.kind, venue.name, n.asset, n.detail)

    # ---------------------------------------------------------------- sampling

    def is_fresh(self, venue: str, asset: str, now: int) -> bool:
        spot = self.cfg.spot
        last = self.last_msg_ms.get(venue)
        quote = self.quotes.get(venue, {}).get(asset)
        return (
            self.connected.get(venue, False)
            and last is not None
            and now - last <= spot.stale_s * 1000
            and quote is not None
            and now - quote.recv_ms <= spot.quiet_s * 1000
        )

    def sample(self, now: int | None = None) -> list[SpotSample]:
        """One row per venue and asset; fields are NULL unless fresh. Logs transitions."""
        now = self._clock_ms() if now is None else now
        rows: list[SpotSample] = []
        for v in self.venues:
            for asset in self.assets:
                fresh = self.is_fresh(v.name, asset, now)
                key = (v.name, asset)
                if self._was_fresh.get(key, True) != fresh:
                    self.sink("spot_fresh" if fresh else "spot_stale", v.name, asset, self._why(v.name, asset, now))
                self._was_fresh[key] = fresh
                if fresh:
                    q = self.quotes[v.name][asset]
                    rows.append(SpotSample(v.name, asset, _text(q.bid), _text(q.ask),
                                           _text((q.bid + q.ask) / 2), q.venue_ts_ms, q.recv_ms))
                else:
                    rows.append(SpotSample(v.name, asset, None, None, None, None, None))
        self._check_divergence(rows, now)
        return rows

    def _check_divergence(self, rows: list[SpotSample], now: int) -> None:
        """A venue whose mid differs from BOTH other fresh venues by more than
        ``divergence_bp`` for at least ``divergence_s`` is logged and reconnected
        (its book may have silently drifted). Needs 3 fresh venues for that asset."""
        spot = self.cfg.spot
        limit = Decimal(str(spot.divergence_bp))
        hold_ms = spot.divergence_s * 1000
        by_asset: dict[str, dict[str, Decimal]] = {}
        for r in rows:
            if r.mid is not None:
                by_asset.setdefault(r.asset, {})[r.venue] = Decimal(r.mid)
        for v in self.venues:
            for asset in self.assets:
                key = (v.name, asset)
                mids = by_asset.get(asset, {})
                mine = mids.get(v.name)
                others = [m for name, m in mids.items() if name != v.name]
                diverging = (
                    mine is not None
                    and len(others) >= 2
                    and all(abs(mine - o) / o * 10_000 > limit for o in others)
                )
                if not diverging:
                    self._diverging_since.pop(key, None)
                    continue
                since = self._diverging_since.setdefault(key, now)
                if now - since >= hold_ms:
                    bps = ", ".join(f"{abs(mine - o) / o * 10_000:.1f}bp" for o in others)
                    detail = (f"{asset} mid {format(mine, 'f')} differs from both other venues "
                              f"({bps}) for {(now - since) / 1000:.0f}s")
                    self.sink("venue_divergence", v.name, asset, detail)
                    self.request_reconnect(v.name, "ws_reconnect", f"after venue_divergence on {asset}")
                    self._diverging_since.pop(key, None)

    def _why(self, venue: str, asset: str, now: int) -> str:
        if not self.connected.get(venue):
            return "venue disconnected"
        last = self.last_msg_ms.get(venue)
        quote = self.quotes.get(venue, {}).get(asset)
        parts = [f"last message {(now - last) / 1000:.1f}s ago" if last is not None else "no message yet",
                 f"last quote {(now - quote.recv_ms) / 1000:.1f}s ago" if quote else "no quote yet"]
        return ", ".join(parts)

    @staticmethod
    def composite_mid(samples: Iterable[SpotSample], asset: str) -> str | None:
        """Median of fresh venue mids for one asset, as TEXT (NULL if none fresh)."""
        return _text(composite(Decimal(s.mid) for s in samples if s.asset == asset and s.mid is not None))
