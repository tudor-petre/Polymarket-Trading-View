# Adapted from Polymarket-5min-Crypto-Bot bot/bookfeed.py (copied 2026-12-02)
"""Order books from the AUTHENTICATED Polymarket US markets WebSocket (market data only).

Why a WebSocket: Cloudflare limits REST requests carrying the SDK's User-Agent to ~5
per 10-15 s (measured 2026-11-20), so REST book polling is impossible. The markets
WebSocket requires API-key headers on the handshake. The only object holding the key
is ``view.exchange.MarketDataConnector``, which can do nothing but open this socket
and (un)subscribe market data.

Behaviour mirrors view/feeds.py:
- one connection with a watchdog and full-jitter exponential backoff;
- the app declares which window slugs it wants (``set_markets``: current and next);
  subscriptions are reconciled every 0.5 s (one per slug; rejected ones, e.g. a window
  that is not open yet, are retried after ``subscribe_retry_s``);
- every book is passed to ``on_book`` the moment it arrives (price-level alerts are
  checked on each update, not only on the app's tick); a failing callback is reported
  as an event and never breaks the feed;
- books are cleared on every disconnect and on unsubscribe; ``connects`` counts
  successful connections, so a consumer can tell that a reconnect happened;
- ``sample`` returns a fresh book or None, never an old one: fresh means the
  connection spoke within ``stale_s`` and this market had a message within ``quiet_s``;
- a rejected key: after ``max_auth_failures`` consecutive authentication rejections
  spanning at least ``auth_fail_min_span_s`` (monotonic clock), ``run`` reports
  ``ws_auth_rejected``, sets ``key_rejected`` and RETURNS: no more handshakes until the
  program is restarted (fix the key first). The rest of the app keeps running. A
  successful connect resets both counters; any other handshake failure (timeout,
  5xx, a Cloudflare 403) keeps reconnecting with backoff.

Unknown message shapes are reported once, by key names only.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable, Iterable
from typing import Any

from websockets.exceptions import WebSocketException

from view.config import Config
from view.exchange import BookTop, ExchangeError, HandshakeRejected, MarketDataConnector, parse_book
from view.feeds import EventSink, backoff_delay
from view.timeutil import now_ms

SOURCE = "polymarket_ws"
RECONCILE_EVERY_S = 0.5


class BookFeed:
    def __init__(
        self,
        cfg: Config,
        connector: MarketDataConnector,
        sink: EventSink,
        *,
        rng: random.Random | None = None,
        clock_ms: Callable[[], int] = now_ms,
        mono: Callable[[], float] = time.monotonic,
        on_book: Callable[[BookTop], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self.bws = cfg.book_ws
        self.connector = connector
        self.on_book = on_book            # called with every fresh book as it arrives (alert detection)
        self.sink = sink
        self._rng = rng or random.Random()
        self.clock = clock_ms
        self.desired: set[str] = set()
        self.subscribed: dict[str, str] = {}        # slug -> requestId
        self._req_to_slug: dict[str, str] = {}
        self._retry_at: dict[str, int] = {}         # slug -> ms before which we do not resubscribe
        self._failures_logged: set[str] = set()
        self._req_seq = 0
        self.books: dict[str, BookTop] = {}
        self.last_msg_ms: int | None = None
        self.connected = False
        self.connects = 0                           # successful connections so far
        self.key_rejected = False                   # set once run() has given up on the key
        self._was_fresh: dict[str, bool] = {}
        self._unknown_shapes: set[tuple[str, ...]] = set()
        self._mono = mono                           # monotonic: the auth-rejection span only
        self.auth_failures = 0                      # consecutive auth rejections since the last connect
        self.auth_first_mono: float | None = None

    def redact(self, text: str) -> str:
        """Mask the key, the secret and signatures (the connector's scrubbing)."""
        return self.connector.redact(text)

    # --------------------------------------------------------------- interface

    def set_markets(self, slugs: Iterable[str]) -> None:
        """The window slugs whose books the app wants right now."""
        self.desired = set(slugs)

    def sample(self, slugs: Iterable[str], now: int | None = None) -> dict[str, BookTop | None]:
        """Fresh book or None per slug. Logs fresh/stale transitions once each."""
        now = self.clock() if now is None else now
        out: dict[str, BookTop | None] = {}
        for slug in slugs:
            fresh = self.is_fresh(slug, now)
            if self._was_fresh.get(slug, True) != fresh:
                self.sink("book_fresh" if fresh else "book_stale", SOURCE, None, f"{slug}: {self._why(slug, now)}")
            self._was_fresh[slug] = fresh
            out[slug] = self.books[slug] if fresh else None
        for slug in list(self._was_fresh):
            if slug not in self.desired and slug not in out:
                del self._was_fresh[slug]
        return out

    def is_fresh(self, slug: str, now: int) -> bool:
        book = self.books.get(slug)
        return (
            self.connected
            and self.last_msg_ms is not None
            and now - self.last_msg_ms <= self.bws.stale_s * 1000
            and book is not None
            and now - book.recv_ms <= self.bws.quiet_s * 1000
        )

    def _why(self, slug: str, now: int) -> str:
        if not self.connected:
            return "markets WebSocket disconnected"
        book = self.books.get(slug)
        parts = [f"last message {(now - self.last_msg_ms) / 1000:.1f}s ago" if self.last_msg_ms else "no message yet",
                 f"last book {(now - book.recv_ms) / 1000:.1f}s ago" if book else "no book yet"]
        if slug not in self.subscribed:
            parts.append("not subscribed")
        return ", ".join(parts)

    # ---------------------------------------------------------- connection loop

    async def run(self) -> None:
        """Run until cancelled, or until the key is rejected (then return; see module doc)."""
        ws_cfg = self.cfg.ws
        attempt = 0
        while True:
            connected = False
            reason = "closed"
            try:
                async with self.connector.connect(open_timeout=10, close_timeout=2, ping_interval=20,
                                                  ping_timeout=20, max_size=2**24) as session:
                    connected = True
                    self._on_connect()
                    up_since = self.clock()
                    reconcile = asyncio.create_task(self._reconcile_loop(session))
                    try:
                        while True:
                            msg = await asyncio.wait_for(session.recv(), timeout=self.bws.watchdog_s)
                            self.on_message(msg, self.clock())
                            if attempt and self.clock() - up_since >= ws_cfg.healthy_reset_s * 1000:
                                attempt = 0
                            if reconcile.done():
                                reconcile.result()   # surface errors from sending (re)subscriptions
                    finally:
                        reconcile.cancel()
                        await asyncio.gather(reconcile, return_exceptions=True)
            except asyncio.CancelledError:
                self._on_disconnect()
                raise
            except TimeoutError:
                reason = f"no message for {self.bws.watchdog_s:g}s (watchdog)" if connected else "connect timed out"
            except ExchangeError as exc:
                reason = str(exc)                                # already scrubbed by the connector
                if isinstance(exc, HandshakeRejected) and exc.auth_rejected:
                    reason += self._count_auth_rejection(exc)
                    if self.key_rejected:
                        self._on_disconnect()
                        return                                     # stop: no more handshakes
            except (WebSocketException, OSError, ValueError) as exc:
                reason = f"{type(exc).__name__}: {exc}"
            self._on_disconnect()
            delay = backoff_delay(attempt, ws_cfg.backoff_base_s, ws_cfg.backoff_cap_s, self._rng)
            attempt += 1
            self.sink("ws_disconnected", SOURCE, None, self.connector.redact(
                f"{reason}; reconnecting in {delay:.1f}s (attempt {attempt})"))
            await asyncio.sleep(delay)

    def _count_auth_rejection(self, exc: HandshakeRejected) -> str:
        """Count one auth rejection; give up (set ``key_rejected``) only when there are at
        least ``max_auth_failures`` in a row AND the first was ``auth_fail_min_span_s`` ago."""
        now = self._mono()
        self.auth_failures += 1
        if self.auth_first_mono is None:
            self.auth_first_mono = now
        span = now - self.auth_first_mono
        limit, min_span = self.bws.max_auth_failures, self.bws.auth_fail_min_span_s
        if self.auth_failures >= limit and span >= min_span:
            detail = (f"handshake rejected as unauthenticated (HTTP {exc.status}) {self.auth_failures} times in a row "
                      f"over {span:.0f}s; API key rejected; not retrying (fix the key, then restart)")
            self.sink("ws_auth_rejected", SOURCE, None, self.connector.redact(detail))
            self.key_rejected = True
            return ""
        return f"; auth rejected ({self.auth_failures}/{limit}, first {span:.0f}s ago, need >= {min_span:g}s)"

    def _on_connect(self) -> None:
        self.auth_failures = 0                 # a successful handshake: the key works
        self.auth_first_mono = None
        self.connected = True
        self.connects += 1
        self.last_msg_ms = self.clock()
        self.subscribed.clear()
        self._req_to_slug.clear()
        self._retry_at.clear()
        self.books.clear()
        self.sink("ws_connected", SOURCE, None, "markets WebSocket (market data only)")

    def _on_disconnect(self) -> None:
        self.connected = False
        self.books.clear()                     # never serve pre-disconnect books
        self.subscribed.clear()
        self._req_to_slug.clear()

    async def _reconcile_loop(self, session: Any) -> None:
        while True:
            await self.reconcile(session, self.clock())
            await asyncio.sleep(RECONCILE_EVERY_S)

    async def reconcile(self, session: Any, now: int) -> None:
        """Subscribe wanted slugs, unsubscribe unwanted ones."""
        for slug in sorted(self.desired - self.subscribed.keys()):
            if self._retry_at.get(slug, 0) > now:
                continue
            self._req_seq += 1
            rid = f"md-{self._req_seq}"
            await session.subscribe_market_data(rid, [slug])
            self.subscribed[slug] = rid
            self._req_to_slug[rid] = slug
        for slug in [s for s in self.subscribed if s not in self.desired]:
            rid = self.subscribed.pop(slug)
            self._req_to_slug.pop(rid, None)
            self.books.pop(slug, None)
            self._retry_at.pop(slug, None)
            self._failures_logged.discard(slug)
            await session.unsubscribe_market_data(rid)

    # ----------------------------------------------------------------- messages

    def on_message(self, msg: Any, recv_ms: int) -> None:
        self.last_msg_ms = recv_ms
        if not isinstance(msg, dict):
            return
        if "heartbeat" in msg:
            return                              # counts as connection activity (last_msg_ms)
        if "error" in msg:
            self._on_error(msg, recv_ms)
            return
        if "unsubscribed" in msg:
            return                              # server ack of our unsubscribe (seen live 2026-11-21)
        md = msg.get("marketData")
        if isinstance(md, dict):
            try:
                book = parse_book({"marketData": md}, recv_ms)
            except ExchangeError as exc:
                self.sink("book_parse_error", SOURCE, None, str(exc)[:300])
                return
            if book.slug in self.subscribed:
                self.books[book.slug] = book
                self._retry_at.pop(book.slug, None)
                if self.on_book is not None:
                    try:
                        self.on_book(book)        # price-level detection on every update, not only on the tick
                    except Exception as exc:      # a consumer bug must never break the feed
                        self.sink("book_callback_error", SOURCE, None,
                                  self.connector.redact(f"{type(exc).__name__}: {exc}")[:300])
            return
        shape = tuple(sorted(msg.keys()))
        if shape not in self._unknown_shapes and not ({"marketDataLite", "trade"} & set(msg)):
            self._unknown_shapes.add(shape)
            self.sink("book_ws_unknown_message", SOURCE, None, f"keys={list(shape)}")

    def _on_error(self, msg: dict, recv_ms: int) -> None:
        rid = msg.get("requestId")
        slug = self._req_to_slug.pop(rid, None) if rid else None
        text = self.connector.redact(str(msg.get("error")))[:300]
        if slug is None:
            self.sink("book_ws_error", SOURCE, None, text)
            return
        self.subscribed.pop(slug, None)
        self._retry_at[slug] = recv_ms + int(self.bws.subscribe_retry_s * 1000)
        if slug not in self._failures_logged:      # once per slug; retries are silent
            self._failures_logged.add(slug)
            self.sink("book_subscribe_failed", SOURCE, None,
                      f"{slug}: {text}; retrying every {self.bws.subscribe_retry_s:g}s")
