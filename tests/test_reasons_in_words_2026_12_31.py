"""31 Dec 2026: why a book is in no figure, in the words that are true of it. A halted or an empty book was "not read by
us", Cardiv's prices "are read", and a Temple volume that was whole "read low" (review of 30 Dec, 2.8)."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import collect  # noqa: E402
import gaps  # noqa: E402
import selfcheck as sc  # noqa: E402
import watchdog as wd  # noqa: E402
import xfigures as xf  # noqa: E402
from cantonvenues.core.models import Market, OrderBook  # noqa: E402
from test_accuracy_batch1 import _tick  # noqa: E402
from test_gaps_2026_12_29 import build, row  # noqa: E402
from test_temple_every_quote_2026_12_30 import D, _book, _temple, _Venue  # noqa: E402


def _said(entries, name):
    return " ".join(x["text"] for x in entries if x["name"] == name)


def test_a_halted_book_is_said_as_halted_and_an_empty_one_as_empty():
    unread = {"kora": {"CBTC-trUSD": 3.4e6, "eXAU-trUSD": 5e6, "cSOL-trUSD": 2e3}}
    (x,) = got = build([row("kora", "Kora")], unread=unread, states={"kora": {"CBTC-trUSD": "halted", "eXAU-trUSD": "no offers"}})
    assert "1 order book that traded in the last 24 hours is halted by Kora right now (CBTC/trUSD; $3.4M in 24 hours)" in x["text"]
    assert "1 order book that traded in the last 24 hours has no offers right now (eXAU/trUSD; $5.0M in 24 hours)" in x["text"]
    assert "1 order book that trades is not read by us (cSOL/trUSD; $2K in 24 hours)" in x["text"]
    assert x["text"].count("That volume is in Kora's own figure and in the total.") == 1
    assert x["states"] == {"CBTC-trUSD": "halted", "eXAU-trUSD": "no offers"}
    assert x["short"] == "Kora's eXAU/trUSD (no offers), CBTC/trUSD (halted) and 1 more"
    assert gaps.touching(got, "CBTC") == [x]


def test_books_empty_on_different_sides_each_say_which():
    (x,) = build([row("edel", "Edel")], unread={"edel": {"TSLAe/USDCx": 1e5, "MUe/USDCx": 9e4}},
                 states={"edel": {"TSLAe/USDCx": "no bids", "MUe/USDCx": "no offers"}})
    assert ("2 order books that traded in the last 24 hours are empty on one side or both right now (TSLAe/USDCx: no bids and "
            "MUe/USDCx: no offers; $190K in 24 hours), so they are in no price") in x["text"]
    (x,) = build([row("edel", "Edel")], unread={"edel": {"TSLAe/USDCx": 1e5}}, states={"edel": {"TSLAe/USDCx": "empty"}})
    assert "1 order book that traded in the last 24 hours is empty right now" in x["text"] and "not read by us" not in x["text"]


def test_prices_are_said_to_be_read_only_where_they_are():
    said = lambda **kw: _said(build(**kw), "V")  # noqa: E731
    assert said(rows=[row("v", "V", vol=None)]).endswith("Its prices are read.")
    assert said(rows=[row("v", "V", vol=None)], priced={"v"}).endswith("Its prices are read.")
    assert said(rows=[row("v", "V", vol=None)], priced={"w"}).endswith("not in the volume total.")  # every pool of it left out (e3b)
    assert said(rows=[row("v", "V", status="volume", vol=None)]).endswith("not in the volume total.")  # Cardiv: volume alone (i2)


def _clob(markets: dict[str, tuple[bool, OrderBook | None]]):
    return _Venue(markets=[Market(s, *s.split("-"), on, D("0.01"), D("0.0001"), D("0.0001"), D(10), D(1), 0) for s, (on, _) in markets.items()],
                  taker_fees={s: D("0.00025") for s in markets}, order_book=lambda s, *_: markets[s][1],
                  volumes_usd={s: {"usd": D(5000), "stale": False, "as_of": None} for s in markets})


def _sided(symbol: str, price: str, *, bids=True, asks=True) -> OrderBook:
    b = _book(symbol, price, "100", "0.1")
    return OrderBook(**{**{k: getattr(b, k) for k in b.__dataclass_fields__}, "bids": b.bids if bids else (), "asks": b.asks if asks else ()})


def test_a_tick_says_what_the_venue_answered_of_each_book(tmp_path, monkeypatch):
    kora = _clob({"cSOL-USDCx": (True, _sided("cSOL-USDCx", "60")), "CBTC-USDCx": (False, None),
                  "CETH-USDCx": (True, _sided("CETH-USDCx", "3000", asks=False)), "EXAU-USDCx": (True, _sided("EXAU-USDCx", "3600", bids=False, asks=False))})
    got = _tick(tmp_path, monkeypatch, optional={"temple": _temple(), "kora": kora})
    x = next(x for x in got["summary"]["not_read"] if x["venue"] == "kora")
    assert x["states"] == {"CBTC-USDCx": "halted", "CETH-USDCx": "no offers", "EXAU-USDCx": "empty"}
    assert "not read by us" not in x["text"]
    s = {**got["summary"], "t": time.time()}
    assert "unread_markets" not in s and not [k for k in wd.troubles(s, time.time(), False) if k.startswith("unread")]
    res = sc.run_checks(sc.load(tmp_path / "www" / "api" / "v1", tmp_path / "www", sleep=lambda s: None))
    assert not [f.key for r in res.values() for f in r.findings if f.key.startswith(("collector:not_read", "totals:"))]


def test_a_book_priced_in_a_token_whose_own_book_is_empty_says_so(tmp_path, monkeypatch):
    """Case d1: Temple's SBC/USDC empty, so cSOL/SBC cannot be valued; both were "not read by us" and the owner was written to."""
    empty = _sided("SBC/USDC", "0.999", bids=False, asks=False)
    got = _tick(tmp_path, monkeypatch, optional={"temple": _temple(**{"SBC/USDC": empty})})
    text = _said(got["summary"]["not_read"], "Temple")
    assert "1 order book that traded in the last 24 hours is empty right now (SBC/USDC;" in text
    assert "1 order book trades against SBC, whose own dollar book on Temple cannot be used right now (cSOL/SBC;" in text
    assert "not read by us" not in text and "temple_unread" not in got["summary"]
    res = sc.run_checks(sc.load(tmp_path / "www" / "api" / "v1", tmp_path / "www", sleep=lambda s: None))
    assert not [f.key for f in res["totals"].findings]  # the share of volume on markets we price leaves both out, and is right


def _unvalued(total: float, usd: dict, unvalued: list[str], doubt=()) -> tuple[list[str], list[str]]:
    report = {"BETH/USD1": 2e6, "CC/USD1": 3e6, "cSOL/USDC": 1e6}
    c = SimpleNamespace(slow={"temple_volume": report, "temple_total": total}, counted={"temple": {"missing": list(doubt)}} if doubt else {},
                        _temple_usd=lambda now: (usd, [], unvalued))
    return collect.Collector._temple_unvalued(c, 0)


def test_a_volume_that_is_whole_does_not_read_low():
    """Case T2: Temple moves its markets to a dollar token nobody has seen. Its own total holds them all the same."""
    new = ["BETH/USD1", "CC/USD1"]
    assert _unvalued(6e6, {"cSOL/USDC": 1e6}, [*new, "cSOL/SBC"]) == (["cSOL/SBC"], new)  # cSOL/SBC is not in its report
    assert _unvalued(1e6, {"cSOL/USDC": 1e6}, new) == (new, [])  # its total is the dollar markets' alone: they are missing from it
    assert _unvalued(6e6, {"cSOL/USDC": 1e6}, new, doubt=["CC/USD1"]) == (["CC/USD1"], ["BETH/USD1"])
    text = _said(build([row("temple", "Temple", vol=6e6)], unvalued={"temple": new}), "Temple")
    assert text == ("Temple: 2 markets trade against a token we have no dollar price of (BETH/USD1 and CC/USD1). What they traded is in "
                    "Temple's own 24-hour volume and in no token's volume here.")


@pytest.mark.parametrize("states,want", [({}, "Kora's Bitcoin book"), ({"CBTC-trUSD": "halted"}, "Kora's Bitcoin book (halted)"),
                                         ({"CBTC-trUSD": "no bids"}, "Kora's Bitcoin book (no bids)")])
def test_a_card_does_not_say_we_could_not_read_a_book_that_is_halted_or_empty(states, want):
    entries = build([row("kora", "Kora")], unread={"kora": {"CBTC-trUSD": 3e6}}, states={"kora": states})
    left = xf._left({"not_read": entries}, "CBTC")
    assert left == want and ("because we could not read" in xf._not_in("Not compared", left)) is not bool(states)
