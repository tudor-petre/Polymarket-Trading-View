# Adapted from Polymarket-5min-Crypto-Bot tests/conftest.py (copied 2026-12-02)
"""Shared fixtures. No test touches the internet or the real credentials file: exchanges
are faked, and WebSocket tests use throwaway servers on 127.0.0.1."""

from __future__ import annotations

import asyncio
import contextlib
import copy
from pathlib import Path

import pytest
import yaml

REPO_CONFIG = Path(__file__).resolve().parents[1] / "config.yaml"


@pytest.fixture
def cfg():
    from view.config import load_config

    return load_config(REPO_CONFIG)


@pytest.fixture
def raw() -> dict:
    """A fresh, mutable copy of the repo's config.yaml (for validation tests)."""
    return copy.deepcopy(yaml.safe_load(REPO_CONFIG.read_text(encoding="utf-8")))


# ------------------------------------------------- saved public API responses

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str):
    """Real public (unauthenticated) API responses saved 2026-11-20 by the bot project."""
    import json

    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ------------------------------------------------------------- fakes (no network)


class FakeClient:
    """Stands in for AsyncPolymarketUS: answers GETs from a table or raises."""

    def __init__(self, responses=None, raises=None):
        self.responses = responses or {}
        self.raises = raises
        self.calls: list[tuple[str, dict | None]] = []
        self.closed = False

    async def get(self, path, *, query=None):
        self.calls.append((path, query))
        if self.raises is not None:
            raise self.raises
        value = self.responses[path]
        return value(query) if callable(value) else value

    async def close(self):
        self.closed = True


class VirtualTimeLoop(asyncio.SelectorEventLoop):
    """Event loop on virtual time: whenever nothing is ready, time jumps to the next timer.
    Every asyncio.sleep, wait_for and the limiter's spacing then run on one fake clock."""

    def __init__(self) -> None:
        super().__init__()
        self._vt = 0.0
        real_select = self._selector.select

        def select(timeout=None):
            ready = real_select(0)
            if ready:
                return ready
            if timeout is None:
                raise RuntimeError("virtual-time loop would block forever")
            self._vt += max(timeout, 0.0)
            return ready

        self._selector.select = select

    def time(self) -> float:
        return self._vt


class ScriptedConnector:
    """Stands in for MarketDataConnector: each connect() follows ``decide(n, now_s)``:
    "401" / "403json" (auth rejections), "403cf" / "503" (other HTTP answers), "timeout",
    "ok" (connects, then the socket drops), or "hang" (connect never returns)."""

    def __init__(self, decide, clock=None) -> None:
        self.decide = decide
        self.clock = clock or (lambda: 0.0)
        self.attempts: list[tuple[float, str]] = []

    def redact(self, text: str) -> str:
        return text

    @contextlib.asynccontextmanager
    async def connect(self, **kw):
        from view.exchange import HandshakeRejected

        step = self.decide(len(self.attempts), self.clock())
        self.attempts.append((self.clock(), step))
        if step == "hang":
            await asyncio.Event().wait()
        if step == "timeout":
            raise TimeoutError
        if step in ("401", "403json", "403cf", "503"):
            status = int(step[:3])
            raise HandshakeRejected(f"InvalidStatus: server rejected WebSocket connection: HTTP {status}", status,
                                    step in ("401", "403json"))
        yield DroppingSession()


class DroppingSession:
    async def recv(self):
        await asyncio.sleep(1.0)
        raise OSError("connection dropped")

    async def subscribe_market_data(self, rid, slugs):
        pass

    async def unsubscribe_market_data(self, rid):
        pass
