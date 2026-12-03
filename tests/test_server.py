"""view/server.py: 127.0.0.1 only, Host and Origin checks, a three-path allow-list, CSP,
push-only WebSocket. Every test runs a real server on a throwaway 127.0.0.1 port and talks
to it with raw HTTP, so headers like Host and Origin can be set to anything."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
from pathlib import Path

import pytest
import websockets
from websockets.asyncio.client import connect

from view.server import HOST, ROUTES, PageServer, csp

PAGE = b"<!DOCTYPE html><title>view</title>"
JS = b"console.log('app');"
CSS = b"body{color:black}"


@pytest.fixture
def static_dir(tmp_path: Path) -> Path:
    d = tmp_path / "static"
    d.mkdir()
    (d / "index.html").write_bytes(PAGE)
    (d / "app.js").write_bytes(JS)
    (d / "style.css").write_bytes(CSS)
    (tmp_path / "config.yaml").write_text("secret: do-not-serve\n")     # next to static/, must never leak
    (d / "notes.txt").write_text("not on the allow-list\n")
    return d


@pytest.fixture
async def server(static_dir: Path):
    state = {"n": 0}

    def snapshot() -> dict:
        return {"n": state["n"], "price": "0.91"}

    s = PageServer(0, snapshot, push_hz=5, static_dir=static_dir)
    s.state = state
    await s.start()
    try:
        yield s
    finally:
        await s.stop()


async def raw(port: int, request_line: str, headers: dict[str, str] | None) -> tuple[int, dict[str, str], bytes]:
    """Send one hand-written HTTP request; return (status, headers lower-cased, body)."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    lines = [request_line] + [f"{k}: {v}" for k, v in (headers or {}).items()]
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
    await writer.drain()
    data = await asyncio.wait_for(reader.read(1 << 16), 5)
    writer.close()
    head, _, body = data.partition(b"\r\n\r\n")
    status_line, *header_lines = head.decode("latin-1").split("\r\n")
    hdrs = {k.strip().lower(): v.strip() for k, _, v in (h.partition(":") for h in header_lines)}
    return int(status_line.split()[1]), hdrs, body


async def get(port: int, path: str = "/", host: str | None = "default", **extra: str):
    headers = {} if host is None else {"Host": f"127.0.0.1:{port}" if host == "default" else host}
    headers.update(extra)
    return await raw(port, f"GET {path} HTTP/1.1", headers)


def ws_headers(port: int, origin: str | None, host: str | None = None) -> dict[str, str]:
    h = {"Host": host or f"127.0.0.1:{port}", "Upgrade": "websocket", "Connection": "Upgrade",
         "Sec-WebSocket-Key": base64.b64encode(os.urandom(16)).decode(), "Sec-WebSocket-Version": "13"}
    if origin is not None:
        h["Origin"] = origin
    return h


# ------------------------------------------------------------------- binding


async def test_binds_to_loopback_only(server) -> None:
    assert HOST == "127.0.0.1"
    assert server.bound_address == "127.0.0.1"
    src = (Path(__file__).resolve().parents[1] / "view" / "server.py").read_text(encoding="utf-8")
    assert "0.0.0.0" not in src.replace('never 0.0.0.0', '')        # only the comment may mention it


# ---------------------------------------------------------------- the page


@pytest.mark.parametrize(("path", "body", "ctype"), [("/", PAGE, "text/html"), ("/app.js", JS, "text/javascript"),
                                                     ("/style.css", CSS, "text/css"), ("/?v=2", PAGE, "text/html")])
async def test_allow_listed_paths_are_served_with_security_headers(server, path, body, ctype) -> None:
    status, h, got = await get(server.port, path)
    assert status == 200 and got == body
    assert h["content-type"].startswith(ctype)
    assert h["content-security-policy"] == csp(server.port)
    assert h["x-frame-options"] == "DENY" and h["cache-control"] == "no-store"
    assert h["x-content-type-options"] == "nosniff"


def test_csp_is_strict() -> None:
    policy = csp(8787)
    assert policy.startswith("default-src 'self'")
    assert "connect-src ws://127.0.0.1:8787 ws://localhost:8787" in policy
    assert "frame-ancestors 'none'" in policy
    assert "unsafe-inline" not in policy and "unsafe-eval" not in policy and "*" not in policy
    assert set(ROUTES) == {"/", "/app.js", "/style.css"}


@pytest.mark.parametrize("path", ["/index.html", "/config.yaml", "/../config.yaml", "/static/app.js",
                                  "/%2e%2e/config.yaml", "/notes.txt", "/app.js/", "//app.js", "/APP.JS",
                                  "/favicon.ico"])
async def test_anything_else_is_404_and_leaks_nothing(server, path) -> None:
    status, _, body = await get(server.port, path)
    assert status == 404
    assert b"do-not-serve" not in body and b"allow-list" not in body and JS not in body


async def test_localhost_host_is_accepted(server) -> None:
    status, _, body = await get(server.port, "/", host=f"localhost:{server.port}")
    assert status == 200 and body == PAGE


@pytest.mark.parametrize("host", ["evil.example:{port}", "evil.example", "127.0.0.1:1", "127.0.0.1", "localhost",
                                  "[::1]:{port}", "127.0.0.1:{port}.evil.example", "0.0.0.0:{port}",
                                  "192.168.1.10:{port}", "", None])
async def test_other_hosts_are_refused(server, host) -> None:
    """DNS rebinding: a page on evil.example resolved to 127.0.0.1 still sends Host: evil.example."""
    h = None if host is None else host.format(port=server.port)
    status, _, body = await get(server.port, "/", host=h)
    assert status == 403 and PAGE not in body


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "OPTIONS"])
async def test_only_get(server, method) -> None:
    status, _, body = await raw(server.port, f"{method} / HTTP/1.1",
                                {"Host": f"127.0.0.1:{server.port}", "Content-Length": "0"})
    assert status in (400, 405) and PAGE not in body


# --------------------------------------------------------------- WebSocket


@pytest.mark.parametrize("origin", ["http://127.0.0.1:{port}", "http://localhost:{port}"])
async def test_same_origin_websocket_gets_the_snapshot(server, origin) -> None:
    status, h, _ = await raw(server.port, "GET /ws HTTP/1.1", ws_headers(server.port, origin.format(port=server.port)))
    assert status == 101 and h["upgrade"].lower() == "websocket"


@pytest.mark.parametrize("origin", [None, "http://evil.example", "null", "https://127.0.0.1:{port}",
                                    "http://127.0.0.1:1", "http://127.0.0.1:{port}.evil.example",
                                    "http://localhost", "file://"])
async def test_websocket_from_any_other_origin_is_refused(server, origin) -> None:
    o = None if origin is None else origin.format(port=server.port)
    status, _, _ = await raw(server.port, "GET /ws HTTP/1.1", ws_headers(server.port, o))
    assert status == 403


async def test_websocket_with_rebinding_host_is_refused_even_with_good_origin(server) -> None:
    good = f"http://127.0.0.1:{server.port}"
    status, _, _ = await raw(server.port, "GET /ws HTTP/1.1",
                             ws_headers(server.port, good, host=f"evil.example:{server.port}"))
    assert status == 403


async def test_pushes_snapshots_and_ignores_the_browser(server) -> None:
    async with connect(f"ws://127.0.0.1:{server.port}/ws", origin=f"http://127.0.0.1:{server.port}") as ws:
        first = json.loads(await asyncio.wait_for(ws.recv(), 2))
        assert first == {"n": 0, "price": "0.91"}
        await ws.send("please place an order")                   # ignored: nothing to ask for
        server.state["n"] = 1
        server.push()                                            # what the app does after each tick
        update = json.loads(await asyncio.wait_for(ws.recv(), 2))
        assert update["n"] == 1


async def _open(server):
    ws = await connect(f"ws://127.0.0.1:{server.port}/ws", origin=f"http://127.0.0.1:{server.port}")
    await asyncio.wait_for(ws.recv(), 2)                         # the snapshot sent on connect
    return ws


async def _drain(ws, seconds: float) -> list[dict]:
    got, loop = [], asyncio.get_running_loop()
    t_end = loop.time() + seconds
    while (left := t_end - loop.time()) > 0:
        try:
            got.append(json.loads(await asyncio.wait_for(ws.recv(), left)))
        except TimeoutError:
            break
    return got


async def test_push_rate_is_at_most_push_hz(server) -> None:
    ws = await _open(server)
    try:
        loop = asyncio.get_running_loop()
        t_end = loop.time() + 1.0
        while loop.time() < t_end:                               # worst case: a push every 10 ms
            server.state["n"] += 1
            server.push()
            await asyncio.sleep(0.01)
        got = await _drain(ws, 0.4)                              # let a deferred push land
        assert 4 <= len(got) <= 7                                # ~5 per second over ~1.2 s, never 100
        assert got[-1]["n"] == server.state["n"]                 # the LATEST state still arrives
    finally:
        await ws.close()


async def test_nothing_is_pushed_without_a_tick(server) -> None:
    """No timer any more: the page only gets what push() (called after each tick) sends."""
    ws = await _open(server)
    try:
        server.state["n"] = 5
        assert await _drain(ws, 0.6) == []
    finally:
        await ws.close()


async def test_push_is_immediate_when_allowed(server) -> None:
    ws = await _open(server)
    try:
        await asyncio.sleep(0.25)                                # past the 200 ms cap since the last send
        loop = asyncio.get_running_loop()
        server.state["n"] = 1
        t0 = loop.time()
        server.push()
        msg = json.loads(await asyncio.wait_for(ws.recv(), 1))
        assert msg["n"] == 1 and loop.time() - t0 < 0.05
    finally:
        await ws.close()


async def test_too_soon_push_is_deferred_not_dropped(server) -> None:
    ws = await _open(server)
    try:
        await asyncio.sleep(0.25)
        loop = asyncio.get_running_loop()
        server.state["n"] = 1
        server.push()
        first = json.loads(await asyncio.wait_for(ws.recv(), 1))
        t_first = loop.time()
        await asyncio.sleep(0.02)
        server.state["n"] = 2
        server.push()                                            # too soon: deferred ...
        server.state["n"] = 3
        server.push()                                            # ... and coalesced with this one
        second = json.loads(await asyncio.wait_for(ws.recv(), 1))
        waited = loop.time() - t_first
        assert (first["n"], second["n"]) == (1, 3)               # newest state, sent once
        assert 0.15 <= waited <= 0.35                            # at the 200 ms cap, not dropped
        assert await _drain(ws, 0.4) == []                       # no duplicate
    finally:
        await ws.close()


async def test_push_without_clients_does_nothing(server) -> None:
    server.state["n"] = 9
    server.push()
    assert server._pending is None and server._last_sent is None


async def test_stop_cancels_a_pending_push(static_dir: Path) -> None:
    state = {"n": 0}
    s = PageServer(0, lambda: dict(state), push_hz=5, static_dir=static_dir)
    await s.start()
    ws = await _open(s)
    state["n"] = 1
    s.push()                                                     # too soon after the connect send? no:
    state["n"] = 2                                               # the connect send does not count, so
    s.push()                                                     # this second push is the deferred one
    assert s._pending is not None
    await s.stop()
    assert s._pending is None
    await ws.close()


async def test_unchanged_snapshot_is_not_resent(server) -> None:
    async with connect(f"ws://127.0.0.1:{server.port}/ws", origin=f"http://127.0.0.1:{server.port}") as ws:
        await ws.recv()
        server.state["n"] = 7
        server.push()
        await asyncio.wait_for(ws.recv(), 2)
        await asyncio.sleep(0.25)
        server.push()                                            # a tick with nothing new
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.6)                # nothing new: nothing sent


async def test_oversized_browser_message_closes_the_connection(server) -> None:
    async with connect(f"ws://127.0.0.1:{server.port}/ws", origin=f"http://127.0.0.1:{server.port}") as ws:
        await ws.recv()
        await ws.send("x" * 4096)
        with pytest.raises(websockets.ConnectionClosed) as caught:
            for _ in range(20):
                await asyncio.wait_for(ws.recv(), 2)
        assert caught.value.rcvd is not None and caught.value.rcvd.code == 1009     # message too big


async def test_refusals_are_counted(server) -> None:
    before = server.refused
    await get(server.port, "/", host="evil.example")
    await get(server.port, "/nope")
    assert server.refused == before + 2


def test_static_lookup_never_uses_the_request_path() -> None:
    """The file name comes from the ROUTES table only."""
    src = (Path(__file__).resolve().parents[1] / "view" / "server.py").read_text(encoding="utf-8")
    assert re.search(r"self\._static / name\b", src)
    assert "self._static / path" not in src and "request.path)" not in src
