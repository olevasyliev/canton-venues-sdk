"""Rocky's books quoted in USDM1 (five on 7 Dec 2026, the only Rocky books of cSOL and MOD) were read for
volume alone: a token trading on Rocky only against USDM1 had no Rocky row, price or depth. Now such a
book is the token's market on Rocky at $1 a USDM1 while its price holds within 1% of the token's price
elsewhere, and it is in no route: Rocky has no USDM1/USDCx market to end a sale in USDCx."""

from __future__ import annotations

import sys
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import selfcheck  # noqa: E402
import venue_overview as vo  # noqa: E402
import venue_pages as vp  # noqa: E402
from test_accuracy_batch1 import _book, _tick, _Venue  # noqa: E402

D = Decimal


def _rocky(books: dict) -> _Venue:
    """``books``: market -> (base, quote, mid, 24h turnover in the quote token). No market has traded yet
    (no last price), as CSOL-USDM1 had not on 7 Dec."""
    return _Venue(markets=[SimpleNamespace(symbol=s, base=b, quote=q) for s, (b, q, _, _) in books.items()],
                  tickers=[SimpleNamespace(symbol=s, turnover_24h=D(v), last_price=None)
                           for s, (_, _, _, v) in books.items()],
                  order_book=lambda s, *_: _book(s, books[s][2], "40", "0.01"))


def _row(out: dict, key: str) -> dict:
    return next(x for x in out["tokens"]["tokens"] if x["key"] == key)


@pytest.fixture
def held(tmp_path, monkeypatch):
    """eXAG trades on Cantex's pool (about $56.46 at that venue's CC price) and on Rocky only against
    USDM1, at 56.10: 0.6% apart."""
    return _tick(tmp_path, monkeypatch, optional={"rocky": _rocky({"EXAG-USDM1": ("eXAG", "USDM1", "56.10", "300000")})})


def test_a_usdm1_book_is_the_tokens_market_on_rocky(held):
    rocky = _row(held, "EXAG")["venues"]["rocky"]
    assert rocky["market"] == "EXAG-USDM1" and rocky["price_usd"] == pytest.approx(56.10)
    # 60 levels a side, 0.01 apart, 40 eXAG each: 56 of them sit within 1% of 56.10 on each side
    assert rocky["depth_1pct_usd"] == pytest.approx(2 * 56 * 40 * 56.10, rel=0.01)


def test_it_is_published_apart_from_the_routed_books_and_no_route_takes_it(held):
    pools = held["pools"]
    book = pools["pegged_books"]["EXAG"]["EXAG-USDM1"]
    assert (book["venue"], book["quote"], book["quote_usd"]) == ("rocky", "USDM1", 1.0)
    assert "EXAG" not in pools["books"] and pools["pegged_left_out"] == []
    for pair in held["execution"]["pairs"]:
        if "EXAG" in pair["key"]:
            assert "rocky" not in pair["venues"]
    assert all("rocky" not in (x.get("venues") or []) for x in held["exit"]["tokens"] if x["key"] == "EXAG")


def test_its_turnover_counts_at_a_dollar_before_its_first_trade_is_priced(held):
    rocky = next(v for v in held["venues"]["venues"] if v["id"] == "rocky")
    assert rocky["volume_24h_usd"] == 300_000


def test_rockys_depth_on_its_page_and_in_the_self_check_is_the_same_book(held):
    depth = _row(held, "EXAG")["venues"]["rocky"]["depth_1pct_usd"]
    ctx = vo.context(held, vp.facts(held), int(time.time()))
    assert [b["symbol"] for b in ctx["books"]["rocky"]] == ["EXAG-USDM1"]
    assert ctx["books"]["rocky"][0]["depth1"] == pytest.approx(depth, rel=1e-6)
    by_venue, markets, *_ = selfcheck._venue_depths(held["pools"], held["lp"], held["venues"])
    assert by_venue["rocky"] == pytest.approx(depth, rel=1e-6) and markets["rocky"] == 1


def test_a_usdm1_book_off_the_tokens_price_is_left_out_and_named(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch, optional={"rocky": _rocky({"EXAG-USDM1": ("eXAG", "USDM1", "58.00", "300000")})})
    assert "rocky" not in _row(out, "EXAG")["venues"]
    assert out["pools"]["pegged_books"] == {}
    left = out["pools"]["pegged_left_out"]
    assert [x["symbol"] for x in left] == ["EXAG-USDM1"] and left[0]["mid"] == 58.0
    assert left[0]["elsewhere_usd"] == pytest.approx(56.46, rel=1e-3)  # Cantex's pool, the only other market
    assert not next(v for v in out["venues"]["venues"] if v["id"] == "rocky").get("volume_24h_usd")


def test_a_usdm1_book_adds_to_the_depth_of_a_token_rocky_also_trades_for_usdcx(tmp_path, monkeypatch):
    books = {"CBTC-USDCX": ("CBTC", "USDCx", "83700", "0"), "CBTC-USDM1": ("CBTC", "USDM1", "83690", "0")}
    both = _row(_tick(tmp_path / "a", monkeypatch, optional={"rocky": _rocky(books)}), "CBTC")["venues"]["rocky"]
    alone = _row(_tick(tmp_path / "b", monkeypatch, optional={"rocky": _rocky(dict(list(books.items())[:1]))}),
                 "CBTC")["venues"]["rocky"]
    assert both["books"] == 2 and both["depth_1pct_usd"] == pytest.approx(2 * alone["depth_1pct_usd"], rel=0.01)


def test_a_usdm1_book_is_judged_against_the_other_markets_not_against_itself(tmp_path, monkeypatch):
    # CBTC elsewhere is 83,700 (Temple's book, Rocky's USDCx book); the USDM1 book at 85,000 is 1.6% off
    books = {"CBTC-USDCX": ("CBTC", "USDCx", "83700", "0"), "CBTC-USDM1": ("CBTC", "USDM1", "85000", "0")}
    out = _tick(tmp_path, monkeypatch, optional={"rocky": _rocky(books)})
    rocky = _row(out, "CBTC")["venues"]["rocky"]
    assert "books" not in rocky and rocky["market"] == "CBTC-USDCX"
    assert [x["symbol"] for x in out["pools"]["pegged_left_out"]] == ["CBTC-USDM1"]
