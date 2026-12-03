"""Strategy CSV log (step 5): one row per coin per second, plus one outcome row per window.

Files (UTC date, header once per file), under the gitignored repo folder logs/strategy/:
- ``YYYY-MM-DD.csv``: ROW_COLUMNS
- ``YYYY-MM-DD-outcomes.csv``: OUTCOME_COLUMNS
- ``YYYY-MM-DD-go.csv``: GO_COLUMNS, one row per GO transition at the tick it happens

Never slows or breaks the tick: the tick only appends to in-memory lists. ``take()`` swaps
the lists out ON THE EVENT LOOP; ``write(batch)`` runs in a worker thread and never touches
``self.rows`` / ``self.outcomes``. A failed write logs one error (and one line when writing
works again), drops that batch and carries on.

Every value is written as text: Decimal with format(d, "f") (exact, never a float repr),
None as an empty cell.
"""

from __future__ import annotations

import asyncio
import csv
import logging
import threading
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

log = logging.getLogger("view.strategylog")

DEFAULT_DIR = Path(__file__).resolve().parents[1] / "logs" / "strategy"
ROW_COLUMNS = ("ts_ms", "window_start", "coin", "seconds_left", "p0", "spot", "sigma_bps", "lead_bps", "z", "z_blend",
               "state", "leader_side", "up_ask", "down_ask", "up_bid", "down_bid")
OUTCOME_COLUMNS = ("window_start", "coin", "p0", "settlement_price", "outcome", "source")
GO_COLUMNS = ("ts_ms", "window_start", "coin", "side", "seconds_left", "z", "z_blend", "ask", "bid", "alerted")

Batch = tuple[list[dict], list[dict], list[dict]]          # (1 s rows, outcomes, GO transitions)


def cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def utc_day(ms: int) -> str:
    return datetime.fromtimestamp(ms // 1000, tz=timezone.utc).strftime("%Y-%m-%d")


class StrategyLog:
    def __init__(self, log_dir: Path = DEFAULT_DIR) -> None:
        self.dir = Path(log_dir)
        self.rows: list[dict] = []
        self.outcomes: list[dict] = []
        self.gos: list[dict] = []
        self._failing = False
        self._lock = threading.Lock()     # a cancelled flush's thread may still be writing at shutdown

    def add_row(self, row: dict) -> None:
        self.rows.append(row)

    def add_outcome(self, row: dict) -> None:
        self.outcomes.append(row)

    def add_go(self, row: dict) -> None:
        self.gos.append(row)

    def take(self) -> Batch:
        """Event loop only: hand over everything buffered and start empty lists."""
        batch = (self.rows, self.outcomes, self.gos)
        self.rows, self.outcomes, self.gos = [], [], []
        return batch

    def write(self, batch: Batch) -> None:
        """Worker thread (or the final flush): append a batch to its files. Never raises."""
        with self._lock:
            self._write(batch)

    def _write(self, batch: Batch) -> None:
        rows, outcomes, gos = batch
        try:
            files: dict[Path, tuple[tuple[str, ...], list[dict]]] = {}
            for r in rows:
                files.setdefault(self.dir / f"{utc_day(r['ts_ms'])}.csv", (ROW_COLUMNS, []))[1].append(r)
            for r in outcomes:
                files.setdefault(self.dir / f"{utc_day(r['window_start'])}-outcomes.csv", (OUTCOME_COLUMNS, []))[1].append(r)
            for r in gos:
                files.setdefault(self.dir / f"{utc_day(r['ts_ms'])}-go.csv", (GO_COLUMNS, []))[1].append(r)
            if files:
                self.dir.mkdir(parents=True, exist_ok=True)
            for path, (columns, items) in files.items():
                new = not path.exists() or path.stat().st_size == 0
                with path.open("a", newline="", encoding="utf-8") as f:
                    w = csv.writer(f)
                    if new:
                        w.writerow(columns)
                    w.writerows([cell(r.get(c)) for c in columns] for r in items)
        except Exception as exc:                       # never let logging break the app
            if not self._failing:
                self._failing = True
                log.error("strategy log: write failed (%s: %s); dropping rows until it works again",
                          type(exc).__name__, exc)
            return
        if self._failing and (rows or outcomes or gos):
            self._failing = False
            log.info("strategy log: writing again")

    async def flush(self) -> None:
        """Swap the buffers here (event loop), write the batch in a worker thread."""
        batch = self.take()
        if any(batch):
            await asyncio.to_thread(self.write, batch)
