"""31 Dec 2026: Temple has two books of cSOL. Its depth is both added up and says so; a sale is priced through one of them,
as every comparison on the site is, and the exit table says that too."""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import collect  # noqa: E402
import exit_cost  # noqa: E402
import model as m  # noqa: E402
import venue_pages as vp  # noqa: E402

D = Decimal


def _book(symbol, price, size) -> dict:
    quote = symbol.partition("/")[2]
    return {"venue": "temple", "symbol": symbol, "quote": quote, "quote_usd": 1.0, "fee": "0.0002", "bids": [[str(price * 0.9999), str(size)]], "asks": [[str(price * 1.0001), str(size)]],
            **({"counts_as": "USDCX"} if quote == "USDC" else {})}


RAW = {"cc_usd": "0.1", "pools": {}, "other_pools": [], "not_trading": [],
       "books": {"CSOL": {"cSOL/USDC": _book("cSOL/USDC", 60.0, 1000), "cSOL/SBC": _book("cSOL/SBC", 60.0, 3000)},
                 "SBC": {"SBC/USDC": _book("SBC/USDC", 1.0, 5_000_000)}}}
TOKENS = [{"key": "CSOL", "symbol": "cSOL", "price_usd": 60.0}, {"key": "SBC", "symbol": "SBC", "price_usd": 1.0},
          {"key": "USDCX", "symbol": "USDCx", "price_usd": 1.0}]


def test_a_sale_goes_through_one_book_and_the_exit_table_says_so():
    rows = {x["key"]: x for x in exit_cost.build(RAW, TOKENS, 1)["tokens"]}
    x = rows["CSOL"]
    assert x["one_book"]["temple"] == {"books": ["cSOL/SBC", "cSOL/USDC"], "text": (
        "cSOL has 2 order books here and each figure is a sale through one of them, whichever pays most at its size; "
        "split over them, a sale can lose less and more can be sold.")}
    sells = x["capacity_usd"]["1pct"]["by_venue"]["temple"]
    assert abs(sells - 180_000) < 200  # 3,000 cSOL at $60, the deeper book alone, not the 4,000 of both
    assert "one_book" not in rows["SBC"]
    # and quote(), which takes one route too, gives the same: one answer for one sale
    got, path, _ = m.venue_quotes(exit_cost.backed(RAW)[0], "CSOL", "USDCX", D(2000), D(1))["temple"]
    assert path[0].market == "cSOL/SBC" and abs(float(got) - 120_000) < 100


BOOKS = [{"symbol": "cSOL/USDC", "price_usd": 61.3, "depth_usd": 265_949.0, "spread_bps": 3.0},
         {"symbol": "cSOL/SBC", "price_usd": 61.4, "depth_usd": 400_790.0, "spread_bps": 1.6}]


def test_a_depth_over_two_books_names_both():
    x = collect._over_books(BOOKS)
    assert (x["symbol"], x["depth_usd"], x["books"], x["markets"]) == ("cSOL/SBC", 666_739.0, 2, ["cSOL/SBC", "cSOL/USDC"])
    assert vp.depth_pair({"symbol": "cSOL", "books": 2, "market": "cSOL/SBC"}) == "cSOL, 2 books"
    page = (Path(collect.__file__).parent / "site" / "index.html").read_text()
    assert "${x.books} books</span>" in page and "their depth added up" in page
