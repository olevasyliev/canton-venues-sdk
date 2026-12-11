"""11 Dec 2026: a pool that first holds $1K or more on an AMM is told to the owner, once (listings.py). Each test
fails on the code before the change (no listings module, no ``_new_pools``)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import collect  # noqa: E402
import listings  # noqa: E402

DAY = 86400
T0 = 1_796_900_000


def _lp(*pools, unpriced=(), other=()):
    row = lambda v, p, usd, still=False: {"venue": v, "pair": p, "tvl_usd": usd,  # noqa: E731
                                          **({"not_trading_since": 1} if still else {})}
    return {"pools": [row(*x) for x in pools], "unpriced_pools": [row(*x) for x in unpriced],
            "other_pools": [row(*x) for x in other]}


TOKENS = [{"key": "ASOL", "symbol": "aSOL", "price_usd": 57.43}, {"key": "CBNB", "symbol": "cBNB", "price_usd": 447.54},
          {"key": "USDXLR", "symbol": "USDXLR", "price_usd": 1.0}, {"key": "ISOL", "symbol": "iSOL", "price_usd": 60.6}]
NAMES = {"cantex": "Cantex", "tradecraft": "Tradecraft", "oneswap": "OneSwap", "poolparty": "Pool Party"}


def test_what_was_listed_before_we_watched_is_not_news():
    state = {}
    first = _lp(("cantex", "CC/aSOL", 36_000), ("tradecraft", "CC/cBNB", 14.7), other=[("tradecraft", "USDXLR/cBNB", 51_000)])
    assert listings.update(state, listings.pool_rows(first), T0) == []
    assert set(state["pools"]) == {"cantex:CC/ASOL", "tradecraft:CC/CBNB", "tradecraft:USDXLR/CBNB"}


def test_a_new_pool_is_told_once_it_holds_1k_and_only_once():
    state = {}
    listings.update(state, listings.pool_rows(_lp(("cantex", "CC/aSOL", 36_000), ("tradecraft", "CC/cBNB", 14.7))), T0)
    # Tradecraft lists CC/aSOL with $24K, Cantex lists iSOL with a cent (as on 8 Dec)
    lp = _lp(("cantex", "CC/aSOL", 36_000), ("tradecraft", "CC/aSOL", 24_300), ("cantex", "CC/iSOL", 0.01))
    new = listings.update(state, listings.pool_rows(lp), T0 + 300)
    assert [r["key"] for r in new] == ["tradecraft:CC/ASOL"]
    listings.told(state, new, T0 + 300)
    assert listings.update(state, listings.pool_rows(lp), T0 + 600) == []  # told: never again
    # three days on, the iSOL pool is filled: told now, saying when it was listed
    lp = _lp(("cantex", "CC/aSOL", 36_000), ("tradecraft", "CC/aSOL", 24_300), ("cantex", "CC/iSOL", 35_500))
    (isol,) = listings.update(state, listings.pool_rows(lp), T0 + 3 * DAY)
    assert isol["key"] == "cantex:CC/ISOL" and isol["first"] == T0 + 300
    text = listings.message([isol], TOKENS, NAMES, T0 + 3 * DAY)
    assert "listed" in text and "crossed $1K" in text


def test_a_venue_seen_for_the_first_time_comes_in_quietly():
    # also a venue down on the first run: its pools come in with it, not as a burst of news
    state = {}
    listings.update(state, listings.pool_rows(_lp(("cantex", "CC/aSOL", 36_000))), T0)
    back = _lp(("cantex", "CC/aSOL", 36_000), ("poolparty", "CC/EDELx", 70_000), ("poolparty", "CC/BTC0", 9_000))
    assert listings.update(state, listings.pool_rows(back), T0 + 300) == []
    # and a venue out for a while forgets nothing: back again, its pools are still known
    assert listings.update(state, listings.pool_rows(_lp(("cantex", "CC/aSOL", 36_000))), T0 + 600) == []
    assert listings.update(state, listings.pool_rows(back), T0 + 30 * DAY) == []


def test_a_small_pool_there_before_we_watched_does_not_claim_a_listing_date():
    state = {}
    listings.update(state, listings.pool_rows(_lp(("cantex", "CC/aSOL", 36_000), ("tradecraft", "CC/cBNB", 14.7))), T0)
    (cbnb,) = listings.update(state, listings.pool_rows(_lp(("cantex", "CC/aSOL", 36_000),
                                                            ("tradecraft", "CC/cBNB", 2_000))), T0 + 5 * DAY)
    text = listings.message([cbnb], TOKENS, NAMES, T0 + 5 * DAY)
    assert "since before we watched it" in text and "listed" not in text


def test_a_pool_marked_not_trading_is_not_told():
    state = {}
    listings.update(state, listings.pool_rows(_lp(("cantex", "CC/aSOL", 36_000))), T0)
    lp = _lp(("cantex", "CC/aSOL", 36_000), other=[("oneswap", "eXAG/USDXLR", 46_000, True)])
    assert listings.update(state, listings.pool_rows(lp), T0 + 300) == []


def test_the_message_names_venue_pair_size_and_each_tokens_page():
    new = [{"key": "tradecraft:USDXLR/CBNB", "venue": "tradecraft", "pair": "USDXLR/cBNB", "tvl_usd": 51_447.5,
            "still": False, "first": T0}]
    text = listings.message(new, TOKENS, NAMES, T0 + 60)
    assert text.startswith("<b>cantonvenues.com: a new pool with $1K+</b>")
    assert "<b>Tradecraft</b> USDXLR/cBNB: $51.4K in the pool" in text
    assert '<a href="https://cantonvenues.com/#t/CBNB">cBNB</a> $447.54' in text
    assert '<a href="https://cantonvenues.com/#t/USDXLR">USDXLR</a> $1.00' in text
    assert "listed" not in text  # listed within the day: no date
    assert text.rstrip().endswith("It is on the site already.") and "What to do:" in text
    many = [{**new[0], "key": f"x{i}", "pair": f"CC/T{i}"} for i in range(12)]
    assert "12 new pools" in listings.message(many, TOKENS, NAMES, T0) and "and 2 more" in listings.message(many, TOKENS, NAMES, T0)


def _collector(tmp_path, monkeypatch, chat, ok):
    c = collect.Collector(tmp_path / "www", state=tmp_path / "state")
    asyncio.run(c.http.aclose())
    sent = []

    async def telegram(body, photo=None, chat=None, html=True):
        sent.append((chat, body))
        return ok
    c._telegram = telegram
    if chat:
        monkeypatch.setenv("CONTACT_CHAT_ID", chat)
    else:
        monkeypatch.delenv("CONTACT_CHAT_ID", raising=False)
    return c, sent


def test_the_collector_tells_the_owners_chat_and_retries_a_failed_send(tmp_path, monkeypatch):
    c, sent = _collector(tmp_path, monkeypatch, "owner", ok=False)
    asyncio.run(c._new_pools(_lp(("cantex", "CC/aSOL", 36_000), ("tradecraft", "CC/cBNB", 14.7)), TOKENS, T0))  # quiet
    assert sent == []
    lp = _lp(("cantex", "CC/aSOL", 36_000), ("tradecraft", "CC/aSOL", 24_300))
    asyncio.run(c._new_pools(lp, TOKENS, T0 + 300))
    assert [x[0] for x in sent] == ["owner"] and "CC/aSOL" in sent[0][1]  # the owner's chat, never the channel
    c2, sent2 = _collector(tmp_path, monkeypatch, "owner", ok=True)  # the send failed: tried again
    asyncio.run(c2._new_pools(lp, TOKENS, T0 + 600))
    asyncio.run(c2._new_pools(lp, TOKENS, T0 + 900))
    assert len(sent2) == 1  # out once, then told


def test_without_an_owners_chat_nothing_waits(tmp_path, monkeypatch):
    c, sent = _collector(tmp_path, monkeypatch, None, ok=True)
    asyncio.run(c._new_pools(_lp(("cantex", "CC/aSOL", 36_000), ("tradecraft", "CC/cBNB", 14.7)), TOKENS, T0))
    asyncio.run(c._new_pools(_lp(("cantex", "CC/aSOL", 36_000), ("tradecraft", "CC/aSOL", 24_300)), TOKENS, T0 + 300))
    assert sent == []
    state = collect.load_json(tmp_path / "state" / "listings.json", {})
    assert state["pools"]["tradecraft:CC/ASOL"]["told"] == T0 + 300
