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
    assert "Polymarket US · read-only" in HTML
    assert "a proxy, not the CF Benchmarks RTI" in HTML and "Spot proxy" in HTML
    assert "ties go to Up" in HTML
    assert "<form" not in HTML.lower() and "<input" not in HTML.lower() and "<select" not in HTML.lower()
    # Exactly one button: the local Recent "Show all / Show less" toggle (not a form button).
    assert re.findall(r"<button\b[^>]*>", HTML) == [
        '<button id="recent-toggle" class="link-button hidden" type="button" aria-expanded="false">']


# ------------------------------------------------- fits the window, no page scroll


def _rule(selector: str, css: str = CSS) -> str:
    m = re.search(rf"(?m)^{re.escape(selector)}\s*\{{([^}}]*)\}}", css)
    assert m, selector
    return m.group(1)


def test_page_itself_never_scrolls_at_normal_sizes() -> None:
    assert re.search(r"overflow:\s*hidden", _rule("html, body"))
    page = _rule(".page")
    assert "height: 100vh" in page and re.search(r"overflow:\s*hidden", page)
    main = _rule(".main-row")
    assert "min-height: 0" in main and re.search(r"flex:\s*1 1 auto", main)
    for sel in (".alerts-col", ".coin-grid", ".recent", ".coin"):
        assert "min-height: 0" in _rule(sel), sel                 # flex/grid children may shrink
    assert re.search(r"overflow-y:\s*auto", _rule(".recent-list"))  # the ONLY scroller: inside its panel


def test_small_windows_scroll_instead_of_clipping() -> None:
    m = re.search(r"@media \(max-height: 639px\)[^{]*\{(.*?)\n\}", CSS, re.S)
    assert m and re.search(r"html, body \{ overflow: auto; \}", m.group(1))
    assert re.search(r"@media \(max-height: 760px\)\s*\{[^}]*\.footnote \{ display: none; \}", CSS)


def test_big_sizes_scale_with_the_viewport_height() -> None:
    for sel in (".countdown", ".latest-title", ".tile-ask"):
        assert re.search(r"font-size:\s*clamp\([^)]*vh[^)]*\)", _rule(sel)), sel


def test_nothing_below_the_main_row_and_header_is_inside_the_clock_card() -> None:
    body = HTML.split('<div class="main-row">', 1)[1].split("<template", 1)[0]
    assert "<footer" not in HTML and "footnote" not in body
    clock = HTML.split('<section class="card clock-card">', 1)[1].split("</section>", 1)[0]
    assert "5m Trading View" in clock and 'id="conn"' in clock and 'id="local-clock"' in clock
    assert clock.index('id="next-phase"') < clock.index('id="window-times"')   # window line under "Next:"


def test_recent_toggle_is_wired_locally() -> None:
    assert 'addEventListener("click", onRecentToggle)' in JS
    toggle = JS.split("function onRecentToggle()", 1)[1].split("\n  }", 1)[0]
    assert "recentExpanded = !recentExpanded" in toggle and "renderRecent" in toggle
    assert "RECENT_COLLAPSED = 3" in JS and "Show all (" in JS and "Show less" in JS


def test_segment_labels_draw_above_the_now_marker() -> None:
    label, marker = _rule(".seg-label"), _rule(".now-marker")
    z = lambda rule: int(re.search(r"z-index:\s*(\d+)", rule).group(1))   # noqa: E731
    assert z(label) > z(marker) and "text-shadow" in label and "width: 4px" in marker


# --------------------------------------------------------- redesign structure (UI Step 3)


def test_redesign_structure_is_present() -> None:
    ids = set(re.findall(r'\bid="([\w-]+)"', HTML))
    assert {"latest-alert", "latest-title", "latest-ask", "latest-when", "latest-sub", "alerts", "levels-grid",
            "timebar", "seg-wait", "seg-risk", "seg-safe", "seg-last", "seg-locked", "phase-marker", "countdown",
            "next-phase", "window-times", "voice-pill", "local-clock", "conn", "banners", "coins",
            "coin-template", "state-template"} <= ids
    for label in ("Latest alert", "Recent", "Levels hit this window", "No price alerts yet this session",
                  "Wait", "Risk", "Safe", "Last", "Locked", "To beat"):
        assert label in HTML, label
    assert [t for t in re.findall(r'class="tick tick-\d">([^<]+)<', HTML)] == \
        ["0:00", "1:00", "2:00", "3:00", "4:00", "5:00"]


SPEC_TOKENS = {
    "--bg": "#0A0C11", "--surface": "#12161F", "--surface-2": "#181D28", "--border": "#222838",
    "--border-2": "#262C3B", "--divider": "#1C2130", "--text": "#E6E8EE", "--text-strong": "#F4F6FA",
    "--muted": "#9097A6", "--muted-2": "#7D8496", "--up": "#1F7A50", "--up-text": "#7FD9A8",
    "--up-bright": "#5FD49A", "--down": "#C2413E", "--down-text": "#FF9B95", "--down-bright": "#FF8A8F",
    "--wait": "#333B4C", "--last": "#E0A93A", "--alert-up-bg": "#0F2A1D", "--alert-up-border": "#1F7A50",
    "--alert-down-bg": "#2B1518", "--alert-down-border": "#5A2328", "--clock-dot": "#6B7385",
    "--btc": "#F7931A", "--eth": "#7B8CF2", "--sol": "#A97CF8", "--xrp": "#4C9BFF",
}


def test_css_has_the_spec_colour_tokens() -> None:
    root = re.search(r":root\s*\{(.*?)\}", CSS, re.S).group(1)
    tokens = dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", root))
    for name, value in SPEC_TOKENS.items():
        assert tokens.get(name, "").strip().upper() == value.upper(), name


def test_system_font_stacks_and_no_font_files() -> None:
    assert "-apple-system, BlinkMacSystemFont, system-ui, sans-serif" in CSS
    assert 'ui-monospace, "SF Mono", Menlo, monospace' in CSS
    assert re.search(r"\.num\s*\{[^}]*tabular-nums", CSS)
    assert "@font-face" not in CSS and "url(" not in CSS and "Geist" not in CSS


def test_every_state_class_the_redesign_uses_is_styled(cfg) -> None:
    for cls in ("is-up", "is-down", "is-empty", "is-old", "is-hit-up", "is-hit-down", "lg-cell", "lg-coin",
                "rl-dot", "dot-up", "dot-down", "rl-ask", "rl-time", "state-card", "is-bad", "is-warn",
                "now-marker", "leader", "is-stale"):
        assert re.search(rf"\.{cls}\b", CSS), cls
    for coin in cfg.assets:
        assert re.search(rf"\.badge-{coin.lower()}\b", CSS), coin


def test_timebar_defaults_match_the_configured_phases(cfg) -> None:
    p, w = cfg.phases, cfg.settlement.window_seconds
    expected = {"wait": (0, p.risk_s), "risk": (p.risk_s, p.safe_s), "safe": (p.safe_s, p.last_call_s),
                "last": (p.last_call_s, p.averaging_s), "locked": (p.averaging_s, w)}
    for seg, (start, end) in expected.items():
        rule = re.search(rf"\.seg-{seg}\s*\{{([^}}]*)\}}", CSS).group(1)
        left = float(re.search(r"left:\s*([\d.]+)", rule).group(1))
        width = float(re.search(r"width:\s*([\d.]+)%", rule).group(1))
        assert left == pytest.approx(start / w * 100, abs=0.001), seg
        assert width == pytest.approx((end - start) / w * 100, abs=0.001), seg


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
                 "chip-bad", "banner", "banner-bad", "banner-detail", "phase-wait", "phase-risk", "phase-safe",
                 "phase-lastcall", "phase-avg", "is-up", "is-down", "is-empty", "is-old", "is-hit-up",
                 "is-hit-down", "lg-cell", "lg-coin", "rl-dot", "dot-up", "dot-down", "dot-clock", "rl-text",
                 "rl-ask", "rl-time", "is-bad", "is-warn", "is-info", "num", "muted"}
    for cls in set_by_js:
        assert re.search(rf"\.{cls}\b", CSS), cls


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
                                         side="Up", level=Decimal("0.91"), ask=Decimal("0.92"))],
                       latest_price=AlertLine(NOW, "price", "BTC Up 91 (ask 0.92)", NOW - NOW % 300_000, coin="BTC",
                                              side="Up", level=Decimal("0.91"), ask=Decimal("0.92")))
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
    la = s["latest_price_alert"]
    for key in set(re.findall(r"\bla\.(\w+)", JS)):
        assert key in la, f"la.{key}"
    for key in set(re.findall(r"\blv\.(\w+)", JS)):
        assert key in s["levels"][0], f"lv.{key}"
    for side in ("up", "down"):
        for key in set(re.findall(rf"\bc\.{side}\.(\w+)", JS)):
            assert key in c[side], f"c.{side}.{key}"
    assert set(s["levels_hit"]["BTC"]) == {"Up", "Down"}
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


def test_five_phase_timebar_colours_and_no_halfway_line() -> None:
    root = re.search(r":root\s*\{(.*?)\}", CSS, re.S).group(1)
    assert re.search(r"--risk:\s*#E07B39", root) and re.search(r"--risk-ink:\s*#1F0E00", root)
    assert "background: var(--risk)" in _rule(".seg-risk")
    assert "color: var(--risk-ink)" in _rule(".seg-risk .seg-label")
    assert "background: var(--up)" in _rule(".seg-safe")
    assert "background: var(--last)" in _rule(".seg-last") and "color: var(--last-ink)" in _rule(".seg-last .seg-label")
    assert "background: var(--down)" in _rule(".seg-locked")
    assert "#F09A5C" in _rule(".phase-risk .phase-name") and "#5FD49A" in _rule(".phase-safe .phase-name")
    assert "half-mark" not in HTML and "half-mark" not in CSS          # the dotted 2:30 line is gone
    assert "entry" not in JS.lower() and "seg-entry" not in HTML        # no trace of the old Entry phase


def test_js_phase_names_follow_the_snapshot_phases() -> None:
    for name in ("Risk window", "Safe window", "Last call", "Locked"):
        assert f'"{name}"' in JS, name
    for key in ("risk_s", "safe_s", "last_call_s", "averaging_s", "window_s"):
        assert f"p.{key}" in JS, key


# ------------------------------------------------------------------ risk pill


def test_risk_pill_colours_and_placement() -> None:
    assert "#2A2F3B" in _rule(".risk-none")
    low, med, high = _rule(".risk-low"), _rule(".risk-medium"), _rule(".risk-high")
    assert "#1F7A50" in low and "#fff" in low
    assert "#E0A93A" in med and "#1F1600" in med
    assert "#C2413E" in high and "#fff" in high
    head = HTML.split('<span class="coin-right">', 1)[1].split("</span>\n      </span>", 1)[0]
    assert head.index("risk-pill") < head.index("coin-age")          # left of the data age
    assert 'r.level ? `Risk ${r.risk_pct}% · ${r.level}` : "Risk —"' in JS


def test_every_risk_field_the_page_reads_exists(cfg) -> None:
    from tests.test_state import coin, NOW
    from view.exchange import parse_market
    from view.markets import window_from_market
    from view.state import ClockInfo, build_snapshot
    from tests.conftest import load_fixture

    w, _ = window_from_market(parse_market(load_fixture("market_resolved_btc_5m.json")["market"]), cfg)
    s = build_snapshot(cfg, now_ms=NOW, coins=[coin(w)], book_state="connected", spot_connected={},
                       clock=ClockInfo(None, None), alerts=[])
    for key in set(re.findall(r"\br\.(\w+)", JS)):
        assert key in s["coins"][0]["risk"], f"r.{key}"


# ------------------------------------------------------- strategy row and slot panel


def test_index_html_has_no_style_attribute_at_all() -> None:
    assert "style=" not in HTML.lower()


def test_slot_panel_and_strategy_row_structure() -> None:
    ids = set(re.findall(r'\bid="([\w-]+)"', HTML))
    assert {"slot", "slot-go", "slot-stake", "slot-warn", "slot-rules"} <= ids
    col = HTML.split('<section class="coins-col">', 1)[1].split("</section>", 1)[0]
    assert col.index('id="slot"') < col.index('id="coins"')            # the panel sits above the coin grid
    template = HTML.split('<template id="coin-template">', 1)[1].split("</template>", 1)[0]
    for cls in ("strat", "strat-state", "strat-z", "strat-reason", "strat-warn"):
        assert re.search(rf'class="[^"]*\b{cls}\b', template), cls
    assert template.index('class="strat"') < template.index('class="coin-facts"')


def test_every_strategy_class_the_js_sets_is_styled() -> None:
    for cls in ("is-go", "is-watch", "is-dont-add", "strat-go", "strat-watch", "strat-no", "strat-nodata",
                "strat-none", "slot-chip", "slot-up", "slot-down", "slot-muted", "is-quiet"):
        assert cls in JS, cls
        assert re.search(rf"\.{cls}\b", CSS), cls


def test_every_card_state_class_is_styled_without_changing_the_card_size() -> None:
    go, watch, dont = _rule(".coin.is-go"), _rule(".coin.is-watch"), _rule(".coin.is-dont-add")
    assert "var(--alert-up-bg)" in go and "border-color: var(--up)" in go and "inset 0 0 0 1px var(--up)" in go
    assert "border-color: var(--last)" in watch
    assert "var(--alert-down-border)" in dont and "inset 0 0 0 1px var(--alert-down-border)" in dont
    assert "background: var(--alert-down-bg)" in dont                  # the card reads red, not green
    assert ".coin.is-go.is-dont-add" not in CSS                         # any card with dont_add, not only GO
    assert CSS.index(".coin.is-dont-add") > CSS.index(".coin.is-go")    # same specificity: red overrides green
    for rule in (go, watch, dont):                                      # colour only: 1px border stays 1px
        assert not re.search(r"\bborder(-width)?\s*:|padding|margin|outline-offset", rule), rule
    assert "border: 1px solid" in _rule(".card")


def test_js_handles_every_strategy_state() -> None:
    from view import strategy

    for st in (strategy.GO, strategy.WATCH, strategy.NO, strategy.NO_DATA):
        assert re.search(rf'["\s{{]"?{re.escape(st)}"?:', JS), st


def test_every_strategy_field_the_page_reads_exists(cfg) -> None:
    from tests.test_state import coin, go_assessment, NOW
    from view.exchange import parse_market
    from view.markets import window_from_market
    from view.state import ClockInfo, build_snapshot
    from view.strategy import slot_summary
    from tests.conftest import load_fixture

    w, _ = window_from_market(parse_market(load_fixture("market_resolved_btc_5m.json")["market"]), cfg)
    slot = slot_summary([("BTC", go_assessment("3.1")), ("ETH", go_assessment("2.7"))])
    s = build_snapshot(cfg, now_ms=NOW, coins=[coin(w, strategy=go_assessment())], book_state="connected",
                       spot_connected={}, clock=ClockInfo(None, None), alerts=[], slot=slot)
    for var, obj in (("st", s["coins"][0]["strategy"]), ("g", s["slot"]["go"][0]),
                     ("grp", s["slot"]["same_direction"][0]), ("sc", s["strategy_cfg"])):
        keys = set(re.findall(rf"\b{var}\.(\w+)", JS))
        assert keys, var
        for key in keys:
            assert key in obj, f"{var}.{key}"
    assert "c.strategy" in JS and "s.slot" in JS and "s.strategy_cfg" in JS


def test_no_threshold_or_stake_is_hard_coded_in_js() -> None:
    # Whole numbers only (a comment example like "$59,401.39" is not the stake "$5").
    for literal in ("2.5", "2.3", "2.0", "0.85", "0.98", "0.80", "85", "98", "120", "$5"):
        assert not re.search(rf"(?<![\w.]){re.escape(literal)}(?![\w.,])", JS), literal
    assert "stake_usd:" not in JS
    for field in ("sc.stake_usd", "sc.z_go", "sc.z_hold", "sc.ask_min_c", "sc.ask_max_c"):
        assert field in JS, field


def test_alerts_stay_the_largest_element() -> None:
    sizes = re.findall(r"(?m)^\.(?:strat|slot)[^{]*\{[^}]*font-size:\s*(\d+)px", CSS)
    assert sizes and max(map(int, sizes)) <= 16
    assert "font-size: 13px" in _rule(".strat-state")
    assert re.search(r"font-size:\s*clamp\(28px", _rule(".latest-title"))
    assert "flex: 1 1 520px" in _rule(".alerts-col")


def test_coins_column_keeps_the_no_scroll_layout() -> None:
    col = _rule(".coins-col")
    assert "min-height: 0" in col and "max-height: 100%" in col and "flex: 1 1 640px" in col
    assert "min-height: 0" in _rule(".coin-grid") and "flex: 0 0 auto" in _rule(".slot")
    m = re.search(r"@media \(max-height: 639px\)[^{]*\{(.*?)\n\}", CSS, re.S)
    assert ".coins-col" in m.group(1)


# ------------------------------------------------------------------ GO alerts on the page


def test_js_handles_go_and_fading_alerts() -> None:
    assert 'la.kind === "go"' in JS and "${la.coin} ${la.side} GO" in JS
    assert "z ${la.z" in JS                                            # sub-line: z and ask
    for kind in ("go:", "fading:"):
        assert kind in JS, kind
    assert "${a.coin} ${a.side} GO" in JS and "${a.coin} ${a.side} fading" in JS
    assert re.search(r"\.rl-dot\.dot-fading\s*\{[^}]*var\(--last\)", CSS)
    # A GO card uses the side's colours, like the level alerts (no GO-only card colour).
    assert "is-go-alert" not in JS and 'la.side === "Up"' in JS and 'la.side === "Down"' in JS


def test_every_field_the_page_reads_from_a_go_alert_exists(cfg) -> None:
    from tests.test_state import NOW, coin, go_line
    from view.exchange import parse_market
    from view.markets import window_from_market
    from view.state import ClockInfo, build_snapshot
    from tests.conftest import load_fixture

    w, _ = window_from_market(parse_market(load_fixture("market_resolved_btc_5m.json")["market"]), cfg)
    s = build_snapshot(cfg, now_ms=NOW, coins=[coin(w)], book_state="connected", spot_connected={},
                       clock=ClockInfo(None, None), alerts=[go_line(), go_line("fading")], latest_price=go_line())
    la = s["latest_price_alert"]
    for key in set(re.findall(r"\bla\.(\w+)", JS)):
        assert key in la, f"la.{key}"
    for a in s["alerts"]:
        for key in set(re.findall(r"\ba\.(\w+)", JS)):
            assert key in a, f"a.{key}"
