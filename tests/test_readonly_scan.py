"""The read-only guarantee (CLAUDE.md hard rule 1), checked over every file in view/.

Phase 1 must contain no order, cancel, position, portfolio or account code and no private
WebSocket. The banned names are built from the INSTALLED SDK itself (its resources, their
methods, its endpoint paths, its subscription types), so if a new SDK version adds a
trading method, this test learns its name automatically.

Rules match endpoint PATHS and SDK CALL CHAINS (``.orders.create(``, ``.ws.private``),
never bare words: CSS ``position: absolute``, ``task.cancel()`` or the word "account" in a
comment are fine. The self-tests at the bottom prove both directions.
"""

from __future__ import annotations

import re
from functools import cache
from pathlib import Path

import pytest

VIEW = Path(__file__).resolve().parents[1] / "view"
TEXT_SUFFIXES = {".py", ".html", ".js", ".css", ".json", ".txt"}

# SDK parts the view may use. In fact it uses none of these resources (it calls the
# client's generic get() on the paths below), but reading them would be harmless.
READ_ONLY_RESOURCES = {"markets", "events", "series", "search", "sports"}
READ_ONLY_PATH_ROOTS = {"markets", "market", "events", "series", "search", "sports", "asset-prices"}
ALLOWED_SUBSCRIPTION = "SUBSCRIPTION_TYPE_MARKET_DATA"
# Method names too generic to ban on their own (asyncio has task.cancel(), lists, etc.).
# They are still caught through their resource: `.orders.cancel(` matches `.orders.`.
GENERIC_METHODS = {"list", "retrieve", "create", "cancel"}
# Never in phase 1, whatever the SDK calls them.
ALWAYS_BANNED_CALLS = {"create_order", "place_order", "submit_order", "cancel_order", "cancel_all_orders",
                       "close_position", "get_positions", "get_balance", "get_balances"}


@cache
def sdk_surface() -> dict[str, set[str]]:
    """Resources, methods, path roots and subscription types, read from the installed SDK."""
    from polymarket_us import AsyncPolymarketUS

    import polymarket_us

    client = AsyncPolymarketUS()                         # no keys; nothing is sent
    resources: dict[str, set[str]] = {}
    for name in dir(client):
        if name.startswith("_"):
            continue
        obj = getattr(client, name)
        if isinstance(obj, (str, int, float, type(None))) or callable(obj) and not hasattr(obj, "__dict__"):
            continue
        methods = {m for m in dir(obj) if not m.startswith("_") and callable(getattr(obj, m, None))}
        if methods:
            resources[name] = methods
    sdk_dir = Path(polymarket_us.__file__).parent
    source = "\n".join(p.read_text(encoding="utf-8") for p in sdk_dir.rglob("*.py"))
    roots = set(re.findall(r'"/v1/([A-Za-z0-9_-]+)', source))
    subs = set(re.findall(r"SUBSCRIPTION_TYPE_[A-Z_]+", source))
    return {"resources": set(resources), "methods": {f"{r}.{m}" for r, ms in resources.items() for m in ms},
            "roots": roots, "subs": subs}


@cache
def banned_patterns() -> list[tuple[str, re.Pattern[str]]]:
    s = sdk_surface()
    banned_resources = s["resources"] - READ_ONLY_RESOURCES
    banned_roots = s["roots"] - READ_ONLY_PATH_ROOTS - {"ws"}
    banned_methods = {m.split(".")[1] for m in s["methods"] if m.split(".")[0] in banned_resources}
    banned_methods -= GENERIC_METHODS | {"markets"}      # ws.markets() is market data (we don't use it either)
    pats: list[tuple[str, str]] = []
    for r in sorted(banned_resources):
        # `.orders.create`, `.ws.private`, ...: the resource followed by one of ITS methods,
        # so our own `cfg.ws.backoff_base_s` is not mistaken for the SDK's `ws`.
        own = sorted(m.split(".")[1] for m in s["methods"] if m.split(".")[0] == r)
        if r == "ws":
            own = [m for m in own if m != "markets"]
        alternatives = "|".join(re.escape(m) for m in own)
        pats.append((f"SDK resource .{r}.", rf"\.{re.escape(r)}\.(?:{alternatives})\b"))
        pats.append((f"SDK resource '{r}' by name", rf"getattr\([^)]*['\"]{re.escape(r)}['\"]"))
    for m in sorted(banned_methods | ALWAYS_BANNED_CALLS):
        pats.append((f"trading method {m}()", rf"\b{re.escape(m)}\s*\("))
    for root in sorted(banned_roots):
        pats.append((f"endpoint /v1/{root}", rf"/v1/{re.escape(root)}\b"))
    pats.append(("private WebSocket", r"/v1/ws/private\b|ws/private\b"))
    pats.append(("positions endpoint", r"/positions\b"))
    for sub in sorted(s["subs"] - {ALLOWED_SUBSCRIPTION}):
        pats.append((f"subscription {sub}", rf"\b{sub}\b"))
    return [(label, re.compile(p)) for label, p in pats]


def violations(text: str) -> list[str]:
    found = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for label, pat in banned_patterns():
            if pat.search(line):
                found.append(f"line {lineno}: {label}: {line.strip()[:120]}")
    return found


def view_files() -> list[Path]:
    return sorted(p for p in VIEW.rglob("*")
                  if p.is_file() and p.suffix in TEXT_SUFFIXES and "__pycache__" not in p.parts)


# ----------------------------------------------------------------------- the scan


def test_the_sdk_surface_was_read_and_has_the_trading_parts() -> None:
    """Guards the guard: if introspection silently found nothing, the scan would pass
    vacuously. These names exist in polymarket-us 2.4.1."""
    s = sdk_surface()
    assert {"orders", "portfolio", "account"} <= s["resources"]
    assert {"order", "orders", "portfolio", "account"} <= s["roots"]
    assert {"orders.create", "orders.cancel_all", "portfolio.positions", "account.balances", "ws.private"} <= s["methods"]
    assert {"SUBSCRIPTION_TYPE_ORDER", "SUBSCRIPTION_TYPE_POSITION"} <= s["subs"]


def test_view_package_has_files_to_scan() -> None:
    names = {p.name for p in view_files()}
    assert {"exchange.py", "bookfeed.py", "feeds.py", "markets.py", "credentials.py", "config.py"} <= names


@pytest.mark.parametrize("path", view_files(), ids=lambda p: str(p.relative_to(VIEW)))
def test_no_trading_code_in_view(path: Path) -> None:
    assert violations(path.read_text(encoding="utf-8")) == []


def test_only_exchange_imports_the_sdk() -> None:
    importers = [p.name for p in VIEW.rglob("*.py")
                 if re.search(r"^\s*(from|import)\s+polymarket_us\b", p.read_text(encoding="utf-8"), re.M)]
    assert importers == ["exchange.py"]


def test_the_one_subscription_is_market_data() -> None:
    src = (VIEW / "exchange.py").read_text(encoding="utf-8")
    assert re.findall(r"SUBSCRIPTION_TYPE_[A-Z_]+", src) == [ALLOWED_SUBSCRIPTION]


# ------------------------------------------------------------ self-tests of the scanner


@pytest.mark.parametrize("ok", [
    "position: absolute;",                                   # CSS
    ".card { position: relative; }",
    "task.cancel()",                                         # asyncio
    "reconcile.cancel()",
    "# there is no account, order or portfolio code here",   # prose
    "self.cfg.ws.backoff_base_s",                            # our own config section named ws
    'resp = await self._get(EP_MARKETS, query)',
    '"/v1/market/slug/{slug}"',
    '"/v1/ws/markets"',
    "SUBSCRIPTION_TYPE_MARKET_DATA",
    "await ws.send(json.dumps(message))",                    # spot-venue WebSocket
    "self.positions_shown = 3",
])
def test_scanner_allows_harmless_text(ok: str) -> None:
    assert violations(ok) == []


@pytest.mark.parametrize("bad", [
    "await client.orders.create({'marketSlug': s})",
    "client.orders.cancel_all()",
    "await self._client.portfolio.positions()",
    "await c.account.balances()",
    "sdk.ws.private()",
    "getattr(client, 'orders')",
    'await self._client.get("/v1/orders/open")',
    'path = "/v1/order/{order_id}/cancel"',
    '"/v1/portfolio/positions"',
    '"wss://api.polymarket.us/v1/ws/private"',
    "create_order(slug, 'BUY', 10)",
    "await cancel_order(order_id)",
    "close_position(slug)",
    "subscriptionType: SUBSCRIPTION_TYPE_ORDER",
    "SUBSCRIPTION_TYPE_POSITION",
    "fetch('/api/positions')",
])
def test_scanner_catches_trading_code(bad: str) -> None:
    assert violations(bad), bad
