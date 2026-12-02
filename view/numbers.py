# Adapted from Polymarket-5min-Crypto-Bot bot/numbers.py (copied 2026-12-02)
"""Exact decimal handling. Prices are never floats (market-rules.md section 4.2).

Index values are kept as TEXT normalised to the market's decimals, so equal
values are equal strings: "0.8893" from the Asset Prices API and "0.88930" from
priceToBeat both become "0.88930". Floats appear only on the page, for display.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal, InvalidOperation

ROUNDING = {"HALF_UP": ROUND_HALF_UP, "HALF_EVEN": ROUND_HALF_EVEN}
_ONE = Decimal(1)


def to_decimal(value: str) -> Decimal:
    """Parse a decimal string strictly. Floats are rejected to keep values exact."""
    if not isinstance(value, str):
        raise TypeError(f"expected a decimal string, got {type(value).__name__}")
    try:
        d = Decimal(value.strip())
    except InvalidOperation as exc:
        raise ValueError(f"not a decimal number: {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"not a finite number: {value!r}")
    return d


def _step(decimals: int) -> Decimal:
    if isinstance(decimals, bool) or not isinstance(decimals, int) or not 0 <= decimals <= 18:
        raise ValueError(f"decimals must be an int in [0, 18], got {decimals!r}")
    return _ONE.scaleb(-decimals)


def normalize_exact(value: str, decimals: int) -> str:
    """Pad ``value`` to exactly ``decimals`` places without changing it.

    Raises ValueError if that would require rounding: a published value with more
    places than the market's decimals is a data anomaly, not something to fix silently.
    """
    d = to_decimal(value)
    q = d.quantize(_step(decimals))
    if q != d:
        raise ValueError(f"{value!r} has more than {decimals} decimal places")
    return format(q, "f")


def quantize(value: Decimal | str, decimals: int, mode: str = "HALF_UP") -> Decimal:
    """Round to ``decimals`` places with an explicit rounding mode (helpers only;
    published exchange values are never rounded)."""
    if mode not in ROUNDING:
        raise ValueError(f"unknown rounding mode {mode!r}")
    d = value if isinstance(value, Decimal) else to_decimal(value)
    return d.quantize(_step(decimals), rounding=ROUNDING[mode])


def one_minus(value: str | None) -> str | None:
    """1 − price, exactly, keeping the input's places ("0.9900" → "0.0100")."""
    if value is None:
        return None
    return format(_ONE - to_decimal(value), "f")
