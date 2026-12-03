# Adapted from Polymarket-5min-Crypto-Bot tests/test_config.py (copied 2026-12-02)
"""view/config.py: the repo's config.yaml loads; every rule is enforced; result is immutable."""

from __future__ import annotations

import dataclasses
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from view.config import ConfigError, load_config, parse_config


def _set(raw: dict, dotted: str, value) -> None:
    *path, last = dotted.split(".")
    node = raw
    for part in path:
        node = node[int(part)] if isinstance(node, list) else node[part]
    if isinstance(node, list):
        node[int(last)] = value
    else:
        node[last] = value


def _drop(raw: dict, dotted: str) -> None:
    *path, last = dotted.split(".")
    node = raw
    for part in path:
        node = node[part]
    del node[last]


# ----------------------------------------------------------------- the real file


def test_repo_config_loads(cfg) -> None:
    assert list(cfg.assets) == ["BTC", "ETH", "SOL", "XRP"]
    assert {a: c.index for a, c in cfg.assets.items()} == {
        "BTC": "BRTI", "ETH": "ETHUSD_RTI", "SOL": "SOLUSD_RTI", "XRP": "XRPUSD_RTI"}
    assert {a: c.decimals for a, c in cfg.assets.items()} == {"BTC": 2, "ETH": 2, "SOL": 4, "XRP": 5}
    assert cfg.assets["BTC"].pm_symbol == "btc" and cfg.assets["BTC"].price_asset == "crypto:btc"
    assert cfg.assets["BTC"].venues["kraken"] == "BTC/USD"
    assert cfg.rest.min_interval_s >= 3 and cfg.rest.list_repeat_guard_s >= 60
    assert cfg.server.port == 8787 and cfg.server.push_hz <= 5


def test_alert_levels_are_exact_decimals_sorted(cfg) -> None:
    prices = [lv.price for lv in cfg.alerts.levels]
    assert prices == [Decimal("0.88"), Decimal("0.91"), Decimal("0.96")]
    assert all(type(p) is Decimal for p in prices)
    assert [lv.sound for lv in cfg.alerts.levels] == ["Tink", "Glass", "Hero"]


def test_clock_alerts_match_claude_md(cfg) -> None:
    assert [(c.at_s, c.say) for c in cfg.alerts.clock] == [
        (0, "New window"), (120, "Risk window"), (160, "Safe window"), (210, "Thirty seconds"),
        (240, "Stop. Averaging minute.")]
    p = cfg.phases
    assert (p.risk_s, p.safe_s, p.last_call_s, p.averaging_s) == (120, 160, 210, 240)
    assert not hasattr(p, "entry_s")


def test_config_is_immutable(cfg) -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.rest.min_interval_s = 0.1                     # type: ignore[misc]
    with pytest.raises(TypeError):
        cfg.assets["DOGE"] = cfg.assets["BTC"]            # type: ignore[index]
    with pytest.raises(TypeError):
        cfg.assets["BTC"].venues["kraken"] = "X"          # type: ignore[index]
    assert isinstance(cfg.alerts.levels, tuple) and isinstance(cfg.spot.venues, tuple)


def test_no_trading_or_secret_settings_exist(cfg) -> None:
    names = {f.name for f in dataclasses.fields(cfg)}
    assert not names & {"live", "risk", "secrets", "orders", "trading"}


@pytest.mark.parametrize("section", ["risk", "secrets", "live"])
def test_trading_and_secret_sections_are_rejected(raw: dict, section: str) -> None:
    raw[section] = {"anything": 1}
    with pytest.raises(ConfigError, match="unknown keys"):
        parse_config(raw)


def test_load_config_errors(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(tmp_path / "missing.yaml")
    bad = tmp_path / "bad.yaml"
    bad.write_text("assets: [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(bad)


# ---------------------------------------------------------------- invalid values


@pytest.mark.parametrize(
    ("dotted", "value", "match"),
    [
        ("rest.min_interval_s", 2, "per 3 s"),                 # CLAUDE.md hard rule 4
        ("rest.min_interval_s", 0, "> 0"),
        ("rest.timeout_s", 120, "<= 60"),
        ("rest.rate_limit_pause_s", 5, ">= 15"),
        ("rest.list_repeat_guard_s", 30, "within 60 s"),       # CLAUDE.md hard rule 4
        ("rest.normal_max_wait_s", 1, "not be shorter"),
        ("settlement.window_seconds", 900, "300"),
        ("settlement.averaging_seconds", 30, "60"),
        ("settlement.tie_goes_to", "DOWN", "UP"),
        ("settlement.samples", 60.0, "60"),                    # a float is not the int 60
        ("book_ws.watchdog_s", 5, "exceed"),
        ("book_ws.max_clock_offset_s", 30, "signature tolerance"),
        ("book_ws.max_auth_failures", 0, "outside"),
        ("book_ws.subscribe_lead_s", 300, "shorter than a window"),
        ("spot.venues", ["coinbase", "binance"], "distinct values"),
        ("spot.venues", ["kraken", "kraken"], "distinct values"),
        ("spot.venues", [], "non-empty"),
        ("spot.watchdog_s", 3, "exceed"),
        ("spot.coinbase_resync_s", 30, "healthy_reset_s"),
        ("ws.backoff_base_s", 60, "backoff_cap_s"),
        ("price_to_beat.poll_s", 1, ">= 2 s"),
        ("price_to_beat.give_up_s", 90, "<= 60"),
        ("price_to_beat.give_up_s", 2, "exceed first_delay_s"),
        ("discovery.lookahead_min", 7, "outside"),
        ("discovery.lookahead_min", 62, "multiple of 5"),
        ("server.port", 80, "outside"),
        ("server.port", "8787", "integer"),
        ("server.push_hz", 10, "outside"),
        ("phases.averaging_s", 230, "240"),
        ("phases.risk_s", 170, "risk_s < safe_s"),            # risk after safe
        ("phases.safe_s", 120, "risk_s < safe_s"),            # equal to risk
        ("phases.safe_s", 220, "safe_s < last_call_s"),       # after last call
        ("phases.last_call_s", 250, "last_call_s < averaging_s"),
        ("phases.risk_s", 0, "outside"),
        ("phases.risk_s", 300, "outside"),
        ("alerts.max_late_s", 0, "> 0"),
        ("alerts.outputs.voice", "yes", "true or false"),
        ("assets.BTC.decimals", -1, "outside"),
        ("assets.BTC.index", "", "non-empty"),
        ("assets.ETH.pm_symbol", "btc", "distinct"),
    ],
)
def test_invalid_values_are_rejected(raw: dict, dotted: str, value, match: str) -> None:
    _set(raw, dotted, value)
    with pytest.raises(ConfigError, match=match):
        parse_config(raw)


@pytest.mark.parametrize(
    ("value", "match"),
    [
        (0.91, "quoted string"),        # a YAML float is refused: floats are not exact
        (1, "quoted string"),
        ("abc", "not a number"),
        ("1.00", "between 0 and 1"),
        ("0", "between 0 and 1"),
        ("-0.5", "between 0 and 1"),
        ("NaN", "between 0 and 1"),
    ],
)
def test_level_price_must_be_an_exact_string_in_range(raw: dict, value, match: str) -> None:
    raw["alerts"]["levels"][1]["price"] = value
    with pytest.raises(ConfigError, match=match):
        parse_config(raw)


def test_level_prices_are_sorted_even_if_written_out_of_order(raw: dict) -> None:
    raw["alerts"]["levels"].reverse()
    cfg = parse_config(raw)
    assert [str(lv.price) for lv in cfg.alerts.levels] == ["0.88", "0.91", "0.96"]


def test_duplicate_levels_rejected(raw: dict) -> None:
    raw["alerts"]["levels"][2]["price"] = "0.880"        # equal value, different text
    with pytest.raises(ConfigError, match="distinct"):
        parse_config(raw)


@pytest.mark.parametrize("sound", ["../../etc/passwd", "/System/Library/Sounds/Glass.aiff", "Glass.aiff",
                                   "Glass; rm -rf", "", 7])
def test_sound_must_be_a_plain_name(raw: dict, sound) -> None:
    raw["alerts"]["levels"][0]["sound"] = sound
    with pytest.raises(ConfigError, match="sound name"):
        parse_config(raw)


@pytest.mark.parametrize(
    ("clock", "match"),
    [
        ([{"at_s": 300, "say": "x"}], "outside"),
        ([{"at_s": -1, "say": "x"}], "outside"),
        ([{"at_s": 10, "say": "a"}, {"at_s": 10, "say": "b"}], "distinct"),
        ([{"at_s": 10, "say": "line\nbreak"}], "printable"),
        ([{"at_s": 10, "say": "x" * 61}], "printable"),
        ([{"at_s": 10, "say": ""}], "non-empty"),
        ([{"at_s": 10}], "missing keys"),
    ],
)
def test_clock_alerts_validated(raw: dict, clock, match: str) -> None:
    raw["alerts"]["clock"] = clock
    with pytest.raises(ConfigError, match=match):
        parse_config(raw)


def test_clock_alerts_may_be_empty(raw: dict) -> None:
    raw["alerts"]["clock"] = []
    assert parse_config(raw).alerts.clock == ()


@pytest.mark.parametrize("dotted", ["rest.timeout_s", "alerts.outputs", "server", "assets.BTC.venues",
                                    "book_ws.max_auth_failures", "phases.risk_s", "phases.safe_s", "strategy",
                                    "strategy.z_hold", "strategy.stake_usd"])
def test_missing_keys_rejected(raw: dict, dotted: str) -> None:
    _drop(raw, dotted)
    with pytest.raises(ConfigError, match="missing keys"):
        parse_config(raw)


@pytest.mark.parametrize("dotted", ["rest", "server", "alerts.outputs", "assets.BTC", "strategy"])
def test_unknown_keys_rejected(raw: dict, dotted: str) -> None:
    node = raw
    for part in dotted.split("."):
        node = node[part]
    node["typo_key"] = 1
    with pytest.raises(ConfigError, match="unknown keys"):
        parse_config(raw)


def test_asset_missing_a_spot_venue_symbol_rejected(raw: dict) -> None:
    del raw["assets"]["SOL"]["venues"]["bitstamp"]
    with pytest.raises(ConfigError, match="no symbol for spot venue"):
        parse_config(raw)


def test_unknown_asset_venue_rejected(raw: dict) -> None:
    raw["assets"]["SOL"]["venues"]["binance"] = "SOLUSDT"
    with pytest.raises(ConfigError, match="unknown venues"):
        parse_config(raw)


def test_dropping_a_venue_from_spot_is_allowed(raw: dict) -> None:
    raw["spot"]["venues"] = ["coinbase", "kraken"]
    assert parse_config(raw).spot.venues == ("coinbase", "kraken")


def test_top_level_must_be_a_mapping() -> None:
    with pytest.raises(ConfigError, match="expected a mapping"):
        parse_config(yaml.safe_load("- a\n- b\n"))


# -------------------------------------------------------------- alerts.voice


def test_voice_defaults(cfg) -> None:
    v = cfg.alerts.voice
    assert v.rate == 260
    assert dict(v.pronounce) == {"BTC": "B T C", "ETH": "eth", "SOL": "sol", "XRP": "X R P"}
    with pytest.raises(TypeError):
        v.pronounce["BTC"] = "bitcoin"                       # type: ignore[index]


@pytest.mark.parametrize(("change", "match"), [
    ({"rate": 50}, "outside"),
    ({"rate": 1000}, "outside"),
    ({"rate": "fast"}, "integer"),
    ({"pronounce": {"BTC": "b", "ETH": "e", "SOL": "s"}}, "exactly one entry per asset"),          # XRP missing
    ({"pronounce": {"BTC": "b", "ETH": "e", "SOL": "s", "XRP": "x", "DOGE": "d"}}, "exactly one entry"),
    ({"pronounce": {"BTC": "", "ETH": "e", "SOL": "s", "XRP": "x"}}, "non-empty"),
    ({"pronounce": {"BTC": "-v Alex", "ETH": "e", "SOL": "s", "XRP": "x"}}, "not starting with '-'"),
    ({"pronounce": {"BTC": "b\nc", "ETH": "e", "SOL": "s", "XRP": "x"}}, "printable"),
    ({"pronounce": {"BTC": "b" * 31, "ETH": "e", "SOL": "s", "XRP": "x"}}, "at most 30"),
    ({"pronounce": ["btc"]}, "mapping"),
])
def test_voice_is_validated(raw: dict, change: dict, match: str) -> None:
    raw["alerts"]["voice"].update(change)
    with pytest.raises(ConfigError, match=match):
        parse_config(raw)


def test_voice_block_is_required(raw: dict) -> None:
    del raw["alerts"]["voice"]
    with pytest.raises(ConfigError, match="missing keys"):
        parse_config(raw)


@pytest.mark.parametrize("name", ["B-TC", "../x", "BTC USD", "₿"])
def test_asset_names_must_be_letters_and_digits(raw: dict, name: str) -> None:
    raw["assets"][name] = raw["assets"].pop("BTC")
    with pytest.raises(ConfigError, match="letters and digits"):
        parse_config(raw)


def test_old_entry_phase_key_is_rejected(raw: dict) -> None:
    raw["phases"]["entry_s"] = 90
    with pytest.raises(ConfigError, match="unknown keys"):
        parse_config(raw)


# -------------------------------------------------------------- risk_indicator


def test_risk_indicator_defaults(cfg) -> None:
    r = cfg.risk_indicator
    assert (r.lookback_s, r.min_samples, r.low_min, r.medium_min) == (30, 10, Decimal("0.90"), Decimal("0.75"))


@pytest.mark.parametrize(("change", "match"), [
    ({"low_min": 0.9}, "quoted string"),
    ({"medium_min": "0.95"}, "medium_min < low_min"),
    ({"min_samples": 40}, "cannot exceed lookback_s"),
    ({"lookback_s": 2}, "outside"),
    ({"min_samples": 1}, "outside"),
])
def test_risk_indicator_is_validated(raw: dict, change: dict, match: str) -> None:
    raw["risk_indicator"].update(change)
    with pytest.raises(ConfigError, match=match):
        parse_config(raw)


def test_trading_risk_section_is_still_rejected(raw: dict) -> None:
    """The indicator is named risk_indicator on purpose: a section called `risk` (the bot's
    stake limits) must stay impossible in phase 1."""
    raw["risk"] = {"max_stake_per_order_usd": 10}
    with pytest.raises(ConfigError, match="unknown keys"):
        parse_config(raw)


# -------------------------------------------------------------- strategy


def test_strategy_defaults(cfg) -> None:
    s = cfg.strategy
    D = Decimal
    assert (s.z_go, s.z_hold, s.z_watch) == (D("2.5"), D("2.3"), D("2.0"))
    assert (s.ask_min, s.ask_max, s.avoid_band) == (D("0.85"), D("0.98"), (D("0.80"), D("0.85")))
    assert (s.min_seconds_left, s.sigma_lookback_s, s.min_sigma_history_s, s.trend_lookback_s) == (20, 300, 120, 10)
    assert s.stake_usd == D("5")
    assert all(type(v) is Decimal for v in (s.z_go, s.z_hold, s.z_watch, s.ask_min, s.ask_max, s.stake_usd,
                                             *s.avoid_band))


@pytest.mark.parametrize(("change", "match"), [
    ({"z_go": 2.5}, "quoted string"),
    ({"stake_usd": 5}, "quoted string"),
    ({"z_watch": "abc"}, "not a number"),
    ({"z_hold": "-1"}, "positive"),
    ({"z_hold": "2.6"}, "z_watch < z_hold < z_go"),
    ({"z_watch": "2.3"}, "z_watch < z_hold < z_go"),
    ({"ask_min": "0.98"}, "ask_min < ask_max"),
    ({"ask_max": "1"}, "between 0 and 1"),
    ({"avoid_band": ["0.80", "0.86"]}, "must not overlap"),
    ({"avoid_band": ["0.85", "0.80"]}, "must not overlap"),
    ({"avoid_band": ["0.80"]}, "two prices"),
    ({"avoid_band": [0.8, 0.85]}, "quoted string"),
    ({"min_sigma_history_s": 300}, "below sigma_lookback_s"),
    ({"min_seconds_left": 300}, "outside"),
    ({"trend_lookback_s": 0}, "outside"),
    ({"stake_usd": "100000"}, "display text only"),
])
def test_strategy_is_validated(raw: dict, change: dict, match: str) -> None:
    raw["strategy"].update(change)
    with pytest.raises(ConfigError, match=match):
        parse_config(raw)


def test_go_alert_settings(cfg, raw: dict) -> None:
    assert (cfg.strategy.go_sound, cfg.strategy.alert_fading) == ("sounds/reload-gun-sound_CpHCnmK.mp3", False)
    assert cfg.strategy.go_sound_gap_ms == 490
    for change, match in (({"go_sound": "../evil"}, "sound name"), ({"alert_fading": "yes"}, "true or false")):
        bad = __import__("copy").deepcopy(raw)
        bad["strategy"].update(change)
        with pytest.raises(ConfigError, match=match):
            parse_config(bad)



@pytest.mark.parametrize("value", ["Submarine", "sounds/a_b-1.mp3", "sounds/go.WAV".lower(), "sounds/x.aiff"])
def test_go_sound_accepts_a_name_or_a_file_in_sounds(raw: dict, value: str) -> None:
    raw["strategy"]["go_sound"] = value
    assert parse_config(raw).strategy.go_sound == value


@pytest.mark.parametrize("value", ["../x.mp3", "/abs/x.mp3", "sounds/../x.mp3", "sounds/sub/x.mp3", "sounds/x.exe",
                                   "sounds/.mp3", "sounds/x..mp3", "other/x.mp3", 5, None])
def test_go_sound_rejects_anything_else(raw: dict, value) -> None:
    raw["strategy"]["go_sound"] = value
    with pytest.raises(ConfigError, match="go_sound"):
        parse_config(raw)


@pytest.mark.parametrize(("gap", "ok"), [(0, True), (1000, True), (-1, False), (1001, False), (2.5, False)])
def test_go_sound_gap_bounds(raw: dict, gap, ok: bool) -> None:
    raw["strategy"]["go_sound_gap_ms"] = gap
    if ok:
        assert parse_config(raw).strategy.go_sound_gap_ms == gap
    else:
        with pytest.raises(ConfigError, match="go_sound_gap_ms"):
            parse_config(raw)
