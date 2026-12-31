"""31 Dec 2026, figures the site was short of: what Supanova's launched coins trade is said beside the volume total, with its
size; Tradecraft's pools without CC carry their volume, and a pool whose reserves are read is not one that does not publish
them; Temple's days in venue_history.json are our own record of them, and the DefiLlama total says what it sums."""

from __future__ import annotations

import asyncio
import json
import sys
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import collect  # noqa: E402
import gaps  # noqa: E402
import venue_history as vh  # noqa: E402
import venue_overview as vo  # noqa: E402
import weekly as wk  # noqa: E402
from cantonvenues import SupanovaPublicData, VenueRequestError  # noqa: E402
from test_weekly import END, FINAL, hist  # noqa: E402

D = Decimal
NOW = 1798718100
EDELX = {"admin": "edel-registrar::1220aa", "id": "EDELx", "symbol": "EDELX"}


# --- Supanova's launched coins ---

def _coin(n, vol, base=None) -> dict:
    return {"id": f"token_{n}", "volume24h": vol, "baseAsset": base}


def _coins(*pages, status=200) -> tuple:
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/tokens" and request.url.params["sort"] == "volume_24h"
        asked.append(request.url.params.get("cursor"))
        n = len(asked) - 1
        return httpx.Response(status, json={"items": pages[n], "page": {"hasMore": n + 1 < len(pages), "nextCursor": f"c{n + 1}"}})
    src = SupanovaPublicData(cc_admin="DSO::1220cc", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return asyncio.run(src.coins_volume()), asked


def test_a_coins_volume_is_in_the_asset_it_trades_against():
    got, asked = _coins([_coin(1, "9000000", EDELX), _coin(2, "300000.5"), _coin(3, "0")], [_coin(4, "0")])
    assert got == {("edel-registrar::1220aa", "EDELx"): D(9000000), ("DSO::1220cc", "Amulet"): D("300000.5")}
    assert asked == [None]  # largest first: past the first coin that did not trade there is nothing to add
    got, asked = _coins([_coin(1, "5"), _coin(2, "4")], [_coin(2, "4"), _coin(3, "3")])  # the second moved down a page
    assert got == {("DSO::1220cc", "Amulet"): D(12)} and asked == [None, "c1"]


def test_a_coin_that_does_not_parse_is_an_error_not_a_smaller_sum():
    for page in ([_coin(1, "5"), _coin(2, None)], [{"id": "x"}], "nonsense"):
        with pytest.raises(VenueRequestError):
            _coins(page)
    with pytest.raises(VenueRequestError):
        _coins([_coin(1, "5")], status=599)


def _collector(tmp_path, by, t=NOW) -> collect.Collector:
    c = collect.Collector(tmp_path / "www")
    c.cc_usd_last = D("0.1")
    c.slow = {"coins": {"t": t, "by": by}, "tokens_info": [
        {"instrument_admin": "edel-registrar::1220aa", "instrument_id": "EDELx", "instrument_symbol": "EDELx"}]}
    return c


def test_the_sum_is_at_our_prices_and_a_strangers_token_has_none(tmp_path):
    by = {("DSO::1220cc", "Amulet"): D(1_000_000), ("edel-registrar::1220aa", "EDELx"): D(9_000_000),
          ("edel-issuer-ant::1220aa", "ANTe"): D(10), ("someone::1220ff", "EDELx"): D(9_000_000)}
    got = _collector(tmp_path, by)._coins({"EDELX": D("0.006"), "ANTE": D(100)}, NOW)
    assert got["usd"] == pytest.approx(100_000 + 54_000 + 1000) and got["unpriced"] == ["EDELx"]
    assert _collector(tmp_path, by, NOW - 3700)._coins({}, NOW) == {}  # read over an hour ago: no size


ROWS = [{"id": "supanova", "name": "Supanova", "kind": "Spot AMM", "status": "priced", "volume_24h_usd": 168_000.0},
        {"id": "tradecraft", "name": "Tradecraft", "kind": "Spot AMM", "status": "priced", "volume_24h_usd": 300_000.0}]


def _said(coins, rows=ROWS) -> list[dict]:
    return gaps.build(rows, NOW, since={}, stale={}, coins={"supanova": coins})


def test_the_coins_are_said_beside_the_total_with_their_size():
    (x,) = _said({"usd": 258_220.0, "tokens": ["CC", "EDELx"], "unpriced": []})
    assert x["short"] == "Supanova's launched coins ($258K in 24 hours)" and x["affects"] == ["volume"]
    assert x["text"] == ("Supanova: the coins launched on it are not read here as markets, so what they trade is in no venue's volume "
                         "and not in the volume total. By Supanova's own list they traded $258K in 24 hours.")
    assert gaps.outside_total([x])[0]["short"] == x["short"] and x["last_volume_usd"] == 258_220.0
    (x,) = _said({"usd": 258_220.0, "tokens": ["CC", "NEWe"], "unpriced": ["NEWe"]})
    assert "at least $258K in 24 hours, without those traded against NEWe, which we have no dollar price of." in x["text"]
    (x,) = _said({})
    assert x["short"] == "Supanova's launched coins" and x["text"].endswith("How much that is could not be read right now.")
    down = _said({}, [{**ROWS[0], "status": "down", "volume_24h_usd": None}, ROWS[1]])
    assert [x["missing"] for x in down] == ["all"]  # it is out whole, and said so


def test_they_are_said_for_the_tokens_they_trade_against_and_hide_no_claim():
    said = _said({"usd": 258_220.0, "tokens": ["CC", "EDELx"], "unpriced": []})
    assert gaps.touching(said, "CC") == gaps.touching(said, "EDELX") == said
    assert gaps.touching(said, "CBTC", "USDCX") == [] and gaps.of(said, "prices") == []
    assert gaps.hides(said, "tradecraft", "volume", NOW, 300_000.0) == []  # it stands every day: named, not a rival unread


# --- pools of two tokens other than CC ---

def _with_pools(tmp_path) -> collect.Collector:
    c = collect.Collector(tmp_path / "www")
    c.cc_usd_last = D("0.1")
    c._other("tradecraft", "NEOPRIME", "USDXLR", D(242_000), D(268_000), None, formula="tradecraft", fee=D("0.0003"), pool_id="TC 1")
    c._other("tradecraft", "USDXLR", "cBNB", D(24_800), D(55), None, formula="tradecraft", fee=D("0.0003"), pool_id="TC 2")
    c.slow = {"tc_volume": {"TC 1": 125_901.998}}
    c.sources["tc_volume"] = int(collect.time.time())
    return c


def test_tradecrafts_pools_without_cc_carry_their_volume_and_what_they_hold(tmp_path):
    rows = {x["pair"]: x for x in _with_pools(tmp_path)._other_json({"NEOPRIME": D("1.16"), "USDXLR": D("1.05"), "CBNB": D(475)})}
    x = rows["NEOPRIME/USDXLR"]
    assert (x["volume_24h_usd"], x["reserves"], x["fee"]) == (125_902.0, [242_000.0, 268_000.0], 0.0003)
    assert rows["USDXLR/cBNB"]["volume_24h_usd"] is None  # not read this hour: unknown, not $0


def _entry(row, price) -> dict:
    data = {"pools": {"pools": {}, "other_pools": [], "cl_pools": []}, "lp": {"pools": [], "other_pools": [row]}}
    return vo.venue_pools(data, price, 0.1)[row["venue"]][0]


def test_a_pool_not_trading_shows_the_reserves_we_read():
    row = {"venue": "tradecraft", "pair": "USDXLR/cBNB", "tvl_usd": 52_000.0, "fee": 0.0003, "formula": "cp", "reserves": [24_800.0, 55.0],
           "volume_24h_usd": 7404.0, "not_trading_since": NOW - 9000}
    for price in ({"USDXLR": 1.05, "CBNB": 475.0}, {"USDXLR": 1.05}):
        p = _entry(row, price)
        card, line = vo.pool_card(p, {"img": {}, "sym": {}}, {}, "not read right now"), vo._pool_row(p, {}, {})
        assert p["res"] == ((24_800.0, "USDXLR"), (55.0, "cBNB")) and "not published" not in card + line
        assert "not trading" in card and "$7.4K" in line
    v7 = {**row, "pair": "CC/RIZE V7", "version": "V7", "price": 56.4, "reserves": [181_000.0, 13_589_094.0], "depth_1pct_usd": 777.0}
    p = _entry({k: v for k, v in v7.items() if k != "formula"}, {"CC": 0.1, "RIZE": 0.0018})
    card, line = vo.pool_card(p, {"img": {}, "sym": {}}, {}, ""), vo._pool_row(p, {}, {})
    assert p["line"] == "1 CC = 56.40 RIZE" and "not published" not in card + line
    old = _entry({k: v for k, v in row.items() if k != "reserves"}, {"USDXLR": 1.05})  # a file written before this
    assert "reserves not published" in vo.pool_card(old, {"img": {}, "sym": {}}, {}, "")


# --- venue_history.json ---

def test_temples_days_are_our_own_record_and_defillamas_stand_apart():
    state = {**hist(), "daily_total_of": ["Cantex", "Temple"]}
    first = END - 7 * 86400
    days = {"temple": {str(t): {"usd": 31e6 + t % 7, "t": FINAL} for t in range(first, END, 86400) if t != first + 86400}}
    doc = json.loads(json.dumps(vh.published(state, days)))
    mine = doc["daily"]["temple"]
    assert (mine["source"], mine["own_since"]) == ("temple", first)
    pts, theirs = dict(mine["points"]), dict(state["daily"]["temple"]["points"])
    assert pts[END - 86400] == round(31e6 + (END - 86400) % 7, 2) and first + 86400 not in pts  # a day we lack stays out
    assert pts[first - 86400] == theirs[first - 86400]
    assert doc["daily_outside"]["temple"] == state["daily"]["temple"] and doc["daily"]["cantex"] == state["daily"]["cantex"]
    assert "Canton DEX list that day (Cantex, Temple)" in doc["about"]["daily_total"] and "not all of Canton" in doc["about"]["daily_total"]
    back = vh.read(doc)  # the programs go on with DefiLlama's: the ledger's second record, and what "Canton" is judged by
    assert back == state and wk.week(back, FINAL, days) == wk.week(state, FINAL, days)
    assert vh.read(state) == state and vh.published(state, {})["daily"] == state["daily"]
    assert "daily_outside" not in vh.published(state, {})["about"]


def test_the_total_is_named_by_the_protocols_it_sums():
    dex = {"totalDataChartBreakdown": [[END, {"Temple": 1, "Cantex": None}], [END + 86400, {"Tradecraft": 2}], [0, None]]}
    assert vh.llama_names(dex) == ["Cantex", "Temple", "Tradecraft"]

