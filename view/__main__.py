"""Entry point: ``python -m view [--port N] [--no-voice] [--test-alerts]``.

Startup order matters: the secret-scrubbing log formatter is installed FIRST, then
config.yaml is loaded, then the key; the key's scrubber is attached to the formatter
the moment the key is loaded, before anything can use it.

``--test-alerts`` plays every alert once and exits. It loads config.yaml only: it never
reads the key and never imports anything that talks to the network (exchange, feeds,
book feed), so it is safe to run at any time.

Exit codes: 0 clean stop (Ctrl-C), 2 configuration, key or port problem.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal

from view.logs import setup_logging

log = logging.getLogger("view")
TEST_PAUSE_S = 1.2          # gap between test sounds so they don't overlap


def _port(text: str) -> int:
    try:
        port = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a port number: {text!r}") from None
    if not 1024 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1024 and 65535")
    return port


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m view", description="Read-only Polymarket 5-minute trading view.")
    p.add_argument("--port", type=_port, help="local port (default: server.port in config.yaml)")
    p.add_argument("--no-voice", action="store_true", help="no spoken alerts this run")
    p.add_argument("--test-alerts", action="store_true",
                   help="play each alert once and exit (connects to nothing)")
    return p.parse_args(argv)


async def run_test_alerts(cfg, *, voice: bool, spawn=None, pause_s: float | None = None, sounds_dir=None) -> int:
    """The real alert sequence, as you would hear it live:
    1. pre-render every phrase (coin x side x level, and the clock messages);
    2. one price alert per level, rotating coin and side so each pronunciation is heard
       ("B T C up 88", "eth down 91", "sol up 96", ...): phrase, then level sound, plus
       its notification;
    3. the clock sound and each clock message;
    4. every GO phrase (each coin Up, then Down: "B T C go up", then the GO sound), and the
       fading phrases too when ``strategy.alert_fading`` is on.
    Deletes the pre-rendered files at the end. Imports nothing network-related."""
    from view.alerts import FADING_KIND, GO_KIND, SIDES, ClockEvent, GoEvent, LevelEvent

    from view.notify import Notifier

    pause = TEST_PAUSE_S if pause_s is None else pause_s
    a = cfg.alerts
    extra = {} if sounds_dir is None else {"sounds_dir": sounds_dir}
    notifier = Notifier(a, voice=voice, spawn=spawn, go_sound=cfg.strategy.go_sound,
                        fading=cfg.strategy.alert_fading, go_sound_gap_ms=cfg.strategy.go_sound_gap_ms, **extra)
    log.info("test alerts: outputs sound=%s voice=%s notification=%s (nothing connects to the network)",
             notifier.sound_on, notifier.voice_on, notifier.notify_on)
    try:
        await notifier.prepare(cfg.assets)
        coins = list(cfg.assets)
        for i, lv in enumerate(a.levels):
            coin, side = coins[i % len(coins)], SIDES[i % 2]
            ask = min(lv.price + Decimal("0.01"), Decimal(1))
            notifier.level_alert(LevelEvent(coin, side, lv.price, ask, lv.sound, 0))
            await notifier.drain()
            await asyncio.sleep(pause)
        for c in a.clock:
            notifier.clock_alert(ClockEvent(0, c.at_s, c.say, 0))
            await notifier.drain()
            await asyncio.sleep(pause)
        kinds = [GO_KIND] + ([FADING_KIND] if cfg.strategy.alert_fading else [])
        z, ask = cfg.strategy.z_go + Decimal("0.6"), cfg.strategy.ask_min + Decimal("0.06")
        for kind in kinds:
            for coin in coins:
                for side in SIDES:
                    ev = GoEvent(coin, side, kind, z, ask, 0)
                    (notifier.go_alert if kind == GO_KIND else notifier.fading_alert)(ev)
                    await notifier.drain()
                    await asyncio.sleep(pause)
    finally:
        await notifier.close()
    log.info("test alerts done")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    formatter = setup_logging()                      # FIRST: before config or the key is touched
    args = parse_args(argv)
    from view.config import ConfigError, load_config

    try:
        cfg = load_config()
    except ConfigError as exc:
        log.error("config.yaml: %s", exc)
        return 2
    if args.port is not None:
        cfg = replace(cfg, server=replace(cfg.server, port=args.port))
    if args.test_alerts:
        return asyncio.run(run_test_alerts(cfg, voice=not args.no_voice))
    try:
        return asyncio.run(run_live(cfg, formatter, voice=not args.no_voice))
    except KeyboardInterrupt:
        return 0


async def run_live(cfg, formatter, *, voice: bool) -> int:
    """Load the key, start the page server and the app; run until Ctrl-C."""
    from view import credentials
    from view.app import App
    from view.exchange import MarketDataConnector, PolymarketReader
    from view.notify import Notifier
    from view.server import PageServer

    try:
        creds = credentials.load_credentials()       # always ~/.config/pm5m-view/credentials.env
    except credentials.CredentialsError as exc:
        log.error("API key: %s", exc)
        log.error("expected %s (folder chmod 700, file chmod 600) with POLYMARKET_US_KEY_ID and "
                  "POLYMARKET_US_SECRET_KEY", credentials.CREDENTIALS_PATH)
        return 2
    connector = MarketDataConnector(creds)
    formatter.redactors.append(connector.redact)     # from here on every log line is scrubbed of the key
    r = cfg.rest
    reader = PolymarketReader(r.min_interval_s, timeout_s=r.timeout_s, normal_max_wait_s=r.normal_max_wait_s,
                              rate_limit_pause_s=r.rate_limit_pause_s, list_repeat_guard_s=r.list_repeat_guard_s)
    notifier = Notifier(cfg.alerts, voice=voice, go_sound=cfg.strategy.go_sound, fading=cfg.strategy.alert_fading,
                        go_sound_gap_ms=cfg.strategy.go_sound_gap_ms)
    notifier.start_prepare(cfg.assets)               # pre-render phrases in the background
    from view.strategylog import StrategyLog

    app = App(cfg, reader=reader, notifier=notifier, connector=connector, strategy_log=StrategyLog())
    server = PageServer(cfg.server.port, lambda: app.snapshot_data, push_hz=cfg.server.push_hz)
    app.on_snapshot = server.push                    # push right after each tick (max push_hz/s)
    try:
        await server.start()
    except OSError as exc:
        log.error("cannot listen on 127.0.0.1:%d (%s). Is the view already running? Try --port.",
                  cfg.server.port, exc.strerror or exc)
        await notifier.close()                       # stops pre-rendering, deletes its temp folder
        await reader.close()
        return 2
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, app.stop)
    log.info("read-only view running: open http://127.0.0.1:%d  (Ctrl-C to stop)", server.port)
    try:
        await app.run()
    finally:
        await server.stop()
        await notifier.close()
        await reader.close()
    log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
