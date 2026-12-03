"""summary.json counts tokens by the home page's rule (3 Dec 2026).

The summary counted tokens on two or more pool venues: order books (Temple, Kora, Rocky) did not count and a
pool marked not trading did. The page counts every venue a token trades on now. Live that day: the page 21,
the API 20 (BETH and CHYPE on Cantex and Temple's book left out; FRXUSD.B's not-trading Tradecraft pool kept).
"""

from __future__ import annotations

import asyncio
import re
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import collect

PAGE = Path(__file__).resolve().parents[1] / "examples" / "canton_venues" / "site" / "index.html"


def _collector(tmp_path):
    c = collect.Collector(tmp_path)
    asyncio.run(c.http.aclose())
    return c


def _token(sym, venues, trading, liquidity=50_000):
    return {"symbol": sym, "key": sym, "venues": {v: {} for v in venues}, "venues_trading": trading,
            "liquidity_usd": liquidity}


TOKENS = [
    _token("BETH", ["cantex", "temple"], ["cantex", "temple"]),  # a pool and a book: two venues
    _token("CHYPE", ["cantex", "temple"], ["cantex", "temple"]),
    _token("FRXUSD.B", ["cantex", "tradecraft"], ["cantex"]),  # its Tradecraft pool marked not trading
    _token("CBTC", ["cantex", "tradecraft", "temple"], ["cantex", "tradecraft", "temple"]),
    _token("TRKXDEX", ["cantex"], ["cantex"], liquidity=13),  # under $1K: off the page's table, still a token
]


def test_summary_counts_every_token_and_every_venue_it_trades_on(tmp_path):
    c = _collector(tmp_path)
    # the pools alone, as the old count read them: BETH and CHYPE on one pool venue, FRXUSD.B on two
    books = {"BETH": {"cantex": 1}, "CHYPE": {"cantex": 1}, "FRXUSD.B": {"cantex": 1, "tradecraft": 1},
             "CBTC": {"cantex": 1, "tradecraft": 1}, "TRKXDEX": {"cantex": 1}}
    s = c._summary(Decimal("0.07"), {}, {}, {}, 1_796_300_000_000, books, 1_796_300_000, 1.0, tokens=TOKENS)
    assert s["tokens"] == 5
    assert s["on_two_venues"] == 3  # BETH, CHYPE, CBTC; not FRXUSD.B


def test_page_counts_two_venues_over_every_token_and_shows_the_total():
    page = PAGE.read_text()
    strip = page[page.index('$("gstrip").innerHTML'):page.index('$("headline")')]
    # the same rule as summary.json: every token, not only the ones the table lists
    assert re.search(r"On 2\+ venues: <b>\$\{allToks\.filter\(\(t\) => \(t\.venues_trading", strip)
    # the listed count says what it is out of, in the strip itself, not only on hover
    assert "<b>${shownToks.length}</b> of ${allToks.length}" in strip
