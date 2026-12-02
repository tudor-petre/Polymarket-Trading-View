# Adapted from Polymarket-5min-Crypto-Bot bot/markets.py (copied 2026-12-02)
"""Find 5-minute Up/Down windows, derive both sides of the book, check the clock.

Windows are identified only by typed fields (assetPriceTerms: marketType,
horizon, asset.symbol, windowStart/windowEnd); slugs are never parsed or built.
Discovery uses the documented instrument expiry: endDate = window close + 30 min.
Windows are listed about 12 h ahead, so the next windows' slugs are known early.

Everything here except :func:`discover`, :func:`refresh` and
:func:`measure_clock_offset` is pure (no I/O).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from view.config import AssetConfig, Config
from view.exchange import NORMAL, BookTop, Candle, MarketInfo, PolymarketReader
from view.numbers import normalize_exact, one_minus, to_decimal
from view.timeutil import MS_PER_S, is_on_grid

EXPIRY_OFFSET_MS = 30 * 60 * MS_PER_S  # endDate = settlement instant + 30 min (Crypto FAQs)
HORIZON = "5m"                         # the only horizon this view shows
CLOCK_CHECK_LOOKBACK_S = 120           # offsets up to +/-120 s can still be measured


@dataclass(frozen=True)
class Anomaly:
    """Something unexpected in exchange data; logged, never fatal."""

    kind: str
    slug: str | None
    detail: str


@dataclass(frozen=True)
class Window:
    slug: str
    asset: str                     # config asset name, e.g. "BTC"
    open_ms: int
    close_ms: int
    price_decimals: int            # from the market, not from config
    index_symbol: str
    status: str
    market_id: str
    fee_coefficient: str | None
    price_to_beat: str | None      # normalised TEXT, e.g. "0.88930"
    settlement_price: str | None   # normalised TEXT

    @property
    def ptb(self) -> Decimal | None:
        return None if self.price_to_beat is None else to_decimal(self.price_to_beat)


@dataclass(frozen=True)
class BookSides:
    """Snapshot prices for both sides, derived from the single Up book."""

    up_bid: str | None
    up_ask: str | None
    up_bid_sz: str | None
    up_ask_sz: str | None
    down_bid: str | None
    down_ask: str | None
    down_bid_sz: str | None
    down_ask_sz: str | None


# ----------------------------------------------------------------- pure helpers


def _asset_for_symbol(cfg: Config, symbol: str) -> AssetConfig | None:
    for asset in cfg.assets.values():
        if asset.pm_symbol == symbol:
            return asset
    return None


def _normalized(value: str | None, decimals: int, what: str, slug: str, anomalies: list[Anomaly]) -> str | None:
    if value is None:
        return None
    try:
        return normalize_exact(value, decimals)
    except ValueError as exc:
        anomalies.append(Anomaly("bad_price", slug, f"{what}={value!r}: {exc}"))
        return None


def window_from_market(info: MarketInfo, cfg: Config) -> tuple[Window | None, list[Anomaly]]:
    """Map a parsed market to a :class:`Window` if it is one of our 5m windows.

    Markets of other horizons or coins return (None, []) silently. Our markets with
    a wrong length or off-grid times are rejected with an anomaly. Index or decimals
    that differ from config are accepted (the market's own values win) but flagged.
    """
    anomalies: list[Anomaly] = []
    asset = _asset_for_symbol(cfg, info.asset_symbol)
    if asset is None or info.horizon != HORIZON:
        return None, anomalies

    length_ms = cfg.settlement.window_seconds * MS_PER_S
    if info.window_end_ms - info.window_start_ms != length_ms:
        anomalies.append(Anomaly("bad_window_length", info.slug,
                                 f"{info.window_end_ms - info.window_start_ms} ms, expected {length_ms}"))
        return None, anomalies
    if not is_on_grid(info.window_start_ms, length_ms):
        anomalies.append(Anomaly("off_grid", info.slug, f"windowStart {info.window_start_ms} not on the 5-minute grid"))
        return None, anomalies

    if info.index_symbol != asset.index:
        anomalies.append(Anomaly("index_mismatch", info.slug,
                                 f"market index {info.index_symbol!r}, config {asset.index!r}"))
    if info.price_decimals != asset.decimals:
        anomalies.append(Anomaly("decimals_mismatch", info.slug,
                                 f"market priceDecimals {info.price_decimals}, config {asset.decimals}"))

    d = info.price_decimals
    window = Window(
        slug=info.slug,
        asset=asset.name,
        open_ms=info.window_start_ms,
        close_ms=info.window_end_ms,
        price_decimals=d,
        index_symbol=info.index_symbol,
        status=info.status,
        market_id=info.market_id,
        fee_coefficient=info.fee_coefficient,
        price_to_beat=_normalized(info.price_to_beat, d, "priceToBeat", info.slug, anomalies),
        settlement_price=_normalized(info.settlement_price, d, "settlementPrice", info.slug, anomalies),
    )
    return window, anomalies


def expiry_range(close_from_ms: int, close_to_ms: int) -> tuple[int, int]:
    """endDate filter bounds for windows closing in [close_from_ms, close_to_ms]."""
    if close_to_ms < close_from_ms:
        raise ValueError("close_to_ms must be >= close_from_ms")
    return close_from_ms + EXPIRY_OFFSET_MS, close_to_ms + EXPIRY_OFFSET_MS


def book_sides(top: BookTop) -> BookSides:
    """Derive both sides from the single Up book.

    Buying Down = selling Up, so Down's ask is 1 − Up's best bid (with Up's bid
    size), and Down's bid is 1 − Up's best ask (with Up's ask size).
    """
    return BookSides(
        up_bid=top.best_bid,
        up_ask=top.best_ask,
        up_bid_sz=top.best_bid_sz,
        up_ask_sz=top.best_ask_sz,
        down_bid=one_minus(top.best_ask),
        down_ask=one_minus(top.best_bid),
        down_bid_sz=top.best_ask_sz,
        down_ask_sz=top.best_bid_sz,
    )


# -------------------------------------------------------------------- discovery


async def discover(
    reader: PolymarketReader, cfg: Config, close_from_ms: int, close_to_ms: int, *, lane: str = NORMAL,
    attempt: int = 1,
) -> tuple[list[Window], list[Anomaly]]:
    """Our 5m windows closing in [close_from_ms, close_to_ms], found by endDate range.

    Only current and future windows are listed by the exchange. Raises
    ``ListRepeatRefused`` (nothing sent) if this exact range was listed under 60 s ago.
    """
    end_min, end_max = expiry_range(close_from_ms, close_to_ms)
    windows: list[Window] = []
    anomalies: list[Anomaly] = []
    for info in await reader.list_updown(end_min, end_max, lane=lane, attempt=attempt):
        w, found = window_from_market(info, cfg)
        anomalies.extend(found)
        if w is not None and close_from_ms <= w.close_ms <= close_to_ms:
            windows.append(w)
    windows.sort(key=lambda w: (w.open_ms, w.asset))
    return windows, anomalies


async def refresh(reader: PolymarketReader, cfg: Config, slug: str, *,
                  lane: str = NORMAL) -> tuple[Window | None, list[Anomaly]]:
    """Re-fetch one known window by its slug (e.g. to pick up the price to beat)."""
    info = await reader.get_market(slug, lane=lane)
    if info is None:
        return None, [Anomaly("not_updown", slug, "market is no longer an asset-price Up/Down market")]
    return window_from_market(info, cfg)


# ------------------------------------------------------------------ clock check


def clock_offset_ms(candles: Sequence[Candle], received_ms: int) -> int | None:
    """Local clock minus exchange time, from an Asset Prices answer received at
    ``received_ms`` (local). Exchange time = END of the newest 1 s candle. Candles are
    published ~1-2.5 s late, so the offset reads that much high. None if no candles."""
    if not candles:
        return None
    exchange_ms = max(c.ts_ms for c in candles) + MS_PER_S
    return received_ms - exchange_ms


async def measure_clock_offset(reader: PolymarketReader, price_assets: Sequence[str],
                               clock_ms: Callable[[], int], *, lane: str = NORMAL) -> int | None:
    """One index request; returns local - exchange in ms, or None if no candles came back
    (e.g. the local clock is far ahead, so the asked range is in the exchange's future).
    Raises ExchangeError on a failed request. Callers fail closed: no offset, no signing."""
    sent = clock_ms()
    candles = await reader.get_index_history(list(price_assets), sent // MS_PER_S - CLOCK_CHECK_LOOKBACK_S, 0,
                                             lane=lane)
    return clock_offset_ms(candles, clock_ms())
