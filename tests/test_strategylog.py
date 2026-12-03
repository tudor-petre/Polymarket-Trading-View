"""view/strategylog.py: CSV format, exact Decimal text, header once, UTC file per day,
a failed write logs once and never raises, the thread never touches the live buffers."""

from __future__ import annotations

import ast
import asyncio
import csv
import logging
from decimal import Decimal
from pathlib import Path

from view.strategylog import OUTCOME_COLUMNS, ROW_COLUMNS, StrategyLog

D = Decimal
T = 1_795_209_601_000                       # 2026-11-20 ... UTC (fixed epoch ms)


def row(**kw) -> dict:
    base = {"ts_ms": T, "window_start": T - 1_000, "coin": "BTC", "seconds_left": D("299.000"), "p0": "58211.20",
            "spot": "58300.10", "sigma_bps": D("0.612345"), "lead_bps": D("15.290000"), "z": D("1.234567"),
            "z_blend": None, "state": "WATCH", "leader_side": "Up", "up_ask": "0.905", "down_ask": "0.12",
            "up_bid": "0.88", "down_bid": "0.095"}
    base.update(kw)
    return base


def read(path: Path) -> list[list[str]]:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.reader(f))


def test_columns_are_in_the_requested_order() -> None:
    assert ROW_COLUMNS == ("ts_ms", "window_start", "coin", "seconds_left", "p0", "spot", "sigma_bps", "lead_bps",
                           "z", "z_blend", "state", "leader_side", "up_ask", "down_ask", "up_bid", "down_bid")
    assert OUTCOME_COLUMNS == ("window_start", "coin", "p0", "settlement_price", "outcome", "source")


def test_rows_are_exact_text_with_one_header_per_file(tmp_path) -> None:
    log = StrategyLog(tmp_path)
    log.add_row(row())
    log.write(log.take())
    log.add_row(row(ts_ms=T + 1000, z=D("1E-7")))
    log.write(log.take())
    lines = read(tmp_path / "2026-11-20.csv")
    assert lines[0] == list(ROW_COLUMNS) and lines.count(list(ROW_COLUMNS)) == 1
    first = dict(zip(ROW_COLUMNS, lines[1]))
    assert (first["p0"], first["spot"], first["up_ask"], first["down_bid"]) == ("58211.20", "58300.10", "0.905", "0.095")
    assert (first["seconds_left"], first["z"], first["z_blend"]) == ("299.000", "1.234567", "")
    assert dict(zip(ROW_COLUMNS, lines[2]))["z"] == "0.0000001"            # never "1E-7"


def test_the_utc_date_picks_the_file_and_outcomes_have_their_own(tmp_path) -> None:
    log = StrategyLog(tmp_path)
    midnight = 1_795_219_200_000                                          # 2026-11-21 00:00:00 UTC
    log.add_row(row(ts_ms=midnight - 1))
    log.add_row(row(ts_ms=midnight))
    log.add_outcome({"window_start": midnight - 300_000, "coin": "BTC", "p0": "58211.20",
                     "settlement_price": "58211.20", "outcome": "Up", "source": "next_p0"})
    log.write(log.take())
    assert sorted(p.name for p in tmp_path.iterdir()) == ["2026-11-20-outcomes.csv", "2026-11-20.csv", "2026-11-21.csv"]
    assert read(tmp_path / "2026-11-20-outcomes.csv")[1] == ["1795218900000", "BTC", "58211.20", "58211.20", "Up",
                                                              "next_p0"]


def test_a_failed_write_logs_once_never_raises_and_recovers(tmp_path, caplog) -> None:
    blocker = tmp_path / "logs"
    blocker.write_text("a file where the folder should be")
    log = StrategyLog(blocker / "strategy")
    with caplog.at_level(logging.INFO, logger="view.strategylog"):
        for _ in range(3):
            log.add_row(row())
            log.write(log.take())                                         # no exception
        assert caplog.text.count("write failed") == 1
        blocker.unlink()
        log.add_row(row())
        log.write(log.take())
    assert "writing again" in caplog.text
    assert len(read(blocker / "strategy" / "2026-11-20.csv")) == 2        # header + the row after recovery


async def test_flush_swaps_on_the_loop_and_the_thread_gets_only_the_batch(tmp_path, monkeypatch) -> None:
    log = StrategyLog(tmp_path)
    seen = {}

    def spy(batch):
        seen["batch"] = batch
        seen["live_rows_at_write"] = log.rows                            # what the thread could see
        StrategyLog.write(log, batch)

    monkeypatch.setattr(log, "write", spy)
    log.add_row(row())
    original = log.rows
    await log.flush()
    assert seen["batch"][0] is original and len(original) == 1
    assert seen["live_rows_at_write"] is not original and log.rows == []  # swapped before the thread ran
    assert len(read(tmp_path / "2026-11-20.csv")) == 2
    await log.flush()                                                     # nothing buffered: no write


def test_no_floats_in_the_log_module() -> None:
    tree = ast.parse((Path(__file__).resolve().parents[1] / "view" / "strategylog.py").read_text(encoding="utf-8"))
    assert "float" not in {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, float)]
    assert asyncio                                                        # (imported for the async test)


def test_go_rows_go_to_their_own_file_with_one_header(tmp_path) -> None:
    from view.strategylog import GO_COLUMNS

    assert GO_COLUMNS == ("ts_ms", "window_start", "coin", "side", "seconds_left", "z", "z_blend", "ask", "bid",
                          "alerted")
    log = StrategyLog(tmp_path)
    go = {"ts_ms": T, "window_start": T - 1_000, "coin": "XRP", "side": "Down", "seconds_left": D("34.919"),
          "z": D("2.854127"), "z_blend": D("2.600253"), "ask": "0.9800", "bid": "0.9600", "alerted": "true"}
    log.add_go(go)
    batch = log.take()
    assert len(batch) == 3 and batch[2] == [go] and log.gos == []
    log.write(batch)
    log.add_go({**go, "ts_ms": T + 5_000, "alerted": "false"})
    log.write(log.take())
    lines = read(tmp_path / "2026-11-20-go.csv")
    assert lines[0] == list(GO_COLUMNS) and len(lines) == 3
    assert lines[1] == [str(T), str(T - 1_000), "XRP", "Down", "34.919", "2.854127", "2.600253", "0.9800", "0.9600",
                        "true"]
    assert lines[2][-1] == "false"
