# Adapted from Polymarket-5min-Crypto-Bot tests/test_decimal.py (copied 2026-12-02)
"""Exact decimal handling: normalisation, rounding modes, no floats."""

from __future__ import annotations

from decimal import Decimal

import pytest

from view.numbers import normalize_exact, one_minus, quantize, to_decimal


@pytest.mark.parametrize(
    ("value", "decimals", "expected"),
    [
        ("0.8893", 5, "0.88930"),      # Asset Prices API strips trailing zeros (XRP)
        ("0.88930", 5, "0.88930"),
        ("67.239", 4, "67.2390"),      # SOL
        ("58211.2", 2, "58211.20"),    # BTC
        ("58211.20", 2, "58211.20"),
        ("1595.77", 2, "1595.77"),     # ETH
        ("100", 2, "100.00"),
    ],
)
def test_normalize_exact_pads(value: str, decimals: int, expected: str) -> None:
    assert normalize_exact(value, decimals) == expected


@pytest.mark.parametrize(("value", "decimals"), [("58211.205", 2), ("0.889301", 5), ("67.23901", 4)])
def test_normalize_exact_refuses_to_round(value: str, decimals: int) -> None:
    with pytest.raises(ValueError):
        normalize_exact(value, decimals)


@pytest.mark.parametrize(
    ("value", "decimals", "half_up", "half_even"),
    [
        ("0.125", 2, "0.13", "0.12"),
        ("0.135", 2, "0.14", "0.14"),
        ("58211.205", 2, "58211.21", "58211.20"),
        ("67.23905", 4, "67.2391", "67.2390"),
        ("67.23915", 4, "67.2392", "67.2392"),
        ("0.889305", 5, "0.88931", "0.88930"),
        ("0.889315", 5, "0.88932", "0.88932"),
        ("0.889304", 5, "0.88930", "0.88930"),   # not a half-way case: both modes agree
    ],
)
def test_rounding_modes_on_half_way_cases(value: str, decimals: int, half_up: str, half_even: str) -> None:
    assert quantize(value, decimals, "HALF_UP") == Decimal(half_up)
    assert quantize(value, decimals, "HALF_EVEN") == Decimal(half_even)


def test_quantize_rejects_unknown_mode() -> None:
    with pytest.raises(ValueError):
        quantize("1.005", 2, "HALF_DOWN")


@pytest.mark.parametrize("bad", [0.1, 1, None, Decimal("1")])
def test_to_decimal_rejects_non_strings(bad) -> None:
    with pytest.raises(TypeError):
        to_decimal(bad)


@pytest.mark.parametrize("bad", ["", "abc", "nan", "NaN", "inf", "-Infinity", "1,5"])
def test_to_decimal_rejects_non_numbers(bad: str) -> None:
    with pytest.raises(ValueError):
        to_decimal(bad)


def test_float_would_misrepresent_prices() -> None:
    """Why floats are banned: 0.1 + 0.2 != 0.3, but the Decimal strings are exact."""
    assert 0.1 + 0.2 != 0.3
    assert to_decimal("0.1") + to_decimal("0.2") == to_decimal("0.3")


def test_one_minus_is_exact() -> None:
    assert one_minus("0.9900") == "0.0100"
    assert one_minus("0.01") == "0.99"
    assert one_minus("0.555") == "0.445"
    assert one_minus(None) is None
