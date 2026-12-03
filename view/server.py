"""The local page server: three static files and one push-only WebSocket, on 127.0.0.1 only.

Security rules (CLAUDE.md hard rule 3, plan Revision 1):
- Binds to 127.0.0.1, never 0.0.0.0: nothing else on the network can reach it.
- Every request must carry ``Host: 127.0.0.1:<port>`` or ``Host: localhost:<port>``.
  A web page on another site that rebinds its DNS name to 127.0.0.1 still sends ITS
  OWN name as Host, so it is refused (403).
- The WebSocket (``/ws``) upgrades only if ``Origin`` is ``http://127.0.0.1:<port>`` or
  ``http://localhost:<port>``: other websites open in the same browser cannot read it.
- Only GET, and only an allow-list of exactly three paths, each mapped to a fixed file.
  No path from a request is ever used to look up a file.
- Every page response carries a Content-Security-Policy without 'unsafe-inline':
  scripts, styles and connections are limited to this server.
- The browser is never listened to: messages it sends are discarded (max 1 KB, larger
  ones close the connection). There is nothing it could ask for in phase 1.

Pushing: there is no timer. The app calls :meth:`PageServer.push` right after each tick
has built the snapshot, so the page sees a change as soon as the tick that picked it up.
At most ``push_hz`` pushes a second: a push that comes too soon after the last one is
not dropped but deferred to the earliest allowed moment (one pending push, which sends
the LATEST snapshot when it fires). An unchanged snapshot is never resent.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from websockets.asyncio.server import ServerConnection, broadcast, serve
from websockets.datastructures import Headers
from websockets.http11 import Request, Response

log = logging.getLogger("view.server")

HOST = "127.0.0.1"
STATIC_DIR = Path(__file__).resolve().parent / "static"
ROUTES: dict[str, tuple[str, str]] = {      # request path -> (file name, content type)
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
WS_PATH = "/ws"
MAX_INBOUND_BYTES = 1024


def csp(port: int) -> str:
    return (f"default-src 'self'; connect-src ws://127.0.0.1:{port} ws://localhost:{port}; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


def allowed_hosts(port: int) -> frozenset[str]:
    return frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})


def allowed_origins(port: int) -> frozenset[str]:
    return frozenset({f"http://127.0.0.1:{port}", f"http://localhost:{port}"})


class PageServer:
    """Serves the page and, when :meth:`push` is called (after each app tick), sends
    ``snapshot()`` to every open page: at most ``push_hz`` times a second, only when it changed."""

    def __init__(self, port: int, snapshot: Callable[[], dict], *, push_hz: int = 5,
                 static_dir: Path = STATIC_DIR) -> None:
        self.port = port                         # 0 in tests: the real port is set by start()
        self._snapshot = snapshot
        self._interval_s = 1.0 / push_hz
        self._static = static_dir
        self.clients: set[ServerConnection] = set()
        self._server: Any = None
        self._pending: asyncio.TimerHandle | None = None   # one deferred push (rate cap), or None
        self._last_sent: str | None = None
        self._last_sent_at: float | None = None             # event-loop clock of the last broadcast
        self.refused = 0                          # requests refused by the Host/Origin/path rules

    # ---------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        self._server = await serve(self._handler, HOST, self.port, process_request=self._process_request,
                                   max_size=MAX_INBOUND_BYTES, ping_interval=20, ping_timeout=20)
        self.port = self._server.sockets[0].getsockname()[1]
        log.info("page at http://%s:%d (local only)", HOST, self.port)

    async def stop(self) -> None:
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    @property
    def bound_address(self) -> str:
        return self._server.sockets[0].getsockname()[0]

    # ------------------------------------------------------------------- HTTP

    def _response(self, status: int, reason: str, body: bytes, content_type: str, *, page: bool = False) -> Response:
        headers = Headers([("Content-Type", content_type), ("Content-Length", str(len(body))),
                           ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                           ("Referrer-Policy", "no-referrer"), ("X-Frame-Options", "DENY")])
        if page:
            headers["Content-Security-Policy"] = csp(self.port)
        return Response(status, reason, headers, body)

    def _refuse(self, status: int, reason: str, why: str) -> Response:
        self.refused += 1
        log.warning("refused request: %s", why)
        return self._response(status, reason, f"{status} {reason}\n".encode(), "text/plain; charset=utf-8")

    def _process_request(self, connection: ServerConnection, request: Request) -> Response | None:
        """Runs before anything else for EVERY request. Returning a Response ends it;
        returning None lets the WebSocket handshake go ahead."""
        host = request.headers.get("Host")
        if host not in allowed_hosts(self.port):
            return self._refuse(403, "Forbidden", f"Host {host!r} not allowed")
        if getattr(request, "method", "GET") != "GET":
            return self._refuse(405, "Method Not Allowed", f"method {request.method!r}")
        path = request.path.split("?", 1)[0]
        if path == WS_PATH:
            origin = request.headers.get("Origin")
            if origin not in allowed_origins(self.port):
                return self._refuse(403, "Forbidden", f"WebSocket Origin {origin!r} not allowed")
            return None                                      # same-origin page: upgrade
        route = ROUTES.get(path)
        if route is None:
            return self._refuse(404, "Not Found", f"path {path[:80]!r} not served")
        name, ctype = route
        try:
            body = (self._static / name).read_bytes()        # fixed name from the table, never from the request
        except OSError:
            return self._response(404, "Not Found", b"404 Not Found\n", "text/plain; charset=utf-8")
        return self._response(200, "OK", body, ctype, page=True)

    # -------------------------------------------------------------- WebSocket

    async def _handler(self, ws: ServerConnection) -> None:
        self.clients.add(ws)
        try:
            await ws.send(self._encode())                    # the current state at once
            async for _ in ws:                               # anything the browser sends is ignored
                pass
        finally:
            self.clients.discard(ws)

    def _encode(self) -> str:
        return json.dumps(self._snapshot(), separators=(",", ":"))

    def push(self) -> None:
        """Send the current snapshot now (called by the app right after each tick). Too soon
        after the last send: deferred to the earliest allowed moment instead, coalescing any
        further calls, so the page still gets the newest state and never more than push_hz/s."""
        if not self.clients or self._pending is not None:
            return                                   # nobody to send to, or a deferred push will
        loop = asyncio.get_running_loop()
        if self._last_sent_at is not None:
            due = self._last_sent_at + self._interval_s
            if loop.time() < due:
                self._pending = loop.call_at(due, self._deferred_push)
                return
        self._send_now(loop)

    def _deferred_push(self) -> None:
        self._pending = None
        if self.clients:
            self._send_now(asyncio.get_running_loop())

    def _send_now(self, loop: asyncio.AbstractEventLoop) -> None:
        try:
            text = self._encode()
        except Exception:
            log.exception("snapshot failed")
            return
        if text != self._last_sent:
            self._last_sent = text
            self._last_sent_at = loop.time()
            broadcast(self.clients, text)
