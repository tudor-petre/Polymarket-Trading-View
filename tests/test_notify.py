"""view/notify.py: exact argument lists, no shell, one voice queue with the drop rule,
outputs switchable, failures never crash. The subprocess launcher is faked: nothing plays."""

from __future__ import annotations

import ast
import asyncio
import logging
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from view.alerts import ClockEvent, LevelEvent
from view.notify import AFPLAY, CLOCK, NOTIFY_SCRIPT, OSASCRIPT, PRICE, SAY, Notifier, clean, sound_path


class FakeProc:
    def __init__(self, gate: asyncio.Event | None, code: int) -> None:
        self.gate, self.code, self.killed = gate, code, False

    async def wait(self) -> int:
        if self.gate is not None:
            await self.gate.wait()
        return self.code

    def kill(self) -> None:
        self.killed = True


class FakeSpawn:
    """Records every launch: (argv tuple, kwargs). ``hold`` keeps `say` running until released."""

    def __init__(self, *, hold_say: bool = False, code: int = 0, raises: BaseException | None = None) -> None:
        self.calls: list[tuple[tuple[str, ...], dict]] = []
        self.procs: list[FakeProc] = []
        self.hold_say, self.code, self.raises = hold_say, code, raises
        self.gates: list[asyncio.Event] = []

    async def __call__(self, *argv: str, **kw) -> FakeProc:
        self.calls.append((argv, kw))
        if self.raises is not None:
            raise self.raises
        gate = None
        if self.hold_say and argv[0] == SAY:
            gate = asyncio.Event()
            self.gates.append(gate)
        proc = FakeProc(gate, self.code)
        self.procs.append(proc)
        return proc

    def argvs(self, program: str | None = None) -> list[tuple[str, ...]]:
        return [a for a, _ in self.calls if program is None or a[0] == program]

    def spoken(self) -> list[str]:
        return [a[1] for a in self.argvs(SAY)]


def notifier(cfg, **kw) -> tuple[Notifier, FakeSpawn]:
    spawn = FakeSpawn(**{k: kw.pop(k) for k in ("hold_say", "code", "raises") if k in kw})
    return Notifier(cfg.alerts, spawn=spawn, **kw), spawn


def eth_up_91(ask: str = "0.92") -> LevelEvent:
    return LevelEvent("ETH", "Up", Decimal("0.91"), Decimal(ask), "Glass", 0)


async def release_all(spawn: FakeSpawn, rounds: int = 20) -> None:
    """Let every held `say` finish, including ones started while releasing."""
    for _ in range(rounds):
        for g in spawn.gates:
            g.set()
        await asyncio.sleep(0)


async def settle(n: Notifier) -> None:
    await n.drain()
    await n.close()


# ---------------------------------------------------------------- argv lists


async def test_level_alert_exact_argument_lists(cfg) -> None:
    n, spawn = notifier(cfg)
    n.level_alert(eth_up_91())
    await settle(n)
    assert spawn.argvs(AFPLAY) == [(AFPLAY, "/System/Library/Sounds/Glass.aiff")]
    assert spawn.argvs(SAY) == [(SAY, "ETH Up 91")]
    assert spawn.argvs(OSASCRIPT) == [(OSASCRIPT, "-e", "on run argv",
                                       "-e", "display notification (item 1 of argv) with title (item 2 of argv)",
                                       "-e", "end run", "ask 0.92", "ETH Up 91")]


async def test_clock_alert_exact_argument_lists(cfg) -> None:
    n, spawn = notifier(cfg)
    n.clock_alert(ClockEvent(0, 210, "Thirty seconds", 120))
    await settle(n)
    assert spawn.argvs(AFPLAY) == [(AFPLAY, "/System/Library/Sounds/Ping.aiff")]
    assert spawn.argvs(SAY) == [(SAY, "Thirty seconds")]
    assert spawn.argvs(OSASCRIPT) == [(OSASCRIPT, *NOTIFY_SCRIPT, "Thirty seconds", "5-minute window")]


async def test_every_launch_is_an_absolute_program_with_no_shell_and_no_stdin(cfg) -> None:
    n, spawn = notifier(cfg)
    n.level_alert(eth_up_91())
    n.clock_alert(ClockEvent(0, 0, "New window", 0))
    await settle(n)
    assert spawn.calls
    for argv, kw in spawn.calls:
        assert argv[0] in (AFPLAY, SAY, OSASCRIPT) and argv[0].startswith("/usr/bin/")
        assert all(isinstance(a, str) for a in argv)
        assert "shell" not in kw
        assert kw["stdin"] == asyncio.subprocess.DEVNULL


async def test_console_line_for_every_alert(cfg, caplog) -> None:
    n, _ = notifier(cfg)
    with caplog.at_level(logging.INFO, logger="view.alerts"):
        n.level_alert(eth_up_91())
        n.clock_alert(ClockEvent(0, 90, "Entry open", 0))
        await settle(n)
    lines = [r.getMessage() for r in caplog.records if r.name == "view.alerts"]
    assert "ALERT ETH Up 91 (ask 0.92)" in lines and "CLOCK 90s: Entry open" in lines


async def test_exactly_one_timestamped_console_line_per_alert(cfg) -> None:
    """Through the REAL console formatter (view/logs.py), not pytest's capture: each alert
    is one line that starts with a local HH:MM:SS.mmm timestamp."""
    import io
    import re

    from view.logs import RedactingFormatter

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(RedactingFormatter())
    logger = logging.getLogger("view.alerts")
    old_level, old_propagate = logger.level, logger.propagate
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        n, _ = notifier(cfg)
        n.level_alert(eth_up_91())
        n.level_alert(LevelEvent("BTC", "Down", Decimal("0.96"), Decimal("0.97"), "Hero", 0))
        n.clock_alert(ClockEvent(0, 240, "Stop. Averaging minute.", 0))
        await settle(n)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        logger.propagate = old_propagate
    lines = stream.getvalue().splitlines()
    stamp = r"^\d{2}:\d{2}:\d{2}\.\d{3} INFO\s+"
    assert len(lines) == 3, lines                                # one line per alert, nothing else
    assert re.match(stamp + r"ALERT ETH Up 91 \(ask 0\.92\)$", lines[0]), lines[0]
    assert re.match(stamp + r"ALERT BTC Down 96 \(ask 0\.97\)$", lines[1]), lines[1]
    assert re.match(stamp + r"CLOCK 240s: Stop\. Averaging minute\.$", lines[2]), lines[2]


# ----------------------------------------------------------- text is inert


@pytest.mark.parametrize(("raw", "expected"), [
    ('ETH "Up" 91', 'ETH "Up" 91'),                            # quotes stay text (argv, not source)
    ('x" & (do shell script "say hacked") & "', 'x" & (do shell script "say hacked") & "'),
    ("line1\nline2\ttab\x00nul\x1b[31m", "line1 line2 tab nul [31m"),
    ("-v Alex hello", "v Alex hello"),                          # can never become a `say` option
    ("--help", "help"),
    ("   spaced   out   ", "spaced out"),
    ("x" * 500, "x" * 200),
])
def test_clean(raw: str, expected: str) -> None:
    assert clean(raw) == expected


async def test_hostile_text_is_one_argv_item_never_script_source(cfg) -> None:
    n, spawn = notifier(cfg)
    evil = 'boom" with title "x" & (do shell script "touch /tmp/pwned") & "'
    n.notify(evil, evil)
    await settle(n)
    (argv,) = spawn.argvs(OSASCRIPT)
    assert argv[:7] == (OSASCRIPT, *NOTIFY_SCRIPT)               # the script itself never changes
    assert argv[7:] == (evil, evil)                              # the text only ever arrives as argv items


@pytest.mark.parametrize("bad", ["../x", "/System/Library/Sounds/Glass", "Glass.aiff", "Glass; rm", ""])
def test_sound_path_takes_names_only(bad: str) -> None:
    with pytest.raises(ValueError):
        sound_path(bad)


# ------------------------------------------------------------- voice queue


async def test_drop_oldest_price_message_never_clock(cfg) -> None:
    """voice_queue_max = 3. The worker has not run yet (no await between calls), so
    everything below is waiting in the queue."""
    n, spawn = notifier(cfg)
    assert n.cfg.voice_queue_max == 3
    for kind, text in [(PRICE, "p1"), (PRICE, "p2"), (CLOCK, "c1"), (CLOCK, "c2"),   # 4 > 3: drop p1
                       (PRICE, "p3"),                                                # drop p2
                       (CLOCK, "c3"),                                                # drop p3
                       (CLOCK, "c4")]:                                               # only clocks: keep all
        n.say(text, kind)
    assert [m.text for m in n.dropped] == ["p1", "p2", "p3"]
    assert [m.text for m in n.queue] == ["c1", "c2", "c3", "c4"]
    await settle(n)
    assert spawn.spoken() == ["c1", "c2", "c3", "c4"]


async def test_three_waiting_is_not_more_than_three(cfg) -> None:
    n, spawn = notifier(cfg)
    for t in ("a", "b", "c"):
        n.say(t, PRICE)
    assert n.dropped == []
    await settle(n)
    assert spawn.spoken() == ["a", "b", "c"]


async def test_speech_is_one_at_a_time_in_order(cfg) -> None:
    n, spawn = notifier(cfg, hold_say=True)
    n.say("first", CLOCK)
    n.say("second", PRICE)
    for _ in range(10):
        await asyncio.sleep(0)
    assert spawn.spoken() == ["first"]                           # second waits for first to finish
    spawn.gates[0].set()
    for _ in range(10):
        await asyncio.sleep(0)
    assert spawn.spoken() == ["first", "second"]
    spawn.gates[1].set()
    await settle(n)


async def test_the_message_being_spoken_does_not_count_as_waiting(cfg) -> None:
    n, spawn = notifier(cfg, hold_say=True)
    n.say("speaking", PRICE)
    for _ in range(5):
        await asyncio.sleep(0)
    for t in ("w1", "w2", "w3"):
        n.say(t, PRICE)
    assert n.dropped == []                                       # 3 waiting + 1 speaking is fine
    n.say("w4", PRICE)
    assert [m.text for m in n.dropped] == ["w1"]
    await release_all(spawn)
    await settle(n)
    assert spawn.spoken() == ["speaking", "w2", "w3", "w4"]


async def test_close_stops_a_running_say(cfg) -> None:
    n, spawn = notifier(cfg, hold_say=True)
    n.say("long message", CLOCK)
    for _ in range(5):
        await asyncio.sleep(0)
    await n.close()
    assert spawn.procs[0].killed


# ------------------------------------------------------------- outputs off


async def test_each_output_can_be_turned_off(cfg) -> None:
    for off, program in (("sound", AFPLAY), ("voice", SAY), ("notification", OSASCRIPT)):
        alerts = replace(cfg.alerts, outputs=replace(cfg.alerts.outputs, **{off: False}))
        spawn = FakeSpawn()
        n = Notifier(alerts, spawn=spawn)
        n.level_alert(eth_up_91())
        n.clock_alert(ClockEvent(0, 0, "New window", 0))
        await settle(n)
        programs = {a[0] for a in spawn.argvs()}
        assert program not in programs and len(programs) == 2, off


async def test_no_voice_flag_overrides_config_but_cannot_turn_voice_on(cfg) -> None:
    n, spawn = notifier(cfg, voice=False)
    n.level_alert(eth_up_91())
    await settle(n)
    assert spawn.argvs(SAY) == [] and spawn.argvs(AFPLAY)
    silent = replace(cfg.alerts, outputs=replace(cfg.alerts.outputs, voice=False))
    assert Notifier(silent, voice=True, spawn=FakeSpawn()).voice_on is False


# ------------------------------------------------------------------ failures


async def test_missing_program_is_logged_once_and_never_raises(cfg, caplog) -> None:
    n, spawn = notifier(cfg, raises=FileNotFoundError("no afplay"))
    with caplog.at_level(logging.ERROR, logger="view.alerts"):
        for _ in range(3):
            n.level_alert(eth_up_91())
        await settle(n)
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 3                                      # one per program, not one per alert
    assert {e.split()[2] for e in errors} == {AFPLAY, SAY, OSASCRIPT}


async def test_nonzero_exit_is_logged(cfg, caplog) -> None:
    n, _ = notifier(cfg, code=1)
    with caplog.at_level(logging.ERROR, logger="view.alerts"):
        n.play("Glass")
        await settle(n)
    assert any("exit code 1" in r.getMessage() for r in caplog.records)


# -------------------------------------------------------------- source rules


def test_notify_never_uses_a_shell() -> None:
    """Checked on the syntax tree: no shell launcher, no `shell=` keyword anywhere."""
    src = (Path(__file__).resolve().parents[1] / "view" / "notify.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not attrs & {"create_subprocess_shell", "system", "popen", "Popen", "run", "call", "check_output"}
    assert not [k for n in ast.walk(tree) if isinstance(n, ast.Call) for k in n.keywords if k.arg == "shell"]
    assert "create_subprocess_exec" in attrs
