"""Alert rules as PURE functions: no I/O, no clock reads, no randomness.

Everything they need (prices, the current time, the feed's connection count) is passed
in, and they return a NEW state plus the alerts to fire. That makes every rule below a
plain input -> output test. view/notify.py turns the returned alerts into sound, speech
and notifications.

Price levels (CLAUDE.md "Alerts"), per (coin, side), price = best ASK of that side:
- Fire when the ask crosses UPWARD: last valid ask below the level, current at or above.
- At most once per (window, coin, side, level). A new window starts from scratch.
- The first valid ask of a window is a silent BASELINE: levels it already reached count
  as fired, silently. This covers startup mid-window.
- A missing/stale/empty book (ask None) is a gap, not "below": the state is kept and
  the next valid ask is compared with the last valid one, so a crossing that happens
  during a short stale gap still fires.
- A markets-WebSocket RECONNECT (the feed's ``connects`` count changed) re-baselines
  silently: levels reached at the new baseline count as fired. Levels that already
  fired in this window STAY fired, whatever happened in between.

Clock (seconds into the 5-minute window): fire each configured offset when the time
crosses it between two ticks, including the wrap from ~299 s to the next window's 0 s.
Each (window, offset) fires at most once. The first tick is a silent baseline (no
alert for offsets already passed at startup). A crossing noticed more than
``max_late_s`` late (e.g. the Mac slept) is skipped, never announced late. A clock
that jumps backwards, or forward by more than ``MAX_TICK_GAP_MS``, re-baselines silently.

GO (strategy indicator, view/strategy.py), per coin, evaluated on the tick:
- Fire when the coin's state CHANGES to GO, at most once per (window, coin, side): a GO
  that drops and returns in the same window is silent; the other side is its own alert.
- Silent baseline like the levels: the first assessment that is not NO DATA after start,
  or after a markets-WebSocket reconnect (``connects`` changed), counts a GO as fired,
  silently. NO DATA is a gap (no fire, no re-baseline). A new window does NOT baseline
  (the app was watching), but the fired set resets.
- Fading (optional, off by default): the side that was GO on the previous evaluation now
  has z below ``z_hold`` (a leader flip counts: that side's z is negative). GO lost to
  the ask band, the 20 s cut-off with z still >= z_hold, or NO DATA is not fading.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from view.config import ClockAlert, LevelAlert
from view.strategy import GO as STATE_GO
from view.strategy import NO_DATA as STATE_NO_DATA

UP, DOWN = "Up", "Down"
SIDES = (UP, DOWN)
WINDOW_MS = 300_000
MAX_TICK_GAP_MS = 600_000        # a jump of more than 10 min between ticks: re-baseline, no alerts
_HUNDRED = Decimal(100)


# ------------------------------------------------------------------ price levels


@dataclass(frozen=True)
class SideState:
    """Level state of one (coin, side) inside one window."""

    window_open_ms: int
    last_ask: Decimal | None            # last VALID ask in this window; None = no baseline yet
    fired: frozenset[Decimal]           # levels done in this window (fired or silently reached)
    connects: int                       # feed connection count the baseline belongs to


@dataclass(frozen=True)
class LevelEvent:
    coin: str
    side: str
    level: Decimal
    ask: Decimal
    sound: str
    window_open_ms: int

    @property
    def message(self) -> str:
        """Spoken text, e.g. "ETH Up 91" (0.91 -> 91; 0.885 -> 88.5)."""
        return f"{self.coin} {self.side} {level_label(self.level)}"


def level_label(level: Decimal) -> str:
    """0.91 -> "91", 0.885 -> "88.5": the level in cents, without trailing zeros."""
    cents = (level * _HUNDRED).normalize()
    return format(cents, "f")


def spoken_phrase(coin: str, side: str, level: Decimal, pronounce: Mapping[str, str]) -> str:
    """What is SAID for a level alert, e.g. ("SOL", "Up", 0.88) -> "sol up 88". The coin is
    said as configured (alerts.voice.pronounce); the side is lower case."""
    return f"{pronounce[coin]} {side.lower()} {level_label(level)}"


def phrase_key(coin: str, side: str, level: Decimal) -> str:
    """File stem of the pre-rendered phrase, e.g. "sol_up_88" (88.5 -> "sol_up_88_5").
    Built only from config values: asset names are letters/digits, sides are fixed."""
    return f"{coin.lower()}_{side.lower()}_{level_label(level).replace('.', '_')}"


def clock_key(at_s: int) -> str:
    """File stem of a pre-rendered clock message, e.g. "clock_210"."""
    return f"clock_{int(at_s)}"


def valid_ask(ask: Decimal | None) -> Decimal | None:
    """An ask is usable only if it is a real price in (0, 1]; anything else is a gap."""
    if ask is None or not ask.is_finite() or not Decimal(0) < ask <= Decimal(1):
        return None
    return ask


def update_side(state: SideState | None, *, coin: str, side: str, window_open_ms: int, ask: Decimal | None,
                connects: int, levels: Sequence[LevelAlert]) -> tuple[SideState | None, list[LevelEvent]]:
    """One observation for one (coin, side). Returns (new state, alerts to fire)."""
    if state is None or state.window_open_ms != window_open_ms:
        state = SideState(window_open_ms, None, frozenset(), connects)      # new window: start over
    ask = valid_ask(ask)
    if ask is None:
        return state, []                                                    # gap: keep everything
    reached = frozenset(lv.price for lv in levels if ask >= lv.price)
    if state.last_ask is None or state.connects != connects:
        # Baseline (first valid ask of the window, or first after a reconnect): silent.
        return SideState(window_open_ms, ask, state.fired | reached, connects), []
    events = [LevelEvent(coin, side, lv.price, ask, lv.sound, window_open_ms)
              for lv in levels
              if state.last_ask < lv.price <= ask and lv.price not in state.fired]
    fired = state.fired | {e.level for e in events}
    return SideState(window_open_ms, ask, fired, connects), events


@dataclass(frozen=True)
class SideObservation:
    coin: str
    side: str
    window_open_ms: int
    ask: Decimal | None


def update_levels(states: Mapping[tuple[str, str], SideState], observations: Iterable[SideObservation], *,
                  connects: int, levels: Sequence[LevelAlert]
                  ) -> tuple[dict[tuple[str, str], SideState], list[LevelEvent]]:
    """Apply one tick's observations for every (coin, side). Pure: returns a new dict."""
    out = dict(states)
    events: list[LevelEvent] = []
    for ob in observations:
        new, fired = update_side(out.get((ob.coin, ob.side)), coin=ob.coin, side=ob.side,
                                 window_open_ms=ob.window_open_ms, ask=ob.ask, connects=connects, levels=levels)
        if new is not None:
            out[(ob.coin, ob.side)] = new
        events.extend(fired)
    return out, events


# ------------------------------------------------------------------------- clock


@dataclass(frozen=True)
class ClockState:
    last_ms: int | None = None                       # time of the previous tick; None = no baseline
    fired: frozenset[tuple[int, int]] = frozenset()  # (window_open_ms, at_s) already handled


@dataclass(frozen=True)
class ClockEvent:
    window_open_ms: int
    at_s: int
    say: str
    late_ms: int                                     # how long after the exact instant it was noticed


def update_clock(state: ClockState, now_ms: int, alerts: Sequence[ClockAlert], *,
                 max_late_s: float) -> tuple[ClockState, list[ClockEvent], list[ClockEvent]]:
    """One tick. Returns (new state, alerts to fire, crossings skipped as too late)."""
    if state.last_ms is None or now_ms < state.last_ms or now_ms - state.last_ms > MAX_TICK_GAP_MS:
        return ClockState(now_ms, _recent(state.fired, now_ms)), [], []     # silent (re-)baseline
    fire: list[ClockEvent] = []
    late: list[ClockEvent] = []
    fired = set(state.fired)
    first_window = state.last_ms - state.last_ms % WINDOW_MS
    for w in range(first_window, now_ms - now_ms % WINDOW_MS + 1, WINDOW_MS):
        for a in alerts:
            t = w + a.at_s * 1000
            if not state.last_ms < t <= now_ms or (w, a.at_s) in fired:
                continue
            fired.add((w, a.at_s))
            ev = ClockEvent(w, a.at_s, a.say, now_ms - t)
            (fire if ev.late_ms <= max_late_s * 1000 else late).append(ev)
    return ClockState(now_ms, _recent(frozenset(fired), now_ms)), fire, late


def _recent(fired: frozenset[tuple[int, int]], now_ms: int) -> frozenset[tuple[int, int]]:
    """Keep only the current and previous windows' entries (the set never grows)."""
    return frozenset(k for k in fired if k[0] >= now_ms - now_ms % WINDOW_MS - WINDOW_MS)



# --------------------------------------------------------------------------- GO

GO_KIND, FADING_KIND = "go", "fading"


@dataclass(frozen=True)
class GoEvent:
    coin: str
    side: str
    kind: str                           # "go" or "fading"
    z: Decimal | None                   # that side's z (negative after a leader flip)
    ask: Decimal | None                 # that side's ask, when known
    window_open_ms: int

    @property
    def message(self) -> str:
        """Display text, e.g. "BTC Up GO", "SOL Down fading"."""
        return f"{self.coin} {self.side} {'GO' if self.kind == GO_KIND else 'fading'}"


def go_phrase(coin: str, side: str, pronounce: Mapping[str, str]) -> str:
    """What is SAID for a GO: "[coin] go [up/down]", e.g. "B T C go up"."""
    return f"{pronounce[coin]} go {side.lower()}"


def fading_phrase(coin: str, side: str, pronounce: Mapping[str, str]) -> str:
    """What is SAID for a fading GO: "[coin] fading [up/down]", e.g. "sol fading up"."""
    return f"{pronounce[coin]} fading {side.lower()}"


def go_key(coin: str, side: str) -> str:
    return f"go_{coin.lower()}_{side.lower()}"


def fading_key(coin: str, side: str) -> str:
    return f"fading_{coin.lower()}_{side.lower()}"


@dataclass(frozen=True)
class GoState:
    """GO alert state of one coin inside one window."""

    window_open_ms: int
    fired: frozenset[tuple[str, str]]   # (kind, side) done in this window (fired or baseline)
    prev_go_side: str | None            # side that was GO on the previous evaluation
    baselined: bool                     # a non-NO-DATA assessment was seen since start/reconnect
    connects: int                       # feed connection count the baseline belongs to


def update_go(state: GoState | None, *, coin: str, window_open_ms: int, assessment, connects: int,
              z_hold: Decimal, fading: bool) -> tuple[GoState, list[GoEvent]]:
    """One strategy assessment for one coin (``view.strategy.Assessment``). Returns the new
    state and the GO / fading alerts to fire."""
    if state is None:
        state = GoState(window_open_ms, frozenset(), None, False, connects)
    elif state.window_open_ms != window_open_ms:                     # new window: fired set resets
        state = GoState(window_open_ms, frozenset(), None, state.baselined, state.connects)
    if state.connects != connects:                                   # reconnect: next real view is a baseline
        state = GoState(window_open_ms, state.fired, None, False, connects)
    a = assessment
    if a is None or a.state == STATE_NO_DATA or a.side is None:
        return GoState(window_open_ms, state.fired, None, state.baselined, connects), []   # gap
    is_go = a.state == STATE_GO
    if not state.baselined:                                          # silent baseline
        fired = state.fired | ({(GO_KIND, a.side)} if is_go else set())
        return GoState(window_open_ms, fired, a.side if is_go else None, True, connects), []
    fired = set(state.fired)
    events: list[GoEvent] = []
    prev = state.prev_go_side
    if fading and prev is not None and (not is_go or a.side != prev) and a.z is not None:
        z_prev = a.z if a.side == prev else -a.z                     # the old side's z
        if z_prev < z_hold and (FADING_KIND, prev) not in fired:
            fired.add((FADING_KIND, prev))
            events.append(GoEvent(coin, prev, FADING_KIND, z_prev, a.ask if a.side == prev else None,
                                  window_open_ms))
    if is_go and (GO_KIND, a.side) not in fired:
        fired.add((GO_KIND, a.side))
        events.append(GoEvent(coin, a.side, GO_KIND, a.z, a.ask, window_open_ms))
    return GoState(window_open_ms, frozenset(fired), a.side if is_go else None, True, connects), events
