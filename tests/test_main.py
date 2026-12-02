"""view/__main__.py: arguments, and --test-alerts (plays everything once, connects to nothing)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_notify import FakeSpawn
from view.__main__ import parse_args, run_test_alerts
from view.notify import AFPLAY, OSASCRIPT, SAY

REPO = Path(__file__).resolve().parents[1]
NETWORK_MODULES = ("view.exchange", "view.feeds", "view.bookfeed", "view.markets", "view.credentials",
                   "polymarket_us", "websockets", "httpx")


async def test_test_alerts_plays_everything_once_in_order(cfg) -> None:
    spawn = FakeSpawn()
    assert await run_test_alerts(cfg, voice=True, spawn=spawn, pause_s=0) == 0
    assert spawn.argvs() == [
        (AFPLAY, "/System/Library/Sounds/Tink.aiff"),            # each level sound
        (AFPLAY, "/System/Library/Sounds/Glass.aiff"),
        (AFPLAY, "/System/Library/Sounds/Hero.aiff"),
        (AFPLAY, "/System/Library/Sounds/Ping.aiff"),            # the clock sound
        (SAY, "New window"),                                     # each clock message
        (SAY, "Entry open"),
        (SAY, "Thirty seconds"),
        (SAY, "Stop. Averaging minute."),
        (AFPLAY, "/System/Library/Sounds/Glass.aiff"),           # the full sample price alert
        (SAY, "ETH Up 91"),
        (OSASCRIPT, "-e", "on run argv",
         "-e", "display notification (item 1 of argv) with title (item 2 of argv)",
         "-e", "end run", "ask 0.92", "ETH Up 91"),
    ]


async def test_test_alerts_without_voice(cfg) -> None:
    spawn = FakeSpawn()
    await run_test_alerts(cfg, voice=False, spawn=spawn, pause_s=0)
    assert spawn.argvs(SAY) == [] and len(spawn.argvs(AFPLAY)) == 5 and len(spawn.argvs(OSASCRIPT)) == 1


def test_test_alerts_imports_nothing_network_related() -> None:
    """Run main(["--test-alerts"]) in a FRESH interpreter (other tests here have already
    imported the exchange code), with the process launcher faked so nothing plays."""
    script = f"""
import asyncio, json, sys
class P:
    async def wait(self): return 0
    def kill(self): pass
async def fake(*argv, **kw):
    fake.argv.append(argv[0]); return P()
fake.argv = []
asyncio.create_subprocess_exec = fake
import view.__main__ as m
m.TEST_PAUSE_S = 0
rc = m.main(["--test-alerts"])
print(json.dumps({{"rc": rc, "launched": fake.argv,
                  "loaded": [x for x in {list(NETWORK_MODULES)!r} if x in sys.modules]}}))
"""
    out = subprocess.run([sys.executable, "-c", script], cwd=REPO, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    result = json.loads(out.stdout.strip().splitlines()[-1])
    assert result["rc"] == 0
    assert result["loaded"] == []
    assert set(result["launched"]) == {AFPLAY, SAY, OSASCRIPT}


def test_args_defaults_and_flags() -> None:
    a = parse_args([])
    assert (a.port, a.no_voice, a.test_alerts) == (None, False, False)
    a = parse_args(["--port", "9000", "--no-voice", "--test-alerts"])
    assert (a.port, a.no_voice, a.test_alerts) == (9000, True, True)


@pytest.mark.parametrize("bad", ["80", "70000", "abc", "-1"])
def test_bad_port_is_refused(bad: str) -> None:
    with pytest.raises(SystemExit):
        parse_args(["--port", bad])
