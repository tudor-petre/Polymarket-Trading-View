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
NO_SOUNDS = REPO / "tests" / "no-such-sounds-dir"         # the local GO sound file is absent: Submarine fallback
NETWORK_MODULES = ("view.exchange", "view.feeds", "view.bookfeed", "view.markets", "view.credentials",
                   "polymarket_us", "websockets", "httpx")


async def test_test_alerts_plays_the_live_sequence(cfg) -> None:
    """1. pre-render all 37 phrases; 2. one price alert per level, rotating coin and side
    (phrase from its file, THEN the level sound, plus a notification with the ask);
    3. each clock alert (clock sound, then its message from its file); 4. every GO phrase
    (each coin Up then Down, from its file, THEN the GO sound)."""
    spawn = FakeSpawn()
    assert await run_test_alerts(cfg, voice=True, spawn=spawn, pause_s=0, sounds_dir=NO_SOUNDS) == 0
    assert len(spawn.renders()) == 37 and {r[2] for r in spawn.renders()} == {"260"}
    assert spawn.heard() == [
        "btc_up_88", "Tink",                                     # "B T C up 88", then its sound
        "eth_down_91", "Glass",                                  # "eth down 91"
        "sol_up_96", "Hero",                                     # "sol up 96"
        "Ping", "clock_0", "Ping", "clock_120", "Ping", "clock_160", "Ping", "clock_210", "Ping", "clock_240",
        "go_btc_up", "Submarine", "go_btc_down", "Submarine", "go_eth_up", "Submarine", "go_eth_down", "Submarine",
        "go_sol_up", "Submarine", "go_sol_down", "Submarine", "go_xrp_up", "Submarine", "go_xrp_down", "Submarine",
    ]
    assert spawn.spoken() == []                                  # everything came from pre-rendered files
    notes = [a[-2:] for a in spawn.argvs(OSASCRIPT)]
    assert notes[:3] == [("ask 0.89", "BTC Up 88"), ("ask 0.92", "ETH Down 91"), ("ask 0.97", "SOL Up 96")]
    assert notes[-1] == ("z 3.1 · ask 0.91", "XRP Down GO")
    assert len(notes) == 3 + 5 + 8
    renders_dir = {Path(r[4]).parent for r in spawn.renders()}       # r[4] is the -o path for AIFF and WAV
    assert len(renders_dir) == 1 and not next(iter(renders_dir)).exists()    # temp folder deleted at the end


async def test_test_alerts_without_voice(cfg) -> None:
    spawn = FakeSpawn()
    await run_test_alerts(cfg, voice=False, spawn=spawn, pause_s=0, sounds_dir=NO_SOUNDS)
    assert spawn.argvs(SAY) == []                                # no rendering, no speech
    assert spawn.heard() == ["Tink", "Glass", "Hero", "Ping", "Ping", "Ping", "Ping", "Ping"] + ["Submarine"] * 8
    assert len(spawn.argvs(OSASCRIPT)) == 3 + 5 + 8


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


def test_run_live_pushes_after_each_tick() -> None:
    """The page server is driven by the app's tick, not by a timer of its own."""
    src = (REPO / "view" / "__main__.py").read_text(encoding="utf-8")
    body = src.split("async def run_live", 1)[1]
    assert "app.on_snapshot = server.push" in body
    assert body.index("server = PageServer(") < body.index("app.on_snapshot = server.push") < body.index("await app.run()")
    server_src = (REPO / "view" / "server.py").read_text(encoding="utf-8")
    assert "_push_loop" not in server_src and "create_task" not in server_src



async def test_test_alerts_plays_fading_phrases_only_when_enabled(cfg) -> None:
    from dataclasses import replace

    on = replace(cfg, strategy=replace(cfg.strategy, alert_fading=True))
    spawn = FakeSpawn()
    await run_test_alerts(on, voice=True, spawn=spawn, pause_s=0)
    assert len(spawn.renders()) == 45
    heard = spawn.heard()
    assert heard[-8:] == ["fading_btc_up", "fading_btc_down", "fading_eth_up", "fading_eth_down",
                          "fading_sol_up", "fading_sol_down", "fading_xrp_up", "fading_xrp_down"]   # no sound after fading



async def test_test_alerts_plays_the_local_go_sound_file(cfg, tmp_path) -> None:
    sounds = tmp_path / "sounds"
    sounds.mkdir()
    (sounds / "reload-gun-sound_CpHCnmK.mp3").write_bytes(b"ID3-fake")
    spawn = FakeSpawn()
    await run_test_alerts(cfg, voice=False, spawn=spawn, pause_s=0, sounds_dir=sounds)
    gos = [a for a in spawn.argvs(AFPLAY) if a[1].endswith(".mp3")]
    assert len(gos) == 8 and {a[1] for a in gos} == {str((sounds / "reload-gun-sound_CpHCnmK.mp3").resolve())}
