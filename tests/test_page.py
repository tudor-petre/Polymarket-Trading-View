"""view/static/: the page follows the CSP and the read-only rule, and matches the snapshot.

- Exactly three files; nothing external (no http(s)://, no protocol-relative URLs, no fonts).
- index.html: no inline <script> or <style>, no style="" or on*="" attributes; the one script
  and the one stylesheet are the two allow-listed same-origin paths.
- app.js: receive-only (never sends, no fetch/XHR), never builds HTML from strings, connects
  only to ws://<this host>/ws, and every element id it uses exists.
- Contract: every snapshot field the page reads exists in what view/state.py builds.
"""

from __future__ import annotations

import re
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path

import pytest

from view.server import ROUTES, STATIC_DIR, PageServer, csp

HTML = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
JS_SOURCE = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
# Code only: whole-line // comments and /* */ blocks removed, so a comment that SAYS
# "never innerHTML" is not mistaken for using it. (Not a naive "//" strip: that would
# also cut the "ws://" in the WebSocket URL.)
JS = re.sub(r"/\*.*?\*/", "", "\n".join(l for l in JS_SOURCE.splitlines() if not l.lstrip().startswith("//")),
            flags=re.S)
CSS = (STATIC_DIR / "style.css").read_text(encoding="utf-8")


class Collect(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict]] = []
        self.script_bodies: list[str] = []
        self._in_script = False

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        self._in_script = tag == "script"

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_script = False

    def handle_data(self, data):
        if self._in_script and data.strip():
            self.script_bodies.append(data)


@pytest.fixture(scope="module")
def page() -> Collect:
    c = Collect()
    c.feed(HTML)
    return c


# --------------------------------------------------------------------- files


def test_exactly_the_three_allow_listed_files() -> None:
    files = {p.name for p in STATIC_DIR.iterdir() if p.is_file()}
    assert files == {name for name, _ in ROUTES.values()} == {"index.html", "app.js", "style.css"}


@pytest.mark.parametrize("name", ["index.html", "app.js", "style.css"])
def test_nothing_external(name: str) -> None:
    text = (STATIC_DIR / name).read_text(encoding="utf-8")
    assert not re.search(r"https?://", text, re.I)
    assert not re.search(r"""(src|href)\s*=\s*["']//""", text, re.I)        # protocol-relative
    assert "@import" not in text and "@font-face" not in text and "url(" not in text


# ----------------------------------------------------------------- index.html


def test_no_inline_script_or_style(page: Collect) -> None:
    assert page.script_bodies == []
    assert not [t for t, _ in page.tags if t == "style"]
    assert not [(t, a) for t, a in page.tags if "style" in a]
    assert not [(t, k) for t, a in page.tags for k in a if k.lower().startswith("on")]   # onclick= etc.
    assert "javascript:" not in HTML.lower()


def test_only_the_allow_listed_script_and_stylesheet(page: Collect) -> None:
    scripts = [a for t, a in page.tags if t == "script"]
    links = [a for t, a in page.tags if t == "link"]
    assert scripts == [{"src": "/app.js", "defer": None}]
    assert links == [{"rel": "stylesheet", "href": "/style.css"}]
    for _, a in page.tags:
        for attr in ("src", "href", "action"):
            if attr in a:
                assert a[attr] in ROUTES, a


def test_page_says_read_only_and_proxy() -> None:
    assert "read-only" in HTML and "no orders" in HTML
    assert "proxy, not the settlement index" in HTML
    assert "<form" not in HTML.lower() and "<button" not in HTML.lower() and "<input" not in HTML.lower()


# --------------------------------------------------------------------- app.js


def test_js_is_receive_only_and_builds_no_html() -> None:
    for banned in (".send(", "fetch(", "XMLHttpRequest", "sendBeacon", "innerHTML", "outerHTML",
                   "insertAdjacentHTML", "document.write", "eval(", "new Function", "setAttribute(\"style\"",
                   "localStorage", "sessionStorage", "document.cookie", "postMessage", "window.open("):
        assert banned not in JS, banned
    assert re.findall(r"new WebSocket\(([^)]*)\)", JS) == ["`ws://${location.host}/ws`"]
    assert not re.search(r"setTimeout\(\s*[\"'`]", JS)                       # no string-eval timers


def test_every_element_id_used_by_js_exists() -> None:
    used = set(re.findall(r"""\$\(\s*["']([\w-]+)["']\s*\)""", JS))
    defined = set(re.findall(r'\bid="([\w-]+)"', HTML))
    assert used and used <= defined, used - defined


def test_every_class_the_js_queries_exists_in_the_template() -> None:
    queried = set(re.findall(r"""(?:q|querySelector(?:All)?)\(\s*["']\.([\w-]+)""", JS))
    classes = set(re.findall(r'class="([^"]+)"', HTML))
    defined = {c for group in classes for c in group.split()}
    assert queried and queried <= defined, queried - defined


def test_every_css_class_set_by_js_is_styled() -> None:
    set_by_js = {"is-stale", "is-off", "leader", "page-stale", "pos", "neg", "hidden", "chip-ok", "chip-warn",
                 "chip-bad", "banner-bad", "banner-warn", "banner-info", "phase-wait", "phase-entry",
                 "phase-lastcall", "phase-avg", "k-price"}
    for cls in set_by_js:
        assert re.search(rf"\.{cls}\b", CSS) or cls == "k-price" and ".alert-list .k-price" in CSS, cls


def test_js_handles_every_status_and_book_state() -> None:
    from view import state

    for st in ("ok", "stale", "disconnected", "no_window", "key_rejected", "clock_skew", "clock_unchecked"):
        assert re.search(rf"\b{st}:", JS), st
    for book in (state.BOOK_DISCONNECTED, state.BOOK_KEY_REJECTED, state.BOOK_CLOCK_SKEW, state.BOOK_CLOCK_UNCHECKED):
        assert f"{book}: [" in JS, book


# ---------------------------------------------------- contract with state.py


def test_every_snapshot_field_the_page_reads_exists(cfg) -> None:
    from tests.test_state import NOW, book, coin
    from view.exchange import parse_market
    from view.markets import window_from_market
    from view.state import AlertLine, ClockInfo, build_snapshot
    from tests.conftest import load_fixture

    w, _ = window_from_market(parse_market(load_fixture("market_resolved_btc_5m.json")["market"]), cfg)
    s = build_snapshot(cfg, now_ms=NOW, coins=[coin(w, book=book())], book_state="connected",
                       spot_connected={"coinbase": True}, clock=ClockInfo(6000, 100),
                       alerts=[AlertLine(NOW, "price", "BTC Up 91 (ask 0.92)", NOW - NOW % 300_000, coin="BTC",
                                         side="Up", level=Decimal("0.91"), ask=Decimal("0.92"))])
    c, a = s["coins"][0], s["alerts"][0]
    for key in set(re.findall(r"\bs\.(\w+)", JS)):
        assert key in s, f"s.{key}"
    for key in set(re.findall(r"\bc\.(\w+)", JS)) - {"status"}:
        assert key in c, f"c.{key}"
    for key in set(re.findall(r"\ba\.(\w+)", JS)):
        assert key in a, f"a.{key}"
    for key in set(re.findall(r"s\.clock\.(\w+)", JS)):
        assert key in s["clock"], f"s.clock.{key}"
    for key in set(re.findall(r"s\.feeds\.(\w+)", JS)):
        assert key in s["feeds"], f"s.feeds.{key}"
    for key in set(re.findall(r"\bp\.(\w+)", JS)):
        assert key in s["phases"], f"p.{key}"
    for side in ("up", "down"):
        assert set(c[side]) == {"bid", "ask", "bid_c", "ask_c"}


# ------------------------------------------------------ served by the real server


async def test_real_page_files_are_served_with_the_csp() -> None:
    from tests.test_server import get

    server = PageServer(0, lambda: {}, push_hz=5)           # the real static directory
    await server.start()
    try:
        for path, (name, ctype) in ROUTES.items():
            status, headers, body = await get(server.port, path)
            assert status == 200 and body == (STATIC_DIR / name).read_bytes()
            assert headers["content-type"] == ctype
            assert headers["content-security-policy"] == csp(server.port)
            assert "unsafe-inline" not in headers["content-security-policy"]
    finally:
        await server.stop()


def test_read_only_scan_covers_the_page() -> None:
    from tests.test_readonly_scan import view_files

    names = {str(p.relative_to(Path(STATIC_DIR).parent)) for p in view_files()}
    assert {"static/index.html", "static/app.js", "static/style.css"} <= names
