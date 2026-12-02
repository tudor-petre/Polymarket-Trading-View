"""macOS alert output: sound (afplay), voice (say, ONE queue) and notifications (osascript).

Rules (CLAUDE.md "Alerts"):
- Every command is started with ``asyncio.create_subprocess_exec`` and an argument LIST:
  no shell is ever involved, so no text can be interpreted as a command.
- Nothing blocks the event loop: sounds are fire-and-forget tasks; speech runs in one
  background worker; notifications are fire-and-forget.
- Speech goes through ONE queue so messages never talk over each other. When more than
  ``voice_queue_max`` messages are waiting, the oldest PRICE message is dropped; clock
  messages are never dropped.
- Notification text is passed to AppleScript as ``argv`` items (``on run argv``), never
  pasted into the script source, so quotes or backslashes in it cannot change the script.
  Control characters are removed and leading dashes stripped (so text can never be read
  as a command-line option).
- Each output can be turned off in config.yaml (``alerts.outputs``); ``--no-voice``
  turns speech off for one run. Every alert also gets a timestamped console line.
- A missing or failing command is logged once per command and never crashes the app.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from view.alerts import ClockEvent, LevelEvent
from view.config import AlertsConfig

log = logging.getLogger("view.alerts")

SOUNDS_DIR = "/System/Library/Sounds"
AFPLAY, SAY, OSASCRIPT = "/usr/bin/afplay", "/usr/bin/say", "/usr/bin/osascript"
NOTIFY_SCRIPT = ("-e", "on run argv",
                 "-e", "display notification (item 1 of argv) with title (item 2 of argv)",
                 "-e", "end run")
PRICE, CLOCK = "price", "clock"
MAX_TEXT = 200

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


@dataclass(frozen=True)
class Spoken:
    kind: str           # PRICE or CLOCK
    text: str


class Notifier:
    def __init__(self, cfg: AlertsConfig, *, voice: bool | None = None, spawn: Spawn | None = None) -> None:
        o = cfg.outputs
        self.cfg = cfg
        self.sound_on = o.sound
        self.voice_on = o.voice if voice is None else (o.voice and voice)
        self.notify_on = o.notification
        self._spawn: Spawn = spawn or asyncio.create_subprocess_exec
        self.queue: deque[Spoken] = deque()
        self.dropped: list[Spoken] = []                 # price messages dropped from the queue
        self._wake = asyncio.Event()
        self._worker: asyncio.Task | None = None
        self._speaking = False
        self._tasks: set[asyncio.Task] = set()          # fire-and-forget commands still running
        self._failed: set[str] = set()                  # commands already reported as failing

    # ------------------------------------------------------------------- alerts

    def level_alert(self, ev: LevelEvent) -> None:
        """e.g. "ETH Up 91": console line, level sound, spoken text, notification with the ask."""
        log.info("ALERT %s (ask %s)", ev.message, format(ev.ask, "f"))
        self.play(ev.sound)
        self.say(ev.message, PRICE)
        self.notify(ev.message, f"ask {format(ev.ask, 'f')}")

    def clock_alert(self, ev: ClockEvent) -> None:
        log.info("CLOCK %ss: %s", ev.at_s, ev.say)
        self.play(self.cfg.clock_sound)
        self.say(ev.say, CLOCK)
        self.notify("5-minute window", ev.say)

    # ------------------------------------------------------------------ outputs

    def play(self, name: str) -> None:
        if self.sound_on:
            self._fire_and_forget(AFPLAY, sound_path(name))

    def notify(self, title: str, body: str) -> None:
        if self.notify_on:
            self._fire_and_forget(OSASCRIPT, *NOTIFY_SCRIPT, clean(body), clean(title))

    def say(self, text: str, kind: str = PRICE) -> None:
        """Queue one spoken message; see the drop rule in the module docstring."""
        if not self.voice_on:
            return
        text = clean(text)
        if not text:
            return
        self.queue.append(Spoken(kind, text))
        while len(self.queue) > self.cfg.voice_queue_max:
            oldest_price = next((m for m in self.queue if m.kind == PRICE), None)
            if oldest_price is None:
                break                                     # only clock messages: keep them all
            self.queue.remove(oldest_price)
            self.dropped.append(oldest_price)
            log.info("voice queue full: dropped %r", oldest_price.text)
        self._ensure_worker()
        self._wake.set()

    # ---------------------------------------------------------------- machinery

    def _ensure_worker(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._speak_loop(), name="voice")

    async def _speak_loop(self) -> None:
        while True:
            while not self.queue:
                self._wake.clear()
                await self._wake.wait()
            msg = self.queue.popleft()
            self._speaking = True
            try:
                await self._run(SAY, msg.text)            # one at a time: wait until it has finished
            finally:
                self._speaking = False

    def _fire_and_forget(self, *argv: str) -> None:
        task = asyncio.create_task(self._run(*argv))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run(self, *argv: str) -> None:
        """Start one command (argument list, no shell) and wait for it; never raises.
        If cancelled (shutdown), the command itself is stopped too."""
        try:
            proc = await self._spawn(*argv, stdin=asyncio.subprocess.DEVNULL,
                                     stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        except asyncio.CancelledError:
            raise
        except Exception as exc:                          # missing binary, permissions, ...
            self._report_failure(argv[0], f"{type(exc).__name__}: {exc}")
            return
        try:
            code = await proc.wait()
        except asyncio.CancelledError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass                                      # it had already finished
            raise
        if code != 0:
            self._report_failure(argv[0], f"exit code {code}")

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
        """Stop the voice worker and any running sound/notification (on shutdown)."""
        pending = [t for t in (self._worker, *self._tasks) if t is not None]
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
