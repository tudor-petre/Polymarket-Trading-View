# Adapted from Polymarket-5min-Crypto-Bot tests/test_book.py (copied 2026-12-02)
"""Deriving Down quotes from the single Up book."""

from __future__ import annotations

from view.exchange import BookTop, parse_book
from view.markets import book_sides
from tests.conftest import load_fixture


def _top(**kw) -> BookTop:
    base = dict(slug="s", state="MARKET_STATE_OPEN", best_bid="0.5500", best_bid_sz="120.0000",
                best_ask="0.5600", best_ask_sz="80.5000", book_ts_ms=1, recv_ms=2)
    base.update(kw)
    return BookTop(**base)


def test_down_is_mirror_of_up() -> None:
    s = book_sides(_top())
    assert (s.up_bid, s.up_ask) == ("0.5500", "0.5600")
    assert s.down_bid == "0.4400"          # 1 - up_ask
    assert s.down_ask == "0.4500"          # 1 - up_bid
    assert s.down_bid_sz == "80.5000"      # selling Down = buying Up at the Up ask
    assert s.down_ask_sz == "120.0000"     # buying Down = selling Up into the Up bid


def test_empty_offer_side_gives_null_down_bid() -> None:
    s = book_sides(_top(best_ask=None, best_ask_sz=None))
    assert s.up_ask is None and s.up_ask_sz is None
    assert s.down_bid is None and s.down_bid_sz is None
    assert s.down_ask == "0.4500"


def test_empty_book_gives_all_null() -> None:
    s = book_sides(_top(best_bid=None, best_bid_sz=None, best_ask=None, best_ask_sz=None))
    assert all(v is None for v in vars(s).values())


def test_real_book_fixture() -> None:
    top = parse_book(load_fixture("book_open_xrp_5m.json"), recv_ms=0)
    s = book_sides(top)
    assert s.down_ask == (None if top.best_bid is None else str(1 - __import__("decimal").Decimal(top.best_bid)))
    assert s.down_bid_sz == top.best_ask_sz


def test_down_derivation_is_exact_decimal_text() -> None:
    """1 - 0.91 must be exactly 0.09: Down is derived with Decimal, never float."""
    sides = book_sides(_top(best_bid="0.91", best_ask="0.93"))
    assert (sides.down_ask, sides.down_bid) == ("0.09", "0.07")
    assert 1 - 0.91 != 0.09                       # what a float would have produced
