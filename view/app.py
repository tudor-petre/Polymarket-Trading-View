"""The orchestrator: discovery, price to beat, clock check, feeds, alerts and the snapshot.

Loops (each restarted after an unexpected error, never crashing the app):
- discovery: lists windows closing in the next ``discovery.lookahead_min`` minutes, at
  startup and then once per 5-minute slot. The range is anchored to the slot grid, so
  each slot's URL is new. After an error it retries after ``ERROR_RETRY_S``; if the
  60 s list guard refuses that retry (same URL), it logs ONE line and sleeps exactly
  until the guard allows it: no crash, no tight loop.
- price to beat: published a few seconds after open (market-rules.md 4.2). At
  open + ``first_delay_s``: one exact-endDate list for the slot (live lane); then, for
  coins still missing it, ``GET /v1/market/slug/{slug}`` at most every ``poll_s`` per
  coin; gives up at open + ``give_up_s``.
- clock check: one Asset Prices request. The keyed markets WebSocket starts only after
  a passing check (fails closed); a failed or skewed check is retried every
  ``CLOCK_RECHECK_S``.
- tick (``TICK_HZ``): subscribes current + next windows, samples books and spot, runs
  the pure alert rules and the strategy indicator, sends alerts to the notifier,
  rebuilds the snapshot, then calls ``on_snapshot`` (the page server's push) at once.
- price levels are ALSO checked on every book update (``on_book``, called by the book
  feed), so a crossing is heard without waiting for the tick. Both paths share one state.

Every keyless REST request goes through the one reader (one limiter, 3 s spacing).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

from view.alerts import (DOWN, GO_KIND, UP, ClockState, GoEvent, GoState, SideObservation, update_clock, update_go,
                         update_levels)
from view.config import Config
from view.exchange import LIVE, ExchangeError, ListRepeatRefused, PolymarketReader
from view.markets import Anomaly, Window, book_sides, discover, measure_clock_offset, refresh
from view.numbers import to_decimal
from view.risk import RiskState, add_sample, assess
from view.strategy import GO as STATE_GO
from view.strategy import SpotBuffer, StrategyState, add_spot, evaluate, slot_summary, z_blend, z_text
from view.strategylog import StrategyLog
from view.state import (
    BOOK_CLOCK_SKEW,
    BOOK_CLOCK_UNCHECKED,
    BOOK_CONNECTED,
    BOOK_DISCONNECTED,
    BOOK_KEY_REJECTED,
    MAX_ALERTS,
    AlertLine,
    ClockInfo,
    CoinInput,
    build_snapshot,
)
from view.timeutil import WINDOW_MS, floor_window, ms_to_iso, now_ms

log = logging.getLogger("view.app")

TICK_HZ = 4
PTB_STEP_S = 1.0
ERROR_RETRY_S = 15.0             # after a failed discovery request
DISCOVERY_AFTER_OPEN_S = 30.0    # regular discovery runs this long after each slot opens
CLOCK_RECHECK_S = 60.0
RESTART_DELAY_S = 5.0
QUIET_FEED_EVENTS = {"spot_stale", "spot_fresh", "book_stale", "book_fresh"}   # DEBUG, not INFO
_SIX_DP = Decimal("0.000001")


def _q6(d: Decimal | None) -> Decimal | None:
    """Statistics in the CSV log at 6 decimals (prices are never rounded)."""
    return None if d is None else d.quantize(_SIX_DP)


class App:
    def __init__(self, cfg: Config, *, reader: PolymarketReader, notifier: Any, connector: Any = None,
                 books: Any = None, spots: Any = None, clock_ms: Callable[[], int] = now_ms,
                 mono: Callable[[], float] = time.monotonic, strategy_log: StrategyLog | None = None,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep) -> None:
        self.cfg = cfg
        self.reader = reader
        self.notifier = notifier
        self.clock = clock_ms
        self._mono = mono
        self._sleep = sleep
        if books is None:
            from view.bookfeed import BookFeed
            books = BookFeed(cfg, connector, self.feed_event, on_book=self.on_book)
        if spots is None:
            from view.feeds import SpotFeeds
            spots = SpotFeeds(cfg, self.feed_event)
        self.books = books
        self.spots = spots
        self.windows: dict[str, dict[int, Window]] = {a: {} for a in cfg.assets}
        self.level_states: dict = {}
        self.risk_states: dict[str, RiskState] = {}       # per coin: this window's 1 s Up-mid samples
        self.spot_buffers: dict[str, SpotBuffer] = {}     # per coin: 1 s spot composite samples (spans windows)
        self.strategy_states: dict[str, StrategyState] = {}   # per coin: this window's strategy state
        self.go_states: dict[str, GoState] = {}           # per coin: GO / fading alerts done this window
        self.strategy_log = strategy_log                  # None: no CSV log (tests); run_live turns it on
        self._logged_second: dict[str, int] = {}          # per coin: epoch second of the last CSV row
        self._prev_go: dict[str, tuple[int, str] | None] = {}   # per coin: (window, side) if GO on the last tick
        self.pending_outcomes: dict[tuple[str, int], tuple[int, str]] = {}   # (coin, window end) -> (start, p0)
        self._log_failed = False
        self.clock_state = ClockState()
        self.alert_log: deque[AlertLine] = deque(maxlen=MAX_ALERTS)
        self.latest_price: AlertLine | None = None       # latest ANNOUNCED price alert (never a baseline)
        self.clock_info = ClockInfo(None, None)
        self.clock_ok = False
        self.books_task: asyncio.Task | None = None
        self._slot_list_tried: set[int] = set()
        self._ptb_polled_ms: dict[str, int] = {}
        self._stop = asyncio.Event()
        self.snapshot_data: dict = {}
        self.on_snapshot: Callable[[], None] | None = None   # called right after each tick's snapshot

    # ------------------------------------------------------------------ events

    def feed_event(self, kind: str, source: str, asset: str | None, detail: str) -> None:
        level = logging.DEBUG if kind in QUIET_FEED_EVENTS else logging.INFO
        log.log(level, "%s %s%s: %s", source, kind, f" {asset}" if asset else "", detail)

    def _anomalies(self, anomalies: list[Anomaly]) -> None:
        for a in anomalies:
            log.warning("exchange data anomaly %s %s: %s", a.kind, a.slug, a.detail)

    def track(self, windows: list[Window]) -> None:
        for w in windows:
            known = self.windows.setdefault(w.asset, {}).get(w.open_ms)
            if known is not None and known.price_to_beat and not w.price_to_beat:
                continue                                  # never replace a known price to beat by None
            self.windows[w.asset][w.open_ms] = w

    def current(self, now: int) -> dict[str, Window]:
        o = floor_window(now)
        return {a: ws[o] for a, ws in self.windows.items() if o in ws}

    # --------------------------------------------------------------- discovery

    def discovery_range(self, now: int) -> tuple[int, int]:
        """Windows closing from the current window's close up to now + lookahead (grid-anchored)."""
        lo = floor_window(now) + WINDOW_MS
        return lo, lo + self.cfg.discovery.lookahead_min * 60_000 - WINDOW_MS

    async def discovery_step(self) -> float:
        """One discovery attempt. Returns how long to sleep before the next one."""
        now = self.clock()
        lo, hi = self.discovery_range(now)
        try:
            windows, anomalies = await discover(self.reader, self.cfg, lo, hi)
        except ListRepeatRefused as exc:
            log.info("discovery: %s; waiting %.1fs", exc, exc.retry_after_s)
            return exc.retry_after_s
        except ExchangeError as exc:
            log.warning("discovery failed (%s); retrying in %gs", exc, ERROR_RETRY_S)
            return ERROR_RETRY_S
        self._anomalies(anomalies)
        self.track(windows)
        log.info("discovery: %d windows closing %s .. %s", len(windows), ms_to_iso(lo)[11:19], ms_to_iso(hi)[11:19])
        if not windows:
            log.warning("discovery: no windows listed (weekly maintenance, Thursday 6-8 AM ET?)")
        now = self.clock()
        return (floor_window(now) + WINDOW_MS - now) / 1000 + DISCOVERY_AFTER_OPEN_S

    # ------------------------------------------------------------ price to beat

    def ptb_given_up(self, w: Window, now: int) -> bool:
        return w.price_to_beat is None and now >= w.open_ms + self.cfg.price_to_beat.give_up_s * 1000

    async def _before_give_up(self, deadline_ms: int, request: Awaitable[Any]) -> Any:
        """Run one price-to-beat request only if it can START before the give-up time.
        A request still waiting for its limiter slot at the deadline is cancelled there
        (the limiter skips cancelled waiters), so nothing is sent after open + give_up_s.
        Returns None if the deadline passed."""
        remaining_s = (deadline_ms - self.clock()) / 1000
        if remaining_s <= 0:
            return None
        try:
            return await asyncio.wait_for(request, remaining_s)
        except TimeoutError:
            log.info("price to beat: give-up time reached; no more requests this window")
            return None

    async def ptb_step(self) -> None:
        now = self.clock()
        p = self.cfg.price_to_beat
        open_ms = floor_window(now)
        deadline = open_ms + int(p.give_up_s * 1000)
        missing = [w for w in self.current(now).values() if w.price_to_beat is None]
        if not missing or now < open_ms + p.first_delay_s * 1000 or now >= deadline:
            return
        if open_ms not in self._slot_list_tried:          # first: ONE list request for all four coins
            self._slot_list_tried.add(open_ms)
            self._slot_list_tried = {o for o in self._slot_list_tried if o >= open_ms - WINDOW_MS}
            close = open_ms + WINDOW_MS
            try:
                found = await self._before_give_up(deadline, discover(self.reader, self.cfg, close, close, lane=LIVE))
            except ExchangeError as exc:
                log.info("price to beat: slot list failed (%s); polling by slug", exc)
                return
            if found is not None:
                self._anomalies(found[1])
                self.track(found[0])
            return
        for w in missing:                                 # then: each coin still missing, by slug
            if now - self._ptb_polled_ms.get(w.slug, 0) < p.poll_s * 1000:
                continue
            self._ptb_polled_ms[w.slug] = now
            try:
                found = await self._before_give_up(deadline, refresh(self.reader, self.cfg, w.slug, lane=LIVE))
            except ExchangeError as exc:
                log.info("price to beat %s: %s", w.asset, exc)
                continue
            if found is None:
                return                                    # past the give-up time
            fresh, anomalies = found
            self._anomalies(anomalies)
            if fresh is not None:
                self.track([fresh])

    # ------------------------------------------------------------- clock check

    async def clock_check(self) -> bool:
        """Measure local - exchange time. True only if it is within the limit (fails closed)."""
        assets = [a.price_asset for a in self.cfg.assets.values()]
        t0 = self._mono()
        try:
            offset = await measure_clock_offset(self.reader, assets, self.clock)
        except ExchangeError as exc:
            log.warning("clock check failed (%s): markets WebSocket not opened yet", exc)
            return False
        rtt = round((self._mono() - t0) * 1000)
        if offset is None:
            log.warning("clock check: no index candles came back (local clock far ahead?): "
                        "markets WebSocket not opened yet")
            return False
        self.clock_info = ClockInfo(offset, rtt)
        limit = self.cfg.book_ws.max_clock_offset_s
        if abs(offset) > limit * 1000:
            log.error("clock: local - exchange = %+.1fs (approx.), above the %gs limit: markets WebSocket not "
                      "opened; fix the Mac's clock (System Settings > General > Date & Time)", offset / 1000, limit)
            return False
        log.info("clock: local - exchange = %+.1fs (approx., includes ~1-2.5s candle delay; request %dms)",
                 offset / 1000, rtt)
        return True

    async def clock_loop(self) -> None:
        while not self.clock_ok:
            try:
                ok = await self.clock_check()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("clock check crashed; retrying in %gs", CLOCK_RECHECK_S)
                ok = False
            if ok:
                self.clock_ok = True
                self.start_books()
                return
            await self._sleep(CLOCK_RECHECK_S)

    def start_books(self) -> None:
        if self.books_task is None:
            self.books_task = asyncio.create_task(self.books.run(), name="books")
            self.books_task.add_done_callback(self._books_done)

    def _books_done(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("markets WebSocket stopped with an error", exc_info=exc)   # the formatter scrubs it
        elif getattr(self.books, "key_rejected", False):
            log.error("markets WebSocket stopped: API key rejected. Books stay empty; spot prices and the page "
                      "keep running. Fix the key in ~/.config/pm5m-view/credentials.env and restart.")

    def book_state(self) -> str:
        if getattr(self.books, "key_rejected", False):
            return BOOK_KEY_REJECTED
        if not self.clock_ok:
            off = self.clock_info.offset_ms
            limit = self.cfg.book_ws.max_clock_offset_s * 1000
            return BOOK_CLOCK_SKEW if off is not None and abs(off) > limit else BOOK_CLOCK_UNCHECKED
        return BOOK_CONNECTED if self.books.connected else BOOK_DISCONNECTED

    # -------------------------------------------------------------------- tick

    def wanted_slugs(self, now: int) -> list[str]:
        slugs = [w.slug for w in self.current(now).values()]
        nxt = floor_window(now) + WINDOW_MS
        if now >= nxt - self.cfg.book_ws.subscribe_lead_s * 1000:
            slugs += [ws[nxt].slug for ws in self.windows.values() if nxt in ws]
        return slugs

    @staticmethod
    def _observations(asset: str, w: Window, top: Any) -> list[SideObservation]:
        """Both sides' asks for one coin; None asks (no fresh book) are gaps."""
        sides = book_sides(top) if top is not None else None
        return [SideObservation(asset, side, w.open_ms, None if ask is None else Decimal(ask))
                for side, ask in ((UP, sides.up_ask if sides else None), (DOWN, sides.down_ask if sides else None))]

    def _levels(self, obs: list[SideObservation], now: int) -> None:
        """The ONE place level rules run and alerts fire (tick and book updates share the
        state, so each (window, coin, side, level) still fires at most once)."""
        self.level_states, events = update_levels(self.level_states, obs, connects=self.books.connects,
                                                  levels=self.cfg.alerts.levels)
        for ev in events:
            self.notifier.level_alert(ev)
            # Only alerts the rules actually announce get here: silent baseline fires (startup,
            # reconnect, new window) update level_states but return no event.
            line = AlertLine(now, "price", f"{ev.message} (ask {format(ev.ask, 'f')})", ev.window_open_ms,
                             coin=ev.coin, side=ev.side, level=ev.level, ask=ev.ask)
            self.alert_log.append(line)
            self.latest_price = line

    def _log_strategy(self, now: int, cur: dict, fresh: dict, spots: dict, strategies: dict,
                      go_alerted: dict[str, set[str]] | None = None) -> None:
        """One CSV row per coin per second (coins with a current window), outcome rows, and a
        GO-transition row at the tick it happens. Only appends to the log's in-memory buffer."""
        sl, second = self.strategy_log, now // 1000
        go_alerted = go_alerted or {}
        # Outcomes: window N's end value = the price to beat of the window starting EXACTLY at
        # N's end (same averaging minute). Stale entries are dropped first; a gap means no row.
        open_now = floor_window(now)
        for key in [k for k in self.pending_outcomes if k[1] < open_now - WINDOW_MS]:
            del self.pending_outcomes[key]
        for asset, w in cur.items():
            if w.price_to_beat:
                self.pending_outcomes.setdefault((asset, w.open_ms + WINDOW_MS), (w.open_ms, w.price_to_beat))
        for (asset, end_ms), (start_ms, p0) in list(self.pending_outcomes.items()):
            nxt = self.windows.get(asset, {}).get(end_ms)
            if nxt is not None and nxt.open_ms == end_ms and nxt.price_to_beat:
                up = to_decimal(nxt.price_to_beat) >= to_decimal(p0)          # ties go to Up
                sl.add_outcome({"window_start": start_ms, "coin": asset, "p0": p0,
                                "settlement_price": nxt.price_to_beat, "outcome": "Up" if up else "Down",
                                "source": "next_p0"})
                del self.pending_outcomes[(asset, end_ms)]
        # Per coin: a GO-transition row (any tick), then the 1 s row (first tick of each second).
        for asset, w in cur.items():
            a = strategies.get(asset)
            top = fresh.get(w.slug)
            s = book_sides(top) if top is not None else None
            close = w.open_ms + WINDOW_MS
            spot = spots.get(asset)
            zb = z_blend(a, p0=to_decimal(w.price_to_beat) if w.price_to_beat else None,
                         spot=to_decimal(spot) if spot is not None else None,
                         spot_samples=self.spot_buffers[asset].samples, window_close_ms=close, now_ms=now)
            go_now = (w.open_ms, a.side) if a is not None and a.state == STATE_GO else None
            if go_now is not None and self._prev_go.get(asset) != go_now:
                up = a.side == UP
                sl.add_go({"ts_ms": now, "window_start": w.open_ms, "coin": asset, "side": a.side,
                           "seconds_left": Decimal(close - now).scaleb(-3), "z": _q6(a.z), "z_blend": _q6(zb),
                           "ask": (s.up_ask if up else s.down_ask) if s else None,
                           "bid": (s.up_bid if up else s.down_bid) if s else None,
                           # update_go's alert decision (also with --no-voice), never recomputed here
                           "alerted": "true" if a.side in go_alerted.get(asset, ()) else "false"})
            self._prev_go[asset] = go_now
            if self._logged_second.get(asset) == second:
                continue
            self._logged_second[asset] = second
            sl.add_row({"ts_ms": now, "window_start": w.open_ms, "coin": asset,
                        "seconds_left": Decimal(close - now).scaleb(-3), "p0": w.price_to_beat, "spot": spot,
                        "sigma_bps": _q6(a.sigma_bps if a else None), "lead_bps": _q6(a.lead_bps if a else None),
                        "z": _q6(a.z if a else None), "z_blend": _q6(zb),
                        "state": a.state if a else None, "leader_side": a.side if a else None,
                        "up_ask": s.up_ask if s else None, "down_ask": s.down_ask if s else None,
                        "up_bid": s.up_bid if s else None, "down_bid": s.down_bid if s else None})

    def _go_alert(self, ev: GoEvent, now: int) -> None:
        """Announce a GO (it becomes the latest alert) or a fading GO (Recent list only)."""
        z = "–" if ev.z is None else z_text(ev.z)
        if ev.kind == GO_KIND:
            self.notifier.go_alert(ev)
            text = f"{ev.message} (z {z}, ask {'–' if ev.ask is None else format(ev.ask, 'f')})"
        else:
            self.notifier.fading_alert(ev)
            text = f"{ev.message} (z {z})"
        line = AlertLine(now, ev.kind, text, ev.window_open_ms, coin=ev.coin, side=ev.side, ask=ev.ask, z=ev.z)
        self.alert_log.append(line)
        if ev.kind == GO_KIND:
            self.latest_price = line

    def levels_hit(self, open_ms: int) -> dict[str, dict[str, frozenset]]:
        """Levels done in the window opening at ``open_ms``, per coin and side, read straight
        from the alert rules' state (silent baseline fires included; nothing recomputed)."""
        out: dict[str, dict[str, frozenset]] = {}
        for (coin, side), s in self.level_states.items():
            if s.window_open_ms == open_ms:
                out.setdefault(coin, {})[side] = s.fired
        return out

    def on_book(self, top: Any) -> None:
        """Called by the book feed with every fresh book the moment it arrives, so a level
        crossing is heard without waiting for the next tick. Only the CURRENT window's book
        counts (a book for the next window, subscribed early, is ignored until it opens)."""
        open_ms = floor_window(top.recv_ms)
        for asset, ws in self.windows.items():
            w = ws.get(open_ms)
            if w is not None and w.slug == top.slug:
                self._levels(self._observations(asset, w, top), top.recv_ms)
                return

    def tick(self, now: int | None = None) -> None:
        now = self.clock() if now is None else now
        cur = self.current(now)
        self.books.set_markets(self.wanted_slugs(now))
        fresh = self.books.sample([w.slug for w in cur.values()], now) if self.books_task else {}
        rows = self.spots.sample(now)

        # price levels (also checked on every book update: see on_book)
        obs = []
        for asset, w in cur.items():
            obs += self._observations(asset, w, fresh.get(w.slug))
        self._levels(obs, now)
        open_now = floor_window(now)
        self.level_states = {k: s for k, s in self.level_states.items() if s.window_open_ms >= open_now}

        # clock
        self.clock_state, fire, late = update_clock(self.clock_state, now, self.cfg.alerts.clock,
                                                    max_late_s=self.cfg.alerts.max_late_s)
        for ev in fire:
            self.notifier.clock_alert(ev)
            self.alert_log.append(AlertLine(now, "clock", ev.say, ev.window_open_ms, at_s=ev.at_s))
        for ev in late:
            log.info("clock alert %ss skipped: noticed %.1fs late", ev.at_s, ev.late_ms / 1000)

        # risk indicator: one fresh-book sample per coin per second (repeats in the same second are ignored)
        ri = self.cfg.risk_indicator
        risks = {}
        for asset, w in cur.items():
            top = fresh.get(w.slug)
            fresh_both = top is not None and top.best_bid is not None and top.best_ask is not None
            self.risk_states[asset] = add_sample(
                self.risk_states.get(asset), now_ms=now, window_open_ms=w.open_ms,
                up_bid=to_decimal(top.best_bid) if fresh_both else None,
                up_ask=to_decimal(top.best_ask) if fresh_both else None)
            risks[asset] = assess(self.risk_states[asset], now_ms=now, lookback_s=ri.lookback_s,
                                  low_min=ri.low_min, medium_min=ri.medium_min, min_samples=ri.min_samples)

        # strategy indicator: the spot buffer samples every coin once per second (even with no
        # window, so sigma history survives maintenance); the state machine runs per window.
        sc = self.cfg.strategy
        spots = {asset: self.spots.composite_mid(rows, asset) for asset in self.cfg.assets}
        strategies = {}
        for asset in self.cfg.assets:
            spot = to_decimal(spots[asset]) if spots[asset] is not None else None
            self.spot_buffers[asset] = add_spot(self.spot_buffers.get(asset), now_ms=now, spot=spot,
                                                keep_s=sc.sigma_lookback_s)
            w = cur.get(asset)
            if w is None:
                self.strategy_states.pop(asset, None)
                continue
            top = fresh.get(w.slug)
            sides = book_sides(top) if top is not None else None
            self.strategy_states[asset], strategies[asset] = evaluate(
                self.strategy_states.get(asset), now_ms=now, window_open_ms=w.open_ms,
                window_close_ms=w.open_ms + WINDOW_MS,
                p0=to_decimal(w.price_to_beat) if w.price_to_beat else None, spot=spot,
                spot_samples=self.spot_buffers[asset].samples,
                up_ask=to_decimal(sides.up_ask) if sides and sides.up_ask else None,
                down_ask=to_decimal(sides.down_ask) if sides and sides.down_ask else None, cfg=sc,
                book_fresh=top is not None)
        slot = slot_summary([(asset, strategies.get(asset)) for asset in self.cfg.assets])

        # GO alerts: once per (window, coin, side), silent baseline at start / after a reconnect
        go_alerted: dict[str, set[str]] = {}               # sides whose GO alert update_go fired this tick
        for asset in self.cfg.assets:
            w = cur.get(asset)
            if w is None:
                self.go_states.pop(asset, None)
                continue
            self.go_states[asset], go_events = update_go(
                self.go_states.get(asset), coin=asset, window_open_ms=w.open_ms, assessment=strategies.get(asset),
                connects=self.books.connects, z_hold=sc.z_hold, fading=sc.alert_fading)
            for ev in go_events:
                self._go_alert(ev, now)
                if ev.kind == GO_KIND:
                    go_alerted.setdefault(asset, set()).add(ev.side)

        if self.strategy_log is not None:
            try:
                self._log_strategy(now, cur, fresh, spots, strategies, go_alerted)
            except Exception:                             # the CSV log must never break the tick
                if not self._log_failed:
                    self._log_failed = True
                    log.exception("strategy log row failed; further failures are not logged")

        # snapshot
        coins = []
        for asset in self.cfg.assets:
            w = cur.get(asset)
            raw = self.books.books.get(w.slug) if w is not None else None
            mine = [r for r in rows if r.asset == asset and r.mid is not None]
            coins.append(CoinInput(
                coin=asset, window=w, book=fresh.get(w.slug) if w is not None else None,
                book_recv_ms=raw.recv_ms if raw is not None else None,
                spot=spots[asset], spot_venues=len(mine),
                spot_recv_ms=max((r.recv_ms for r in mine), default=None),
                ptb_given_up=w is not None and self.ptb_given_up(w, now), risk=risks.get(asset),
                strategy=strategies.get(asset)))
        self.snapshot_data = build_snapshot(
            self.cfg, now_ms=now, coins=coins, book_state=self.book_state(),
            spot_connected=dict(self.spots.connected), clock=self.clock_info, alerts=self.alert_log,
            levels_hit=self.levels_hit(open_now), latest_price=self.latest_price,
            voice_on=bool(getattr(self.notifier, "voice_on", False)), slot=slot)
        for ws in self.windows.values():                  # forget windows that have closed
            for o in [o for o in ws if o < open_now]:
                del ws[o]
        if self.on_snapshot is not None:                  # push to the page now, not on a timer
            try:
                self.on_snapshot()
            except Exception:                             # a page problem must never break the tick
                log.exception("snapshot push failed")

    # ------------------------------------------------------------------- loops

    async def _forever(self, name: str, step: Callable[[], Awaitable[float | None]], every_s: float | None) -> None:
        """Run ``step`` repeatedly. It returns the delay before the next run (or None to use
        ``every_s``). An unexpected error is logged (scrubbed) and the loop restarts."""
        while True:
            try:
                delay = await step()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("%s loop failed; restarting in %gs", name, RESTART_DELAY_S)
                delay = RESTART_DELAY_S
            await self._sleep(every_s if delay is None else delay)

    async def _tick_step(self) -> None:
        self.tick()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        self.tick()                                       # a first snapshot before any request
        tasks = [
            asyncio.create_task(self._forever("discovery", self.discovery_step, None), name="discovery"),
            asyncio.create_task(self._forever("price-to-beat", self.ptb_step, PTB_STEP_S), name="ptb"),
            asyncio.create_task(self.clock_loop(), name="clock"),
            asyncio.create_task(self._forever("spot", self.spots.run, RESTART_DELAY_S), name="spot"),
            asyncio.create_task(self._forever("tick", self._tick_step, 1 / TICK_HZ), name="tick"),
        ]
        if self.strategy_log is not None:
            tasks.append(asyncio.create_task(self._forever("strategy-log", self.strategy_log.flush, 1.0),
                                             name="strategy-log"))
        try:
            await self._stop.wait()
        finally:
            if self.books_task is not None:
                tasks.append(self.books_task)
            for t in tasks:
                t.cancel()
            if self.strategy_log is not None:              # final flush, synchronous: it also runs when
                self.strategy_log.write(self.strategy_log.take())   # run() itself is cancelled (Ctrl-C)
            for t in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
