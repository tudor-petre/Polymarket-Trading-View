"""macOS alert output: voice + sound (one queue), notifications (osascript).

Price-level alerts are built to be HEARD as fast as possible (CLAUDE.md "Alerts"):
- What you hear first is the spoken phrase, e.g. "sol up 88" (coin pronunciation and
  speaking rate come from ``alerts.voice`` in config.yaml), and THEN the level's sound.
- Every phrase (coin x side x level) and every clock message is PRE-RENDERED at startup
  with ``say -r <rate> -o <file>`` into one private temp folder (macOS ``$TMPDIR``, never
  ~/Documents or ~/Downloads), so an alert only has to start ``afplay`` on a ready file.
  Any phrase that is not (yet) rendered, or whose file has gone, is spoken live with
  ``say -r <rate>`` instead. The folder is deleted on shutdown.
- ONE queue and ONE worker, so speech never overlaps: a price item plays its phrase,
  then its level sound; a clock item plays its message (the clock sound itself is played
  at once, outside the queue).
- Priority: GO > price (levels, fading) > clock. A GO item goes ahead of every waiting
  price and clock item (behind earlier GO items); a price item goes ahead of waiting
  clock items (behind earlier GO and price items). Nothing ever cuts off what is playing.
- Drop rule: when more than ``voice_queue_max`` items are waiting, the oldest PRICE item
  is dropped first, then (only if no price item waits) the oldest GO item; clock items
  are never dropped.
- GO alerts (strategy indicator): "B T C go up", then the GO sound (``strategy.go_sound``);
  with voice off the sound plays at once. Optional fading alerts: "sol fading up", no sound.
- GO sound: a built-in name, or a LOCAL file directly inside the repo's sounds/ folder (not
  in git). At startup it must exist, be non-empty, not be a symlink, and resolve inside
  sounds/ (itself not a symlink); otherwise a warning and the fallback, Submarine.
- GO gap: GO phrases are rendered as WAV and their speech end measured (stdlib ``wave``).
  The GO sound then starts ``go_sound_gap_ms`` after the speech ends, timed from the
  phrase's own start, instead of after the phrase's afplay exits (which adds the file's
  trailing silence and afplay's ~1 s overhead). Level and clock timing is unchanged.
- The console line and the notification are immediate (outside the queue) and keep the
  full text with the actual ask, e.g. "ALERT SOL Up 88 (ask 0.89)".

Safety rules, unchanged:
- Every command is started with ``asyncio.create_subprocess_exec`` and an argument LIST
  (absolute program path); no shell is ever involved.
- Notification text reaches AppleScript as ``argv`` items, never as script source;
  control characters are removed and leading dashes stripped.
- Each output can be turned off in config.yaml (``alerts.outputs``); ``--no-voice`` turns
  speech off for one run (the level sound then plays at once).
- A missing or failing command is logged once per command and never crashes the app.
"""

from __future__ import annotations

import array
import asyncio
import logging
import shutil
import sys
import tempfile
import wave
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from view.alerts import (SIDES, ClockEvent, GoEvent, LevelEvent, clock_key, fading_key, fading_phrase, go_key,
                         go_phrase, phrase_key, spoken_phrase)
from view.strategy import z_text
from view.config import AlertsConfig

log = logging.getLogger("view.alerts")

SOUNDS_DIR = "/System/Library/Sounds"
AFPLAY, SAY, OSASCRIPT = "/usr/bin/afplay", "/usr/bin/say", "/usr/bin/osascript"
NOTIFY_SCRIPT = ("-e", "on run argv",
                 "-e", "display notification (item 1 of argv) with title (item 2 of argv)",
                 "-e", "end run")
GO, PRICE, CLOCK = "go", "price", "clock"          # voice priority, highest first
MAX_TEXT = 200
RENDER_CONCURRENCY = 4
TEMP_PREFIX = "pm5m-view-"
FORBIDDEN_DIRS = (Path.home() / "Documents", Path.home() / "Downloads")
REPO_SOUNDS_DIR = Path(__file__).resolve().parents[1] / "sounds"
FALLBACK_GO_SOUND = "Submarine"
SILENCE_THRESHOLD = 100                    # 16-bit sample level (~ -50 dBFS): quieter is silence
WAV_RENDER = ("--file-format=WAVE", "--data-format=LEI16")   # GO phrases: readable with stdlib wave

Spawn = Callable[..., Awaitable[Any]]      # same shape as asyncio.create_subprocess_exec


def clean(text: str) -> str:
    """Printable, single-line, bounded text that cannot start with an option dash."""
    text = "".join(ch if ch.isprintable() else " " for ch in str(text))
    return " ".join(text.split()).lstrip("-").strip()[:MAX_TEXT]


def sound_path(name: str) -> str:
    """A built-in sound by NAME only (config validates names: letters and digits)."""
    if not name.isalnum():
        raise ValueError(f"bad sound name {name!r}")
    return f"{SOUNDS_DIR}/{name}.aiff"


def resolve_go_sound(value: str | None, sounds_dir: Path = REPO_SOUNDS_DIR) -> str | None:
    """A built-in name stays a name. "sounds/<file>" becomes the file's absolute path if it is
    safe to play; otherwise a warning and the fallback (Submarine)."""
    if value is None or "/" not in value:
        return value
    name = value.split("/", 1)[1]
    path = sounds_dir / name
    why = None
    if "/" in name or name in ("", ".", ".."):
        why = "not directly inside sounds/"
    elif sounds_dir.is_symlink():
        why = "sounds/ is a symlink"
    elif path.is_symlink():
        why = "the file is a symlink"
    elif not path.is_file():
        why = "missing"
    elif path.stat().st_size == 0:
        why = "empty"
    elif path.resolve().parent != sounds_dir.resolve():
        why = "resolves outside sounds/"
    if why is not None:
        log.warning("go sound %s not usable (%s): using %s", value, why, FALLBACK_GO_SOUND)
        return FALLBACK_GO_SOUND
    return str(path.resolve())


def speech_end_ms(path: Path) -> int | None:
    """Where the speech in a 16-bit WAV ends: the last sample louder than SILENCE_THRESHOLD,
    in ms from the start. None if the file can't be read or is silent."""
    try:
        with wave.open(str(path), "rb") as w:
            if w.getsampwidth() != 2:
                return None
            channels, rate = w.getnchannels(), w.getframerate()
            samples = array.array("h", w.readframes(w.getnframes()))
    except (OSError, EOFError, wave.Error):
        return None
    if sys.byteorder == "big":
        samples.byteswap()                         # WAV data is little-endian
    for i in range(len(samples) - 1, -1, -1):
        if abs(samples[i]) > SILENCE_THRESHOLD:
            return (i // channels + 1) * 1000 // rate
    return None


def is_forbidden_location(path: Path) -> bool:
    """True if ``path`` is inside ~/Documents or ~/Downloads (never written to)."""
    resolved = path.resolve()
    return any(resolved == d.resolve() or d.resolve() in resolved.parents for d in FORBIDDEN_DIRS)


@dataclass(frozen=True)
class Spoken:
    kind: str                # GO, PRICE or CLOCK
    text: str                # what is said (live fallback)
    key: str | None = None   # pre-rendered file stem, if any
    sound: str | None = None  # level sound played right after the phrase (price items)


class Notifier:
    def __init__(self, cfg: AlertsConfig, *, voice: bool | None = None, spawn: Spawn | None = None,
                 go_sound: str | None = None, fading: bool = False, go_sound_gap_ms: int = 0,
                 sounds_dir: Path = REPO_SOUNDS_DIR) -> None:
        o = cfg.outputs
        self.cfg = cfg
        self.go_sound = resolve_go_sound(go_sound, sounds_dir)   # a name, a checked absolute path, or None
        self.go_gap_ms = go_sound_gap_ms
        self.speech_end_ms: dict[str, int] = {}         # GO phrase key -> where its speech ends
        self.fading = fading                            # strategy.alert_fading: render its phrases too
        self.rate = str(cfg.voice.rate)
        self.sound_on = o.sound
        self.voice_on = o.voice if voice is None else (o.voice and voice)
        self.notify_on = o.notification
        self._spawn: Spawn = spawn or asyncio.create_subprocess_exec
        self.queue: deque[Spoken] = deque()
        self.dropped: list[Spoken] = []                 # price items dropped from the queue
        self.rendered: dict[str, Path] = {}             # key -> pre-rendered phrase file
        self.render_dir: Path | None = None
        self._wake = asyncio.Event()
        self._worker: asyncio.Task | None = None
        self._prepare_task: asyncio.Task | None = None
        self._speaking = False
        self._tasks: set[asyncio.Task] = set()          # fire-and-forget commands still running
        self._failed: set[str] = set()                  # commands already reported as failing

    # ------------------------------------------------------------------- alerts

    def phrase(self, ev: LevelEvent) -> str:
        return spoken_phrase(ev.coin, ev.side, ev.level, {ev.coin: ev.coin, **self.cfg.voice.pronounce})

    def level_alert(self, ev: LevelEvent) -> None:
        """Console line and notification at once (full text, actual ask); then, through the
        queue with priority: the spoken phrase, then the level sound."""
        log.info("ALERT %s (ask %s)", ev.message, format(ev.ask, "f"))
        self.notify(ev.message, f"ask {format(ev.ask, 'f')}")
        if self.voice_on:
            self.enqueue(Spoken(PRICE, self.phrase(ev), phrase_key(ev.coin, ev.side, ev.level), ev.sound))
        else:
            self.play(ev.sound)                           # no voice: the sound is the alert, at once

    def _pronounce(self, coin: str) -> dict[str, str]:
        return {coin: coin, **self.cfg.voice.pronounce}

    def go_alert(self, ev: GoEvent) -> None:
        """Console line and notification at once; then, ahead of every waiting level and clock
        item: "B T C go up", then the GO sound (no voice: the sound at once)."""
        z = "–" if ev.z is None else z_text(ev.z)
        ask = "–" if ev.ask is None else format(ev.ask, "f")
        log.info("GO %s %s (z %s, ask %s)", ev.coin, ev.side, z, ask)
        self.notify(ev.message, f"z {z} · ask {ask}")
        if self.voice_on:
            self.enqueue(Spoken(GO, go_phrase(ev.coin, ev.side, self._pronounce(ev.coin)), go_key(ev.coin, ev.side),
                                self.go_sound))
        elif self.go_sound:
            self.play(self.go_sound)

    def fading_alert(self, ev: GoEvent) -> None:
        """Optional: console line, notification, and "sol fading up" as a price-priority item (no sound)."""
        z = "–" if ev.z is None else z_text(ev.z)
        log.info("FADING %s %s (z %s)", ev.coin, ev.side, z)
        self.notify(ev.message, f"z {z}")
        if self.voice_on:
            self.enqueue(Spoken(PRICE, fading_phrase(ev.coin, ev.side, self._pronounce(ev.coin)),
                                fading_key(ev.coin, ev.side)))

    def clock_alert(self, ev: ClockEvent) -> None:
        log.info("CLOCK %ss: %s", ev.at_s, ev.say)
        self.play(self.cfg.clock_sound)
        self.say(ev.say, CLOCK, key=clock_key(ev.at_s))
        self.notify("5-minute window", ev.say)

    # ------------------------------------------------------------------ outputs

    def _sound_arg(self, name: str) -> str:
        """afplay's argument: the checked GO sound file as is, otherwise a built-in name."""
        return name if name == self.go_sound and name.startswith("/") else sound_path(name)

    def play(self, name: str) -> None:
        if self.sound_on:
            self._fire_and_forget(AFPLAY, self._sound_arg(name))

    def notify(self, title: str, body: str) -> None:
        if self.notify_on:
            self._fire_and_forget(OSASCRIPT, *NOTIFY_SCRIPT, clean(body), clean(title))

    def say(self, text: str, kind: str = PRICE, *, key: str | None = None) -> None:
        """Queue one spoken message (no sound after it)."""
        if self.voice_on:
            self.enqueue(Spoken(kind, text, key))

    def enqueue(self, item: Spoken) -> None:
        """GO items go ahead of waiting price and clock items, price items ahead of waiting
        clock items (FIFO within each kind); then the drop rule. The item being played is
        not in the queue, so it is never affected."""
        item = Spoken(item.kind, clean(item.text), item.key, item.sound)
        if not item.text:
            return
        n_go = sum(1 for m in self.queue if m.kind == GO)
        n_price = sum(1 for m in self.queue if m.kind == PRICE)
        if item.kind == GO:
            self.queue.insert(n_go, item)                 # the queue is always [gos..., prices..., clocks...]
        elif item.kind == PRICE:
            self.queue.insert(n_go + n_price, item)
        else:
            self.queue.append(item)
        while len(self.queue) > self.cfg.voice_queue_max:
            victim = next((m for m in self.queue if m.kind == PRICE), None) or \
                next((m for m in self.queue if m.kind == GO), None)
            if victim is None:
                break                                     # only clock messages: keep them all
            self.queue.remove(victim)
            self.dropped.append(victim)
            log.info("voice queue full: dropped %r", victim.text)
        self._ensure_worker()
        self._wake.set()

    # -------------------------------------------------------------- pre-render

    def phrases(self, assets: Iterable[str]) -> dict[str, str]:
        """Every key -> text to pre-render: coin x side x level, each clock message, the GO
        phrase per coin x side, and the fading phrases only when fading is on."""
        out = {}
        assets = list(assets)
        for coin in assets:
            for side in SIDES:
                for lv in self.cfg.levels:
                    ev = LevelEvent(coin, side, lv.price, lv.price, lv.sound, 0)
                    out[phrase_key(coin, side, lv.price)] = clean(self.phrase(ev))
        for c in self.cfg.clock:
            out[clock_key(c.at_s)] = clean(c.say)
        for coin in assets:
            for side in SIDES:
                out[go_key(coin, side)] = clean(go_phrase(coin, side, self._pronounce(coin)))
                if self.fading:
                    out[fading_key(coin, side)] = clean(fading_phrase(coin, side, self._pronounce(coin)))
        return out

    def start_prepare(self, assets: Iterable[str]) -> None:
        """Pre-render in the background (never delays startup); alerts before it finishes
        simply use live speech."""
        if self._prepare_task is None:
            self._prepare_task = asyncio.create_task(self.prepare(list(assets)), name="prerender")

    async def prepare(self, assets: Iterable[str]) -> int:
        """Render every phrase to an AIFF file. Returns how many are ready to play."""
        if not self.voice_on:
            return 0
        wanted = self.phrases(assets)
        folder = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX))
        if is_forbidden_location(folder):
            shutil.rmtree(folder, ignore_errors=True)
            log.error("voice: temp folder %s is inside ~/Documents or ~/Downloads; not pre-rendering "
                      "(live speech is used instead)", folder)
            return 0
        self.render_dir = folder
        gate = asyncio.Semaphore(RENDER_CONCURRENCY)

        async def render(key: str, text: str) -> None:
            go = key.startswith("go_")                    # GO phrases: WAV, so their speech end can be read
            path = folder / f"{key}.{'wav' if go else 'aiff'}"
            async with gate:
                code = await self._run(SAY, "-r", self.rate, "-o", str(path), *(WAV_RENDER if go else ()), text,
                                       report=False)
            if code == 0 and path.is_file() and path.stat().st_size > 0:
                self.rendered[key] = path
                end = speech_end_ms(path) if go else None
                if end is not None:
                    self.speech_end_ms[key] = end

        await asyncio.gather(*(render(k, t) for k, t in wanted.items()))
        n = len(self.rendered)
        if n == len(wanted):
            log.info("voice: %d/%d phrases pre-rendered at %s words/min", n, len(wanted), self.rate)
        else:
            log.warning("voice: only %d/%d phrases pre-rendered; the rest are spoken live", n, len(wanted))
        return n

    def ready_file(self, key: str | None) -> Path | None:
        """The pre-rendered file for ``key`` if it is still there and not empty."""
        path = self.rendered.get(key) if key else None
        try:
            return path if path is not None and path.is_file() and path.stat().st_size > 0 else None
        except OSError:
            return None

    # ---------------------------------------------------------------- machinery

    def _ensure_worker(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._speak_loop(), name="voice")

    async def _speak(self, item: Spoken) -> None:
        path = self.ready_file(item.key)
        if path is not None:
            await self._run(AFPLAY, str(path))            # pre-rendered: starts at once
        else:
            await self._run(SAY, "-r", self.rate, item.text)   # fallback: live speech

    async def _speak_loop(self) -> None:
        while True:
            while not self.queue:
                self._wake.clear()
                await self._wake.wait()
            item = self.queue.popleft()
            self._speaking = True
            try:
                path = self.ready_file(item.key)
                end = self.speech_end_ms.get(item.key) if item.kind == GO and path is not None else None
                if end is not None and item.sound and self.sound_on:
                    await self._speak_go_with_gap(path, end, item.sound)
                else:
                    await self._speak(item)                # one at a time: wait until it has finished
                    if item.sound and self.sound_on:
                        await self._run(AFPLAY, self._sound_arg(item.sound))   # then the level sound
            finally:
                self._speaking = False

    async def _speak_go_with_gap(self, path: Path, speech_end: int, sound: str) -> None:
        """GO only: start the sound go_gap_ms after the phrase's speech ends (timed from the
        phrase's own start, so afplay's start-up delay cancels out), then wait for both."""
        phrase = asyncio.create_task(self._run(AFPLAY, str(path)))
        try:
            await asyncio.sleep((speech_end + self.go_gap_ms) / 1000)
            await self._run(AFPLAY, self._sound_arg(sound))
            await phrase
        finally:
            if not phrase.done():
                phrase.cancel()

    def _fire_and_forget(self, *argv: str) -> None:
        task = asyncio.create_task(self._run(*argv))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run(self, *argv: str, report: bool = True) -> int | None:
        """Start one command (argument list, no shell) and wait for it; never raises.
        Returns its exit code, or None if it could not start. If cancelled (shutdown),
        the command itself is stopped too."""
        try:
            proc = await self._spawn(*argv, stdin=asyncio.subprocess.DEVNULL,
                                     stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        except asyncio.CancelledError:
            raise
        except Exception as exc:                          # missing binary, permissions, ...
            if report:
                self._report_failure(argv[0], f"{type(exc).__name__}: {exc}")
            return None
        try:
            code = await proc.wait()
        except asyncio.CancelledError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass                                      # it had already finished
            raise
        if code != 0 and report:
            self._report_failure(argv[0], f"exit code {code}")
        return code

    def _report_failure(self, command: str, why: str) -> None:
        if command not in self._failed:                   # once per command, not per alert
            self._failed.add(command)
            log.error("alert output %s failed (%s); further failures of it are not logged", command, why)

    async def drain(self) -> None:
        """Wait until every queued message has been spoken and every sound/notification
        has finished (used by --test-alerts before exiting)."""
        while self.queue or self._speaking or self._tasks:
            await asyncio.sleep(0.05)

    async def close(self) -> None:
        """Stop pre-rendering, the voice worker and any running sound/notification, and
        delete the pre-rendered files (on shutdown)."""
        pending = [t for t in (self._prepare_task, self._worker, *self._tasks) if t is not None]
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if self.render_dir is not None:
            shutil.rmtree(self.render_dir, ignore_errors=True)
            self.render_dir = None
        self.rendered.clear()
