# Adapted from Polymarket-5min-Crypto-Bot bot/config.py (copied 2026-12-02)
"""Load and validate config.yaml.

- Every value is validated; unknown keys are rejected, so typos fail loudly
  instead of silently using a default.
- The loaded config is deeply immutable: dataclasses are frozen, every mapping is a
  MappingProxyType over a private copy, and every sequence is a tuple.
- Phase 1 is read-only: there is no LIVE switch, no risk/stake section and no
  credentials path here (the key file location is fixed in view/credentials.py).
  ``strategy.stake_usd`` is DISPLAY TEXT for the page ("Stake $5 flat"); nothing reads
  it to size, place or limit anything.
- Alert levels are exact Decimals and must be written as quoted strings in YAML
  ("0.91"), never as floats (CLAUDE.md hard rule 5).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.yaml"
KNOWN_VENUES = frozenset({"coinbase", "kraken", "bitstamp"})

REST_MIN_INTERVAL_FLOOR_S = 3.0    # CLAUDE.md hard rule 4: at most 1 keyless REST request per 3 s
REST_TIMEOUT_MAX_S = 60.0          # a larger deadline would let one hung request stall a loop
RATE_LIMIT_PAUSE_FLOOR_S = 15.0    # Cloudflare 1015 window measured at 10-15 s (2026-11-20)
LIST_REPEAT_GUARD_FLOOR_S = 60.0   # CLAUDE.md hard rule 4: never repeat a list URL within 60 s
SIGNATURE_TOLERANCE_S = 30.0       # docs: X-PM-Timestamp must be within 30 s of server time
PTB_POLL_FLOOR_S = 2.0             # market-rules.md 4.2: poll the price to beat at most every 2 s
PTB_GIVE_UP_MAX_S = 60.0           # ... and give up after 60 s
MAX_PUSH_HZ = 5                    # CLAUDE.md: page updates throttled to about 5 per second
MAX_MESSAGE_LEN = 60               # spoken / notified clock text
_SOUND_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")   # a built-in sound NAME, never a path
# strategy.go_sound may also name a local file directly inside sounds/ (checked again at startup)
_SOUND_FILE = re.compile(r"^sounds/[A-Za-z0-9_][A-Za-z0-9_.-]*\.(?:mp3|wav|aiff|aif|m4a|caf)$")


class ConfigError(ValueError):
    """Raised when config.yaml is missing, malformed or fails validation."""


# ------------------------------------------------------------------- dataclasses


@dataclass(frozen=True)
class AssetConfig:
    name: str                      # our name, e.g. "BTC"
    index: str                     # settlement index, e.g. "BRTI"
    decimals: int                  # expected priceDecimals (the market's own value wins)
    pm_symbol: str                 # assetPriceTerms.asset.symbol, e.g. "btc"
    price_asset: str               # Asset Prices API key, e.g. "crypto:btc"
    venues: Mapping[str, str]      # venue name -> that venue's symbol


@dataclass(frozen=True)
class SettlementConfig:
    window_seconds: int
    averaging_seconds: int
    samples: int
    tie_goes_to: str


@dataclass(frozen=True)
class RestConfig:
    min_interval_s: float
    timeout_s: float
    rate_limit_pause_s: float
    normal_max_wait_s: float
    list_repeat_guard_s: float


@dataclass(frozen=True)
class WsConfig:
    backoff_base_s: float
    backoff_cap_s: float
    healthy_reset_s: float


@dataclass(frozen=True)
class BookWsConfig:
    watchdog_s: float
    stale_s: float
    quiet_s: float
    subscribe_retry_s: float
    subscribe_lead_s: float
    max_clock_offset_s: float
    max_auth_failures: int
    auth_fail_min_span_s: float


@dataclass(frozen=True)
class SpotConfig:
    venues: tuple[str, ...]
    watchdog_s: float
    stale_s: float
    quiet_s: float
    coinbase_resync_s: float
    divergence_bp: float
    divergence_s: float


@dataclass(frozen=True)
class PriceToBeatConfig:
    first_delay_s: float
    poll_s: float
    give_up_s: float


@dataclass(frozen=True)
class DiscoveryConfig:
    lookahead_min: int


@dataclass(frozen=True)
class LevelAlert:
    price: Decimal                 # e.g. Decimal("0.91")
    sound: str                     # built-in sound name, e.g. "Glass"


@dataclass(frozen=True)
class ClockAlert:
    at_s: int                      # seconds into the window, 0-299
    say: str


@dataclass(frozen=True)
class OutputsConfig:
    sound: bool
    voice: bool
    notification: bool


@dataclass(frozen=True)
class VoiceConfig:
    rate: int                          # words per minute for `say -r`
    pronounce: Mapping[str, str]       # asset name -> how it is spoken, e.g. "SOL" -> "sol"


@dataclass(frozen=True)
class AlertsConfig:
    levels: tuple[LevelAlert, ...]     # sorted by price
    clock: tuple[ClockAlert, ...]      # sorted by at_s
    clock_sound: str
    max_late_s: float
    voice_queue_max: int
    voice: VoiceConfig
    outputs: OutputsConfig


@dataclass(frozen=True)
class RiskConfig:
    lookback_s: int                    # seconds of 1 s samples (current window only)
    min_samples: int                   # fewer than this: no level
    low_min: Decimal                   # p_eff >= low_min: Low
    medium_min: Decimal                # medium_min <= p_eff < low_min: Medium; below: High


@dataclass(frozen=True)
class StrategyConfig:
    z_go: Decimal                      # z >= this (and ask in band): GO
    z_hold: Decimal                    # once GO, stay GO while z >= this
    z_watch: Decimal                   # z below this: NO
    ask_min: Decimal                   # GO band for the leading side's ask: [ask_min, ask_max]
    ask_max: Decimal
    avoid_band: tuple[Decimal, Decimal]   # [low, high): NO
    min_seconds_left: int              # fewer seconds left: NO
    sigma_lookback_s: int              # seconds of 1 s spot returns used for sigma
    min_sigma_history_s: int           # fewer 1 s returns than this: NO DATA
    trend_lookback_s: int              # trend: z now vs z this many seconds ago
    stake_usd: Decimal                 # display text only
    go_sound: str                      # built-in sound name, or "sounds/<file>" (resolved at startup)
    go_sound_gap_ms: int               # sound starts this long after the GO phrase's speech ends
    alert_fading: bool                 # also announce "fading" (off by default)


@dataclass(frozen=True)
class PhasesConfig:
    risk_s: int                        # Wait 0-risk_s, then Risk window
    safe_s: int                        # Safe window
    last_call_s: int
    averaging_s: int


@dataclass(frozen=True)
class ServerConfig:
    port: int
    push_hz: int


@dataclass(frozen=True)
class Config:
    assets: Mapping[str, AssetConfig]
    settlement: SettlementConfig
    rest: RestConfig
    ws: WsConfig
    book_ws: BookWsConfig
    spot: SpotConfig
    price_to_beat: PriceToBeatConfig
    discovery: DiscoveryConfig
    alerts: AlertsConfig
    risk_indicator: RiskConfig
    strategy: StrategyConfig
    phases: PhasesConfig
    server: ServerConfig


# -------------------------------------------------------------------- validators


def _section(raw: Any, where: str, required: set[str], optional: set[str] = frozenset()) -> dict:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: expected a mapping, got {type(raw).__name__}")
    missing = required - raw.keys()
    if missing:
        raise ConfigError(f"{where}: missing keys {sorted(missing)}")
    unknown = raw.keys() - required - optional
    if unknown:
        raise ConfigError(f"{where}: unknown keys {sorted(unknown)}")
    return raw


def _int(value: Any, where: str, *, minimum: int = 1, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{where}: expected an integer, got {value!r}")
    if value < minimum or (maximum is not None and value > maximum):
        raise ConfigError(f"{where}: {value} is outside [{minimum}, {maximum}]")
    return value


def _pos_num(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{where}: expected a number, got {value!r}")
    if not value > 0:
        raise ConfigError(f"{where}: must be > 0, got {value!r}")
    return float(value)


def _nonneg_num(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{where}: expected a number, got {value!r}")
    if not value >= 0:
        raise ConfigError(f"{where}: must be >= 0, got {value!r}")
    return float(value)


def _bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{where}: expected true or false, got {value!r}")
    return value


def _str(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: expected a non-empty string, got {value!r}")
    return value


def _exact(value: Any, expected: Any, where: str) -> Any:
    if value != expected or type(value) is not type(expected):
        raise ConfigError(f"{where}: must be {expected!r} (market-rules.md section 2), got {value!r}")
    return value


def _price(value: Any, where: str) -> Decimal:
    """A price strictly between 0 and 1, given as a quoted string (never a float)."""
    if not isinstance(value, str):
        raise ConfigError(f"{where}: write the price as a quoted string, e.g. \"0.91\" (got {value!r}); "
                          "floats are not exact")
    try:
        d = Decimal(value.strip())
    except InvalidOperation as exc:
        raise ConfigError(f"{where}: not a number: {value!r}") from exc
    if not d.is_finite() or not Decimal(0) < d < Decimal(1):
        raise ConfigError(f"{where}: must be between 0 and 1 (exclusive), got {value!r}")
    return d


def _decimal_str(value: Any, where: str) -> Decimal:
    """A positive exact decimal written as a quoted string, e.g. "2.5" (never a float)."""
    if not isinstance(value, str):
        raise ConfigError(f"{where}: write the value as a quoted string, e.g. \"2.5\" (got {value!r}); "
                          "floats are not exact")
    try:
        d = Decimal(value.strip())
    except InvalidOperation as exc:
        raise ConfigError(f"{where}: not a number: {value!r}") from exc
    if not d.is_finite() or not d > 0:
        raise ConfigError(f"{where}: must be a positive number, got {value!r}")
    return d


def _sound(value: Any, where: str) -> str:
    """A built-in macOS sound NAME (letters/digits), so it can never become a path."""
    if not isinstance(value, str) or not _SOUND_NAME.match(value):
        raise ConfigError(f"{where}: expected a sound name like 'Glass' (letters and digits only), got {value!r}")
    return value


def _go_sound(value: Any, where: str) -> str:
    """A built-in sound name, or "sounds/<file>.<audio ext>" (no other folder, no "..")."""
    if isinstance(value, str) and (_SOUND_NAME.match(value) or (_SOUND_FILE.match(value) and ".." not in value)):
        return value
    raise ConfigError(f"{where}: expected a sound name like 'Submarine' or a file like 'sounds/go.mp3' "
                      f"(directly inside sounds/, audio extension), got {value!r}")


def _message(value: Any, where: str) -> str:
    text = _str(value, where)
    if len(text) > MAX_MESSAGE_LEN or not text.isprintable():
        raise ConfigError(f"{where}: must be printable text of at most {MAX_MESSAGE_LEN} characters")
    return text


def _frozen_map(d: Mapping[str, Any]) -> Mapping[str, Any]:
    """Read-only view over a fresh copy, so neither caller nor YAML dict can mutate it."""
    return MappingProxyType(dict(d))


# ----------------------------------------------------------------------- parsing


def _parse_assets(raw: Any, spot_venues: tuple[str, ...]) -> Mapping[str, AssetConfig]:
    if not isinstance(raw, dict) or not raw:
        raise ConfigError("assets: expected a non-empty mapping")
    out: dict[str, AssetConfig] = {}
    for name, body in raw.items():
        where = f"assets.{name}"
        if not isinstance(name, str) or not name.isascii() or not name.isalnum():
            raise ConfigError(f"assets: names must be letters and digits (they become file names), got {name!r}")
        a = _section(body, where, {"index", "decimals", "pm_symbol", "price_asset", "venues"})
        venues = a["venues"]
        if not isinstance(venues, dict):
            raise ConfigError(f"{where}.venues: expected a mapping")
        unknown = venues.keys() - KNOWN_VENUES
        if unknown:
            raise ConfigError(f"{where}.venues: unknown venues {sorted(unknown)}")
        for v in spot_venues:
            if v not in venues:
                raise ConfigError(f"{where}.venues: no symbol for spot venue {v!r}")
        out[name] = AssetConfig(
            name=name,
            index=_str(a["index"], f"{where}.index"),
            decimals=_int(a["decimals"], f"{where}.decimals", minimum=0, maximum=18),
            pm_symbol=_str(a["pm_symbol"], f"{where}.pm_symbol"),
            price_asset=_str(a["price_asset"], f"{where}.price_asset"),
            venues=_frozen_map({k: _str(v, f"{where}.venues.{k}") for k, v in venues.items()}),
        )
    symbols = [a.pm_symbol for a in out.values()]
    if len(set(symbols)) != len(symbols):
        raise ConfigError("assets: pm_symbol values must be distinct")
    return _frozen_map(out)


def _parse_settlement(raw: Any) -> SettlementConfig:
    s = _section(raw, "settlement", {"window_seconds", "averaging_seconds", "samples", "tie_goes_to"})
    return SettlementConfig(
        window_seconds=_exact(s["window_seconds"], 300, "settlement.window_seconds"),
        averaging_seconds=_exact(s["averaging_seconds"], 60, "settlement.averaging_seconds"),
        samples=_exact(s["samples"], 60, "settlement.samples"),
        tie_goes_to=_exact(s["tie_goes_to"], "UP", "settlement.tie_goes_to"),
    )


def _parse_rest(raw: Any) -> RestConfig:
    r = _section(raw, "rest", {"min_interval_s", "timeout_s", "rate_limit_pause_s", "normal_max_wait_s",
                               "list_repeat_guard_s"})
    interval = _pos_num(r["min_interval_s"], "rest.min_interval_s")
    if interval < REST_MIN_INTERVAL_FLOOR_S:
        raise ConfigError(f"rest.min_interval_s: must be >= {REST_MIN_INTERVAL_FLOOR_S:g} "
                          "(CLAUDE.md: at most 1 keyless REST request per 3 s)")
    timeout = _pos_num(r["timeout_s"], "rest.timeout_s")
    if timeout > REST_TIMEOUT_MAX_S:
        raise ConfigError(f"rest.timeout_s: must be <= {REST_TIMEOUT_MAX_S:g}")
    pause = _pos_num(r["rate_limit_pause_s"], "rest.rate_limit_pause_s")
    if pause < RATE_LIMIT_PAUSE_FLOOR_S:
        raise ConfigError(f"rest.rate_limit_pause_s: must be >= {RATE_LIMIT_PAUSE_FLOOR_S:g} "
                          "(Cloudflare's rate-limit window was measured at 10-15 s)")
    normal_wait = _pos_num(r["normal_max_wait_s"], "rest.normal_max_wait_s")
    if normal_wait < interval:
        raise ConfigError("rest.normal_max_wait_s must not be shorter than rest.min_interval_s")
    guard = _pos_num(r["list_repeat_guard_s"], "rest.list_repeat_guard_s")
    if guard < LIST_REPEAT_GUARD_FLOOR_S:
        raise ConfigError(f"rest.list_repeat_guard_s: must be >= {LIST_REPEAT_GUARD_FLOOR_S:g} "
                          "(CLAUDE.md: never repeat an identical list URL within 60 s)")
    return RestConfig(interval, timeout, pause, normal_wait, guard)


def _parse_ws(raw: Any) -> WsConfig:
    w = _section(raw, "ws", {"backoff_base_s", "backoff_cap_s", "healthy_reset_s"})
    cfg = WsConfig(
        backoff_base_s=_pos_num(w["backoff_base_s"], "ws.backoff_base_s"),
        backoff_cap_s=_pos_num(w["backoff_cap_s"], "ws.backoff_cap_s"),
        healthy_reset_s=_pos_num(w["healthy_reset_s"], "ws.healthy_reset_s"),
    )
    if cfg.backoff_base_s > cfg.backoff_cap_s:
        raise ConfigError("ws: backoff_base_s must not exceed backoff_cap_s")
    return cfg


def _parse_book_ws(raw: Any) -> BookWsConfig:
    b = _section(raw, "book_ws", {"watchdog_s", "stale_s", "quiet_s", "subscribe_retry_s", "subscribe_lead_s",
                                  "max_clock_offset_s", "max_auth_failures", "auth_fail_min_span_s"})
    cfg = BookWsConfig(
        watchdog_s=_pos_num(b["watchdog_s"], "book_ws.watchdog_s"),
        stale_s=_pos_num(b["stale_s"], "book_ws.stale_s"),
        quiet_s=_pos_num(b["quiet_s"], "book_ws.quiet_s"),
        subscribe_retry_s=_pos_num(b["subscribe_retry_s"], "book_ws.subscribe_retry_s"),
        subscribe_lead_s=_pos_num(b["subscribe_lead_s"], "book_ws.subscribe_lead_s"),
        max_clock_offset_s=_pos_num(b["max_clock_offset_s"], "book_ws.max_clock_offset_s"),
        max_auth_failures=_int(b["max_auth_failures"], "book_ws.max_auth_failures", maximum=100),
        auth_fail_min_span_s=_nonneg_num(b["auth_fail_min_span_s"], "book_ws.auth_fail_min_span_s"),
    )
    if cfg.watchdog_s <= cfg.stale_s:
        raise ConfigError("book_ws.watchdog_s must exceed book_ws.stale_s")
    if cfg.max_clock_offset_s >= SIGNATURE_TOLERANCE_S:
        raise ConfigError(f"book_ws.max_clock_offset_s must be below the exchange's "
                          f"{SIGNATURE_TOLERANCE_S:g} s signature tolerance")
    if cfg.subscribe_lead_s >= 300:
        raise ConfigError("book_ws.subscribe_lead_s must be shorter than a window (300 s)")
    return cfg


def _parse_spot(raw: Any, ws: WsConfig) -> SpotConfig:
    s = _section(raw, "spot", {"venues", "watchdog_s", "stale_s", "quiet_s", "coinbase_resync_s",
                               "divergence_bp", "divergence_s"})
    venues = s["venues"]
    if not isinstance(venues, list) or not venues:
        raise ConfigError("spot.venues: expected a non-empty list")
    if len(set(venues)) != len(venues) or not set(venues) <= KNOWN_VENUES:
        raise ConfigError(f"spot.venues: must be distinct values from {sorted(KNOWN_VENUES)}")
    cfg = SpotConfig(
        venues=tuple(venues),
        watchdog_s=_pos_num(s["watchdog_s"], "spot.watchdog_s"),
        stale_s=_pos_num(s["stale_s"], "spot.stale_s"),
        quiet_s=_pos_num(s["quiet_s"], "spot.quiet_s"),
        coinbase_resync_s=_pos_num(s["coinbase_resync_s"], "spot.coinbase_resync_s"),
        divergence_bp=_pos_num(s["divergence_bp"], "spot.divergence_bp"),
        divergence_s=_pos_num(s["divergence_s"], "spot.divergence_s"),
    )
    if cfg.watchdog_s <= cfg.stale_s:
        raise ConfigError("spot.watchdog_s must exceed spot.stale_s")
    if cfg.coinbase_resync_s < ws.healthy_reset_s:
        raise ConfigError("spot.coinbase_resync_s must be at least ws.healthy_reset_s")
    return cfg


def _parse_price_to_beat(raw: Any, rest: RestConfig) -> PriceToBeatConfig:
    p = _section(raw, "price_to_beat", {"first_delay_s", "poll_s", "give_up_s"})
    cfg = PriceToBeatConfig(
        first_delay_s=_nonneg_num(p["first_delay_s"], "price_to_beat.first_delay_s"),
        poll_s=_pos_num(p["poll_s"], "price_to_beat.poll_s"),
        give_up_s=_pos_num(p["give_up_s"], "price_to_beat.give_up_s"),
    )
    if cfg.poll_s < max(PTB_POLL_FLOOR_S, rest.min_interval_s):
        raise ConfigError("price_to_beat.poll_s must be >= 2 s and >= rest.min_interval_s")
    if cfg.give_up_s > PTB_GIVE_UP_MAX_S:
        raise ConfigError(f"price_to_beat.give_up_s must be <= {PTB_GIVE_UP_MAX_S:g} (market-rules.md 4.2)")
    if cfg.give_up_s <= cfg.first_delay_s:
        raise ConfigError("price_to_beat.give_up_s must exceed first_delay_s")
    return cfg


def _parse_discovery(raw: Any) -> DiscoveryConfig:
    d = _section(raw, "discovery", {"lookahead_min"})
    look = _int(d["lookahead_min"], "discovery.lookahead_min", minimum=10, maximum=720)
    if look % 5:
        raise ConfigError("discovery.lookahead_min must be a multiple of 5")
    return DiscoveryConfig(look)


VOICE_RATE_MIN, VOICE_RATE_MAX = 90, 720       # `say -r` words per minute
MAX_PRONOUNCE_LEN = 30


def _parse_voice(raw: Any, asset_names: tuple[str, ...]) -> VoiceConfig:
    v = _section(raw, "alerts.voice", {"rate", "pronounce"})
    p = v["pronounce"]
    if not isinstance(p, dict):
        raise ConfigError("alerts.voice.pronounce: expected a mapping of asset -> spoken text")
    if set(p) != set(asset_names):
        raise ConfigError(f"alerts.voice.pronounce: need exactly one entry per asset {sorted(asset_names)}, "
                          f"got {sorted(map(str, p))}")
    pronounce = {}
    for name in asset_names:
        text = _str(p[name], f"alerts.voice.pronounce.{name}")
        if len(text) > MAX_PRONOUNCE_LEN or not text.isprintable() or text.lstrip().startswith("-"):
            raise ConfigError(f"alerts.voice.pronounce.{name}: printable text of at most {MAX_PRONOUNCE_LEN} "
                              "characters, not starting with '-'")
        pronounce[name] = " ".join(text.split())
    return VoiceConfig(rate=_int(v["rate"], "alerts.voice.rate", minimum=VOICE_RATE_MIN, maximum=VOICE_RATE_MAX),
                       pronounce=_frozen_map(pronounce))


def _parse_alerts(raw: Any, window_s: int, asset_names: tuple[str, ...]) -> AlertsConfig:
    a = _section(raw, "alerts", {"levels", "clock", "clock_sound", "max_late_s", "voice_queue_max", "voice",
                                 "outputs"})
    if not isinstance(a["levels"], list) or not a["levels"]:
        raise ConfigError("alerts.levels: expected a non-empty list")
    levels = []
    for i, item in enumerate(a["levels"]):
        lv = _section(item, f"alerts.levels[{i}]", {"price", "sound"})
        levels.append(LevelAlert(_price(lv["price"], f"alerts.levels[{i}].price"),
                                 _sound(lv["sound"], f"alerts.levels[{i}].sound")))
    if len({lv.price for lv in levels}) != len(levels):
        raise ConfigError("alerts.levels: prices must be distinct")
    if not isinstance(a["clock"], list):
        raise ConfigError("alerts.clock: expected a list")
    clock = []
    for i, item in enumerate(a["clock"]):
        c = _section(item, f"alerts.clock[{i}]", {"at_s", "say"})
        clock.append(ClockAlert(_int(c["at_s"], f"alerts.clock[{i}].at_s", minimum=0, maximum=window_s - 1),
                                _message(c["say"], f"alerts.clock[{i}].say")))
    if len({c.at_s for c in clock}) != len(clock):
        raise ConfigError("alerts.clock: at_s values must be distinct")
    o = _section(a["outputs"], "alerts.outputs", {"sound", "voice", "notification"})
    return AlertsConfig(
        levels=tuple(sorted(levels, key=lambda lv: lv.price)),
        clock=tuple(sorted(clock, key=lambda c: c.at_s)),
        clock_sound=_sound(a["clock_sound"], "alerts.clock_sound"),
        max_late_s=_pos_num(a["max_late_s"], "alerts.max_late_s"),
        voice_queue_max=_int(a["voice_queue_max"], "alerts.voice_queue_max", maximum=50),
        voice=_parse_voice(a["voice"], asset_names),
        outputs=OutputsConfig(
            sound=_bool(o["sound"], "alerts.outputs.sound"),
            voice=_bool(o["voice"], "alerts.outputs.voice"),
            notification=_bool(o["notification"], "alerts.outputs.notification"),
        ),
    )


def _parse_risk(raw: Any, window_s: int) -> RiskConfig:
    r = _section(raw, "risk_indicator", {"lookback_s", "min_samples", "low_min", "medium_min"})
    cfg = RiskConfig(
        lookback_s=_int(r["lookback_s"], "risk_indicator.lookback_s", minimum=5, maximum=window_s),
        min_samples=_int(r["min_samples"], "risk_indicator.min_samples", minimum=2, maximum=window_s),
        low_min=_price(r["low_min"], "risk_indicator.low_min"),
        medium_min=_price(r["medium_min"], "risk_indicator.medium_min"),
    )
    if cfg.min_samples > cfg.lookback_s:
        raise ConfigError("risk_indicator.min_samples cannot exceed lookback_s (one sample per second)")
    if not cfg.medium_min < cfg.low_min:
        raise ConfigError("risk_indicator: need medium_min < low_min")
    return cfg


STRATEGY_KEYS = {"z_go", "z_hold", "z_watch", "ask_min", "ask_max", "avoid_band", "min_seconds_left",
                 "sigma_lookback_s", "min_sigma_history_s", "trend_lookback_s", "stake_usd", "go_sound",
                 "go_sound_gap_ms", "alert_fading"}
STAKE_MAX_USD = Decimal(10_000)        # a display label; a huge value is surely a typo


def _parse_strategy(raw: Any, window_s: int) -> StrategyConfig:
    s = _section(raw, "strategy", STRATEGY_KEYS)
    band = s["avoid_band"]
    if not isinstance(band, list) or len(band) != 2:
        raise ConfigError("strategy.avoid_band: expected a list of two prices [low, high]")
    cfg = StrategyConfig(
        z_go=_decimal_str(s["z_go"], "strategy.z_go"),
        z_hold=_decimal_str(s["z_hold"], "strategy.z_hold"),
        z_watch=_decimal_str(s["z_watch"], "strategy.z_watch"),
        ask_min=_price(s["ask_min"], "strategy.ask_min"),
        ask_max=_price(s["ask_max"], "strategy.ask_max"),
        avoid_band=(_price(band[0], "strategy.avoid_band[0]"), _price(band[1], "strategy.avoid_band[1]")),
        min_seconds_left=_int(s["min_seconds_left"], "strategy.min_seconds_left", minimum=0, maximum=window_s - 1),
        sigma_lookback_s=_int(s["sigma_lookback_s"], "strategy.sigma_lookback_s", minimum=3, maximum=2 * window_s),
        min_sigma_history_s=_int(s["min_sigma_history_s"], "strategy.min_sigma_history_s", minimum=2,
                                 maximum=2 * window_s),
        trend_lookback_s=_int(s["trend_lookback_s"], "strategy.trend_lookback_s", maximum=window_s - 1),
        stake_usd=_decimal_str(s["stake_usd"], "strategy.stake_usd"),
        go_sound=_go_sound(s["go_sound"], "strategy.go_sound"),
        go_sound_gap_ms=_int(s["go_sound_gap_ms"], "strategy.go_sound_gap_ms", minimum=0, maximum=1000),
        alert_fading=_bool(s["alert_fading"], "strategy.alert_fading"),
    )
    if not cfg.z_watch < cfg.z_hold < cfg.z_go:
        raise ConfigError("strategy: need z_watch < z_hold < z_go")
    if not cfg.ask_min < cfg.ask_max:
        raise ConfigError("strategy: need ask_min < ask_max")
    low, high = cfg.avoid_band
    if not low < high <= cfg.ask_min:
        raise ConfigError("strategy.avoid_band: need low < high <= ask_min (it must not overlap the GO band)")
    if not cfg.min_sigma_history_s < cfg.sigma_lookback_s:
        raise ConfigError("strategy: min_sigma_history_s must be below sigma_lookback_s")
    if cfg.stake_usd > STAKE_MAX_USD:
        raise ConfigError(f"strategy.stake_usd: at most {STAKE_MAX_USD} (display text only)")
    return cfg


def _parse_phases(raw: Any, settlement: SettlementConfig) -> PhasesConfig:
    p = _section(raw, "phases", {"risk_s", "safe_s", "last_call_s", "averaging_s"})
    window = settlement.window_seconds
    cfg = PhasesConfig(
        risk_s=_int(p["risk_s"], "phases.risk_s", minimum=1, maximum=window - 1),
        safe_s=_int(p["safe_s"], "phases.safe_s", minimum=1, maximum=window - 1),
        last_call_s=_int(p["last_call_s"], "phases.last_call_s", minimum=1, maximum=window - 1),
        averaging_s=_exact(p["averaging_s"], window - settlement.averaging_seconds, "phases.averaging_s"),
    )
    if not 0 < cfg.risk_s < cfg.safe_s < cfg.last_call_s < cfg.averaging_s < window:
        raise ConfigError(f"phases: need 0 < risk_s < safe_s < last_call_s < averaging_s < {window}")
    return cfg


def _parse_server(raw: Any) -> ServerConfig:
    s = _section(raw, "server", {"port", "push_hz"})
    return ServerConfig(
        port=_int(s["port"], "server.port", minimum=1024, maximum=65535),
        push_hz=_int(s["push_hz"], "server.push_hz", maximum=MAX_PUSH_HZ),
    )


TOP_KEYS = {"assets", "settlement", "rest", "ws", "book_ws", "spot", "price_to_beat", "discovery", "alerts",
            "risk_indicator", "strategy", "phases", "server"}


def parse_config(raw: Any) -> Config:
    """Validate an already-loaded YAML document and build a :class:`Config`."""
    top = _section(raw, "config.yaml", TOP_KEYS)
    settlement = _parse_settlement(top["settlement"])
    rest = _parse_rest(top["rest"])
    ws = _parse_ws(top["ws"])
    spot = _parse_spot(top["spot"], ws)
    assets = _parse_assets(top["assets"], spot.venues)
    return Config(
        assets=assets,
        settlement=settlement,
        rest=rest,
        ws=ws,
        book_ws=_parse_book_ws(top["book_ws"]),
        spot=spot,
        price_to_beat=_parse_price_to_beat(top["price_to_beat"], rest),
        discovery=_parse_discovery(top["discovery"]),
        alerts=_parse_alerts(top["alerts"], settlement.window_seconds, tuple(assets)),
        risk_indicator=_parse_risk(top["risk_indicator"], settlement.window_seconds),
        strategy=_parse_strategy(top["strategy"], settlement.window_seconds),
        phases=_parse_phases(top["phases"], settlement),
        server=_parse_server(top["server"]),
    )


def load_config(path: str | os.PathLike[str] = DEFAULT_CONFIG_PATH) -> Config:
    """Read config.yaml with yaml.safe_load and validate it. Reads no other file."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read {p}: {exc.strerror}") from exc
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{p}: invalid YAML: {exc}") from exc
    return parse_config(raw)
