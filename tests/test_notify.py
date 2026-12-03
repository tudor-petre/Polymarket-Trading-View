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

from view.alerts import ClockEvent, GoEvent, LevelEvent
from view.notify import AFPLAY, CLOCK, GO, NOTIFY_SCRIPT, OSASCRIPT, PRICE, SAY, Notifier, Spoken, clean, sound_path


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
    """Records every launch: (argv tuple, kwargs). Nothing really runs.

    - ``hold_say``: live `say` (speech, not rendering) keeps running until released, and
      so do pre-rendered phrase files played with afplay (anything played from the
      render folder): the "speech currently playing".
    - ``say -o <file>`` (pre-rendering) writes the file, as configured by ``render``:
      "ok" (a non-empty file), "empty", or "missing"; it exits with ``render_code``.
    """

    def __init__(self, *, hold_say: bool = False, code: int = 0, raises: BaseException | None = None,
                 render: str = "ok", render_code: int = 0) -> None:
        self.calls: list[tuple[tuple[str, ...], dict]] = []
        self.procs: list[FakeProc] = []
        self.hold_say, self.code, self.raises = hold_say, code, raises
        self.render, self.render_code = render, render_code
        self.gates: list[asyncio.Event] = []

    async def __call__(self, *argv: str, **kw) -> FakeProc:
        self.calls.append((argv, kw))
        if self.raises is not None:
            raise self.raises
        if argv[0] == SAY and "-o" in argv:                  # pre-rendering a phrase
            out = Path(argv[argv.index("-o") + 1])
            if self.render != "missing":
                out.write_bytes(b"" if self.render == "empty" else b"FORM-fake-aiff")
            proc = FakeProc(None, self.render_code)
            self.procs.append(proc)
            return proc
        gate = None
        speech = (argv[0] == SAY) or (argv[0] == AFPLAY and "pm5m-view-" in argv[1])
        if self.hold_say and speech:
            gate = asyncio.Event()
            self.gates.append(gate)
        proc = FakeProc(gate, self.code)
        self.procs.append(proc)
        return proc

    def argvs(self, program: str | None = None) -> list[tuple[str, ...]]:
        return [a for a, _ in self.calls if program is None or a[0] == program]

    def renders(self) -> list[tuple[str, ...]]:
        return [a for a in self.argvs(SAY) if "-o" in a]

    def spoken(self) -> list[str]:
        """Text spoken LIVE (say -r <rate> <text>), in order."""
        return [a[-1] for a in self.argvs(SAY) if "-o" not in a]

    def heard(self) -> list[str]:
        """Everything that reached the speakers, in launch order: live text, a rendered
        file's stem, or a sound name."""
        out = []
        for a in self.argvs():
            if a[0] == SAY and "-o" not in a:
                out.append(a[-1])
            elif a[0] == AFPLAY:
                out.append(Path(a[1]).stem)
        return out


def notifier(cfg, **kw) -> tuple[Notifier, FakeSpawn]:
    spawn = FakeSpawn(**{k: kw.pop(k) for k in ("hold_say", "code", "raises", "render", "render_code") if k in kw})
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


async def test_level_alert_exact_argument_lists_live_speech(cfg) -> None:
    """Not pre-rendered (prepare not run): live `say -r 260 <phrase>`, THEN the level sound."""
    n, spawn = notifier(cfg)
    n.level_alert(eth_up_91())
    await settle(n)
    assert [a for a in spawn.argvs() if a[0] != OSASCRIPT] == [
        (SAY, "-r", "260", "eth up 91"),
        (AFPLAY, "/System/Library/Sounds/Glass.aiff"),
    ]
    assert spawn.argvs(OSASCRIPT) == [(OSASCRIPT, "-e", "on run argv",
                                       "-e", "display notification (item 1 of argv) with title (item 2 of argv)",
                                       "-e", "end run", "ask 0.92", "ETH Up 91")]


async def test_clock_alert_exact_argument_lists(cfg) -> None:
    n, spawn = notifier(cfg)
    n.clock_alert(ClockEvent(0, 210, "Thirty seconds", 120))
    await settle(n)
    assert spawn.argvs(AFPLAY) == [(AFPLAY, "/System/Library/Sounds/Ping.aiff")]
    assert spawn.argvs(SAY) == [(SAY, "-r", "260", "Thirty seconds")]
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
        n.clock_alert(ClockEvent(0, 120, "Risk window", 0))
        await settle(n)
    lines = [r.getMessage() for r in caplog.records if r.name == "view.alerts"]
    assert "ALERT ETH Up 91 (ask 0.92)" in lines and "CLOCK 120s: Risk window" in lines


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


async def tick_loop(n: int = 10) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


async def test_a_price_alert_never_cuts_off_speech_already_playing(cfg) -> None:
    n, spawn = notifier(cfg, hold_say=True)
    n.say("first", CLOCK)
    await tick_loop()                                            # "first" is now PLAYING
    n.say("second", PRICE)
    await tick_loop()
    assert spawn.spoken() == ["first"]                           # the price waits for it to finish ...
    assert not spawn.procs[0].killed                             # ... and never interrupts it
    spawn.gates[0].set()
    await tick_loop()
    assert spawn.spoken() == ["first", "second"]
    spawn.gates[1].set()
    await settle(n)


async def test_price_goes_ahead_of_waiting_clock_messages(cfg) -> None:
    n, spawn = notifier(cfg, hold_say=True)
    n.say("playing", CLOCK)
    await tick_loop()
    n.say("clock1", CLOCK)
    n.say("clock2", CLOCK)
    n.level_alert(LevelEvent("SOL", "Up", Decimal("0.88"), Decimal("0.89"), "Tink", 0))
    assert [m.text for m in n.queue] == ["sol up 88", "clock1", "clock2"]
    await release_all(spawn)
    await settle(n)
    assert spawn.heard() == ["playing", "sol up 88", "Tink", "clock1", "clock2"]


async def test_price_items_keep_their_order_among_themselves(cfg) -> None:
    n, spawn = notifier(cfg, hold_say=True)
    n.say("playing", CLOCK)
    await tick_loop()
    n.say("clock1", CLOCK)
    n.level_alert(LevelEvent("SOL", "Up", Decimal("0.88"), Decimal("0.89"), "Tink", 0))
    n.level_alert(LevelEvent("BTC", "Down", Decimal("0.91"), Decimal("0.92"), "Glass", 0))
    assert [m.text for m in n.queue] == ["sol up 88", "B T C down 91", "clock1"]
    await release_all(spawn)
    await settle(n)
    assert spawn.heard() == ["playing", "sol up 88", "Tink", "B T C down 91", "Glass", "clock1"]


async def test_drop_rule_still_holds_with_priority(cfg) -> None:
    """More than 3 waiting: the OLDEST price item is dropped, never a clock one, even
    though price items sit at the front of the queue."""
    n, _ = notifier(cfg, hold_say=True)
    n.say("playing", CLOCK)
    await tick_loop()
    n.say("c1", CLOCK)
    n.say("p1", PRICE)
    n.say("p2", PRICE)
    assert [m.text for m in n.queue] == ["p1", "p2", "c1"]
    n.say("p3", PRICE)                                           # 4 waiting: drop p1
    assert [m.text for m in n.queue] == ["p2", "p3", "c1"] and [m.text for m in n.dropped] == ["p1"]
    n.say("c2", CLOCK)                                           # 4 waiting: drop p2
    assert [m.text for m in n.queue] == ["p3", "c1", "c2"]
    await n.close()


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


# ------------------------------------------------------------- pre-rendering

import tempfile  # noqa: E402

ASSETS = ["BTC", "ETH", "SOL", "XRP"]


async def test_prerenders_all_37_phrases_with_exact_arguments(cfg) -> None:
    n, spawn = notifier(cfg)
    assert await n.prepare(ASSETS) == 37                         # 4 coins x 2 sides x 3 levels + 5 clock + 8 GO
    folder = n.render_dir
    renders = spawn.renders()
    assert len(renders) == 37
    by_file_go = {Path(a[4]).name: a[-1] for a in renders}
    assert by_file_go["go_btc_up.wav"] == "B T C go up" and by_file_go["go_sol_down.wav"] == "sol go down"
    go_argv = next(a for a in renders if a[4].endswith("go_btc_up.wav"))
    assert go_argv == (SAY, "-r", "260", "-o", str(folder / "go_btc_up.wav"), "--file-format=WAVE",
                       "--data-format=LEI16", "B T C go up")          # GO only: WAV, so its speech end is readable
    assert not [f for f in by_file_go if f.startswith("fading_")]   # fading is off by default
    by_file = {Path(a[4]).name: a for a in renders}
    assert by_file["sol_up_88.aiff"] == (SAY, "-r", "260", "-o", str(folder / "sol_up_88.aiff"), "sol up 88")
    assert by_file["btc_down_91.aiff"][-1] == "B T C down 91"
    assert by_file["xrp_up_96.aiff"][-1] == "X R P up 96"
    assert by_file["eth_down_88.aiff"][-1] == "eth down 88"
    assert by_file["clock_0.aiff"][-1] == "New window"
    assert by_file["clock_120.aiff"][-1] == "Risk window"
    assert by_file["clock_160.aiff"][-1] == "Safe window"
    assert "clock_90.aiff" not in by_file                       # the old "Entry open" is gone
    assert by_file["clock_240.aiff"][-1] == "Stop. Averaging minute."
    assert {a[2] for a in renders} == {"260"}                     # every phrase at the configured rate
    assert sorted(p.name for p in folder.iterdir()) == sorted(by_file)
    await n.close()


async def test_render_folder_is_a_private_temp_folder_and_is_deleted(cfg) -> None:
    n, _ = notifier(cfg)
    await n.prepare(ASSETS)
    folder = n.render_dir
    assert folder.name.startswith("pm5m-view-")
    assert folder.resolve().parent == Path(tempfile.gettempdir()).resolve()     # macOS $TMPDIR
    home = Path.home().resolve()
    for forbidden in (home / "Documents", home / "Downloads"):
        assert forbidden not in folder.resolve().parents
    assert (folder.stat().st_mode & 0o777) == 0o700              # mkdtemp: private to this user
    await n.close()
    assert not folder.exists() and n.rendered == {}


async def test_forbidden_temp_location_is_refused(cfg, monkeypatch, tmp_path) -> None:
    import view.notify as notify

    fake_docs = tmp_path / "Documents"
    fake_docs.mkdir()
    monkeypatch.setattr(notify, "FORBIDDEN_DIRS", (fake_docs,))

    def mkdtemp_inside_docs(prefix: str) -> str:                   # as if $TMPDIR pointed into Documents
        d = fake_docs / f"{prefix}x"
        d.mkdir()
        return str(d)

    monkeypatch.setattr(notify.tempfile, "mkdtemp", mkdtemp_inside_docs)
    n, spawn = notifier(cfg)
    assert await n.prepare(ASSETS) == 0
    assert spawn.renders() == [] and n.render_dir is None
    assert not (fake_docs / "pm5m-view-x").exists()               # removed again, nothing written
    await n.close()


async def test_price_alert_plays_the_rendered_phrase_then_the_sound(cfg) -> None:
    """Phrase first, then sound, and the sound starts only after the phrase has ENDED."""
    n, spawn = notifier(cfg, hold_say=True)
    await n.prepare(ASSETS)
    n.level_alert(LevelEvent("SOL", "Up", Decimal("0.88"), Decimal("0.89"), "Tink", 0))
    await tick_loop()
    played = [a for a in spawn.argvs(AFPLAY)]
    assert played == [(AFPLAY, str(n.render_dir / "sol_up_88.aiff"))]   # the phrase is playing ...
    assert spawn.spoken() == []                                   # ... from the file, not live say
    spawn.gates[0].set()                                          # the phrase ends
    await tick_loop()
    assert spawn.argvs(AFPLAY)[-1] == (AFPLAY, "/System/Library/Sounds/Tink.aiff")
    await settle(n)
    assert spawn.heard() == ["sol_up_88", "Tink"]


async def test_notification_and_console_keep_full_text_with_ask(cfg, caplog) -> None:
    n, spawn = notifier(cfg)
    await n.prepare(ASSETS)
    with caplog.at_level(logging.INFO, logger="view.alerts"):
        n.level_alert(LevelEvent("SOL", "Up", Decimal("0.88"), Decimal("0.89"), "Tink", 0))
        await settle(n)
    assert "ALERT SOL Up 88 (ask 0.89)" in caplog.text
    assert spawn.argvs(OSASCRIPT)[-1][-2:] == ("ask 0.89", "SOL Up 88")


async def test_rendered_clock_message_is_played_from_its_file(cfg) -> None:
    n, spawn = notifier(cfg)
    await n.prepare(ASSETS)
    n.clock_alert(ClockEvent(0, 210, "Thirty seconds", 0))
    await settle(n)
    assert spawn.heard() == ["Ping", "clock_210"] and spawn.spoken() == []


@pytest.mark.parametrize(("render", "render_code"), [("ok", 1), ("empty", 0), ("missing", 0)])
async def test_failed_render_falls_back_to_live_say(cfg, render, render_code) -> None:
    n, spawn = notifier(cfg, render=render, render_code=render_code)
    assert await n.prepare(ASSETS) == 0
    n.level_alert(LevelEvent("SOL", "Up", Decimal("0.88"), Decimal("0.89"), "Tink", 0))
    n.clock_alert(ClockEvent(0, 160, "Safe window", 0))
    await settle(n)
    heard = spawn.heard()
    assert "Ping" in heard                                        # clock sound: immediate, outside the queue
    assert [h for h in heard if h != "Ping"] == ["sol up 88", "Tink", "Safe window"]
    assert spawn.argvs(SAY)[-2:] == [(SAY, "-r", "260", "sol up 88"), (SAY, "-r", "260", "Safe window")]


async def test_alert_before_prepare_finishes_uses_live_say(cfg) -> None:
    n, spawn = notifier(cfg)
    n.level_alert(LevelEvent("SOL", "Up", Decimal("0.88"), Decimal("0.89"), "Tink", 0))   # nothing rendered yet
    await settle(n)
    assert spawn.heard() == ["sol up 88", "Tink"]


async def test_file_deleted_after_render_falls_back_to_live_say(cfg) -> None:
    n, spawn = notifier(cfg)
    await n.prepare(ASSETS)
    (n.render_dir / "sol_up_88.aiff").unlink()
    n.level_alert(LevelEvent("SOL", "Up", Decimal("0.88"), Decimal("0.89"), "Tink", 0))
    await settle(n)
    assert spawn.heard() == ["sol up 88", "Tink"]


async def test_no_voice_skips_rendering_and_plays_the_sound_at_once(cfg) -> None:
    n, spawn = notifier(cfg, voice=False)
    assert await n.prepare(ASSETS) == 0 and spawn.renders() == []
    n.level_alert(LevelEvent("SOL", "Up", Decimal("0.88"), Decimal("0.89"), "Tink", 0))
    await settle(n)
    assert spawn.heard() == ["Tink"]


async def test_start_prepare_runs_in_the_background_and_close_cancels_it(cfg) -> None:
    n, spawn = notifier(cfg)
    n.start_prepare(ASSETS)
    await asyncio.sleep(0.05)
    assert len(n.rendered) == 37
    folder = n.render_dir
    await n.close()
    assert not folder.exists()



# ------------------------------------------------------------------- GO alerts


def go_ev(coin="BTC", side="Up", kind="go", z="3.14", ask="0.91") -> GoEvent:
    return GoEvent(coin, side, kind, Decimal(z), Decimal(ask), 0)


async def test_fading_phrases_are_rendered_only_when_fading_is_on(cfg) -> None:
    n, spawn = notifier(cfg, fading=True)
    assert await n.prepare(ASSETS) == 45                         # 37 + 8 fading
    names = {Path(a[4]).name: a[-1] for a in spawn.renders()}
    assert names["fading_sol_up.aiff"] == "sol fading up" and names["fading_xrp_down.aiff"] == "X R P fading down"
    await n.close()


async def test_go_alert_plays_the_rendered_phrase_then_the_go_sound(cfg) -> None:
    n, spawn = notifier(cfg, go_sound="Submarine")
    await n.prepare(ASSETS)
    n.go_alert(go_ev())
    await settle(n)
    played = [a[1] for a in spawn.argvs(AFPLAY)]
    assert played[0].endswith("/go_btc_up.wav") and played[1] == sound_path("Submarine")
    notes = [a[-2:] for a in spawn.argvs(OSASCRIPT)]
    assert notes == [("z 3.1 · ask 0.91", "BTC Up GO")]           # body, title as argv items


async def test_go_alert_live_speech_before_rendering(cfg) -> None:
    n, spawn = notifier(cfg, go_sound="Submarine")
    n.go_alert(go_ev("SOL", "Down"))
    await settle(n)
    assert spawn.spoken() == ["sol go down"]
    assert spawn.argvs(AFPLAY) == [(AFPLAY, sound_path("Submarine"))]


async def test_go_without_voice_plays_the_sound_at_once(cfg) -> None:
    n, spawn = notifier(cfg, voice=False, go_sound="Submarine")
    n.go_alert(go_ev())
    await settle(n)
    assert spawn.argvs(SAY) == [] and spawn.argvs(AFPLAY) == [(AFPLAY, sound_path("Submarine"))]


async def test_go_console_line(cfg, caplog) -> None:
    n, _ = notifier(cfg)
    with caplog.at_level(logging.INFO, logger="view.alerts"):
        n.go_alert(go_ev())
        await settle(n)
    assert "GO BTC Up (z 3.1, ask 0.91)" in caplog.text


async def test_fading_alert_is_a_price_item_without_sound(cfg) -> None:
    n, spawn = notifier(cfg, go_sound="Submarine", fading=True)
    n.fading_alert(go_ev("SOL", "Up", "fading", z="2.1"))
    assert [(m.kind, m.text, m.sound) for m in n.queue] == [(PRICE, "sol fading up", None)]
    await settle(n)
    assert spawn.spoken() == ["sol fading up"] and spawn.argvs(AFPLAY) == []


async def test_priority_go_then_level_then_clock_never_cutting_off_speech(cfg) -> None:
    n, spawn = notifier(cfg, hold_say=True, go_sound="Submarine")
    n.say("Risk window", CLOCK)                                  # starts playing at once (held)
    await asyncio.sleep(0)
    n.say("Safe window", CLOCK)
    n.level_alert(eth_up_91())                                   # a level jumps the waiting clock
    n.go_alert(go_ev())                                          # GO jumps the waiting level AND clock
    assert [m.kind for m in n.queue] == [GO, PRICE, CLOCK]
    assert [m.text for m in n.queue] == ["B T C go up", "eth up 91", "Safe window"]
    assert spawn.spoken() == ["Risk window"]                     # the item playing was never cut off
    await release_all(spawn)
    await settle(n)
    assert spawn.spoken() == ["Risk window", "B T C go up", "eth up 91", "Safe window"]


async def test_go_items_keep_their_order_among_themselves(cfg) -> None:
    n, spawn = notifier(cfg, hold_say=True)
    n.say("Risk window", CLOCK)
    await asyncio.sleep(0)
    n.go_alert(go_ev())
    n.go_alert(go_ev("XRP", "Down"))
    assert [m.text for m in n.queue] == ["B T C go up", "X R P go down"]
    await release_all(spawn)
    await settle(n)


async def test_drop_rule_drops_the_oldest_level_before_any_go(cfg) -> None:
    n, spawn = notifier(cfg, hold_say=True)
    n.say("Risk window", CLOCK)                                  # playing (not waiting)
    await asyncio.sleep(0)
    n.level_alert(eth_up_91())
    n.go_alert(go_ev())
    n.go_alert(go_ev("ETH", "Down"))
    n.go_alert(go_ev("SOL", "Up"))                               # 4 waiting > 3: drop the LEVEL, keep every GO
    assert [m.kind for m in n.queue] == [GO, GO, GO]
    assert [m.text for m in n.dropped] == ["eth up 91"]
    n.go_alert(go_ev("XRP", "Up"))                               # no level left: the oldest GO goes
    assert [m.text for m in n.dropped] == ["eth up 91", "B T C go up"]
    n.say("Safe window", CLOCK)                                  # clocks are never dropped
    assert any(m.kind == CLOCK for m in n.queue)
    await release_all(spawn)
    await settle(n)


async def test_go_never_drops_a_clock_message(cfg) -> None:
    n, spawn = notifier(cfg, hold_say=True)
    n.say("Risk window", CLOCK)
    await asyncio.sleep(0)
    for at in ("Safe window", "Thirty seconds", "Stop. Averaging minute."):
        n.say(at, CLOCK)
    n.go_alert(go_ev())                                          # 4 waiting: only the GO can go
    assert [m.kind for m in n.queue] == [CLOCK, CLOCK, CLOCK]
    assert [m.text for m in n.dropped] == ["B T C go up"]
    await release_all(spawn)
    await settle(n)



# ------------------------------------------------------- local GO sound and the gap

import array as _array  # noqa: E402
import wave as _wave  # noqa: E402

from view.notify import FALLBACK_GO_SOUND, resolve_go_sound, speech_end_ms  # noqa: E402


def _sounds(tmp_path: Path, name: str = "go.mp3", data: bytes = b"ID3-fake") -> Path:
    d = tmp_path / "sounds"
    d.mkdir(exist_ok=True)
    if name:
        (d / name).write_bytes(data)
    return d


def test_resolve_go_sound_good_file_and_builtin_name(tmp_path) -> None:
    d = _sounds(tmp_path)
    assert resolve_go_sound("sounds/go.mp3", d) == str((d / "go.mp3").resolve())
    assert resolve_go_sound("Submarine", d) == "Submarine" and resolve_go_sound(None, d) is None


@pytest.mark.parametrize("case", ["missing", "empty", "file_symlink", "dir_symlink", "outside", "subfolder"])
def test_resolve_go_sound_falls_back_with_a_warning(tmp_path, caplog, case: str) -> None:
    d = _sounds(tmp_path, name="" if case in ("missing", "dir_symlink") else "go.mp3",
                data=b"" if case == "empty" else b"ID3-fake")
    value = "sounds/go.mp3"
    if case == "file_symlink":
        (tmp_path / "real.mp3").write_bytes(b"ID3-fake")
        (d / "go.mp3").unlink()
        (d / "go.mp3").symlink_to(tmp_path / "real.mp3")
    elif case == "dir_symlink":
        real = tmp_path / "real_sounds"
        real.mkdir()
        (real / "go.mp3").write_bytes(b"ID3-fake")
        d.rmdir()
        d.symlink_to(real)
    elif case == "outside":
        value = "sounds/../real.mp3"
        (tmp_path / "real.mp3").write_bytes(b"ID3-fake")
    elif case == "subfolder":
        value = "sounds/sub/go.mp3"
    with caplog.at_level(logging.WARNING, logger="view.alerts"):
        assert resolve_go_sound(value, d) == FALLBACK_GO_SOUND
    assert "not usable" in caplog.text and "using Submarine" in caplog.text


async def test_notifier_plays_the_checked_file_path_for_go(cfg, tmp_path) -> None:
    d = _sounds(tmp_path)
    n, spawn = notifier(cfg, voice=False, go_sound="sounds/go.mp3", sounds_dir=d)
    n.go_alert(go_ev())
    n.level_alert(eth_up_91())                                    # level sounds stay built-in names
    await settle(n)
    assert [a[1] for a in spawn.argvs(AFPLAY)] == [str((d / "go.mp3").resolve()), sound_path("Glass")]


def _wav(path: Path, tone_ms: int, silence_ms: int, rate: int = 22050) -> Path:
    tone = [8000 if (i // 20) % 2 else -8000 for i in range(rate * tone_ms // 1000)]
    data = _array.array("h", tone + [0] * (rate * silence_ms // 1000))
    with _wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(data.tobytes())
    return path


def test_speech_end_is_where_the_sound_stops(tmp_path) -> None:
    assert abs(speech_end_ms(_wav(tmp_path / "a.wav", 200, 300)) - 200) <= 2
    assert speech_end_ms(_wav(tmp_path / "s.wav", 0, 300)) is None       # all silence
    (tmp_path / "bad.wav").write_bytes(b"FORM-fake-aiff")
    assert speech_end_ms(tmp_path / "bad.wav") is None and speech_end_ms(tmp_path / "missing.wav") is None


async def test_go_sound_starts_gap_ms_after_the_speech_while_the_phrase_still_plays(cfg, tmp_path) -> None:
    n, spawn = notifier(cfg, hold_say=True, go_sound="Submarine", go_sound_gap_ms=50)
    await n.prepare(ASSETS)
    n.speech_end_ms["go_btc_up"] = 100                           # speech ends 100 ms into the phrase file
    loop = asyncio.get_running_loop()
    times: dict[str, float] = {}
    real = spawn.__call__

    async def timed(*argv, **kw):
        times.setdefault(Path(argv[1]).stem if argv[0] == AFPLAY else argv[0], loop.time())
        return await real(*argv, **kw)

    n._spawn = timed
    n.go_alert(go_ev())
    for _ in range(40):                                          # the phrase is held "playing" throughout
        await asyncio.sleep(0.01)
        if "Submarine" in times:
            break
    gap = times["Submarine"] - times["go_btc_up"]
    assert 0.14 <= gap <= 0.25                                   # 100 ms speech + 50 ms gap, not after the file ends
    assert not all(g.is_set() for g in spawn.gates)              # the phrase had not finished
    await release_all(spawn)
    await settle(n)


async def test_go_without_a_measured_speech_end_stays_sequential(cfg) -> None:
    n, spawn = notifier(cfg, hold_say=True, go_sound="Submarine", go_sound_gap_ms=50)
    n.go_alert(go_ev())                                          # not rendered: live say
    await asyncio.sleep(0.3)
    assert spawn.argvs(AFPLAY) == []                             # the sound waits for the phrase to end
    await release_all(spawn)
    await settle(n)
    assert spawn.heard() == ["B T C go up", "Submarine"]


async def test_level_sound_never_starts_before_its_phrase_ends(cfg) -> None:
    n, spawn = notifier(cfg, hold_say=True, go_sound_gap_ms=0)
    await n.prepare(ASSETS)
    n.speech_end_ms["eth_up_91"] = 10                            # even if one were known, levels ignore it
    n.level_alert(eth_up_91())
    await asyncio.sleep(0.2)
    assert [Path(a[1]).stem for a in spawn.argvs(AFPLAY)] == ["eth_up_91"]   # Glass not started yet
    await release_all(spawn)
    await settle(n)
    assert [Path(a[1]).stem for a in spawn.argvs(AFPLAY)] == ["eth_up_91", "Glass"]


def test_aifc_is_never_used() -> None:
    import view.notify as mod

    tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | \
               {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert "aifc" not in imported and "wave" in imported
