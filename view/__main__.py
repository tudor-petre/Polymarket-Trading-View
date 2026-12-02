"""Entry point: ``python -m view [--port N] [--no-voice] [--test-alerts]``.

``--test-alerts`` plays every alert once and exits. It loads config.yaml only: it never
reads the key and never imports anything that talks to the network (exchange, feeds,
book feed), so it is safe to run at any time.

Exit codes: 0 clean stop, 2 configuration problem.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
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


async def run_test_alerts(cfg, *, voice: bool, spawn=None, pause_s: float | None = None) -> int:
    """Each level sound, the clock sound, each clock message, then one full sample price
    alert ("ETH Up 91" with its notification). Imports nothing network-related."""
    from view.alerts import LevelEvent
    from view.notify import CLOCK, Notifier

    pause = TEST_PAUSE_S if pause_s is None else pause_s
    a = cfg.alerts
    notifier = Notifier(a, voice=voice, spawn=spawn)
    log.info("test alerts: outputs sound=%s voice=%s notification=%s (nothing connects to the network)",
             notifier.sound_on, notifier.voice_on, notifier.notify_on)
    try:
        for lv in a.levels:
            log.info("level %s sound: %s", lv.price, lv.sound)
            notifier.play(lv.sound)
            await asyncio.sleep(pause)
        log.info("clock sound: %s", a.clock_sound)
        notifier.play(a.clock_sound)
        await asyncio.sleep(pause)
        for c in a.clock:
            log.info("clock message at %ss: %s", c.at_s, c.say)
            notifier.say(c.say, CLOCK)
        await notifier.drain()                       # so the sample below is never dropped
        level = next((lv for lv in a.levels if lv.price == Decimal("0.91")), a.levels[0])
        ask = min(level.price + Decimal("0.01"), Decimal(1))
        notifier.level_alert(LevelEvent("ETH", "Up", level.price, ask, level.sound, 0))
        await notifier.drain()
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
    log.error("the live view arrives in step 4 (server + app); for now only --test-alerts works")
    _ = formatter                                    # step 4 adds the key redactor to it
    return 2


if __name__ == "__main__":
    sys.exit(main())
