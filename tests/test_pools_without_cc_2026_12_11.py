"""11 Dec 2026: a token's pools against tokens other than CC are markets of it. Tradecraft's cBNB/USDXLR pool held
$51K and 55 of the 57 cBNB in existence, yet cBNB's page showed $1.4K of liquidity and a $484 price from three CC
pools ($445 to $856); the pool said $447. Each test fails on the code before the change."""

from __future__ import annotations

import asyncio
import sys
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import collect  # noqa: E402
import model as m  # noqa: E402
from cantonvenues.venues.reserves import ReservePool  # noqa: E402
from test_accuracy_batch1 import INST, _state, _tick, _Venue  # noqa: E402

D = Decimal


def _oneswap(*pools) -> _Venue:
    """OneSwap with pools of two named tokens: (symbol a, reserve a, symbol b, reserve b)."""
    return _Venue(pools=[ReservePool(venue="oneswap", pool_id=f"{a}-{b}", symbol_a=a, symbol_b=b, token_a=INST[a],
                                     token_b=INST[b], reserve_a=D(ra), reserve_b=D(rb), fee=D("0.003"),
                                     fee_source="test") for a, ra, b, rb in pools])


def _rows(tmp_path, monkeypatch, *pools) -> dict:
    """The usual tick plus a dust Cantex CC/cETH pool at $2,950 a cETH (100 CC, 0.004 cETH, CC at $0.118 on
    Cantex) and the OneSwap pools given."""
    got = _tick(tmp_path, monkeypatch, optional={"oneswap": _oneswap(*pools)}, states=[_state("cETH", "100", "0.004")])
    return {"tokens": {t["key"]: t for t in got["tokens"]["tokens"]}, "lp": got["lp"]}


def test_a_deep_pool_against_another_token_sets_the_price_not_a_dust_cc_pool(tmp_path, monkeypatch):
    # USDM1/cETH, 30,000 USDM1 ($1 on its own CC pool) against 20 cETH: $1,500 a cETH, $60K of reserves
    got = _rows(tmp_path, monkeypatch, ("USDM1", "30000", "cETH", "20"))
    ceth = got["tokens"]["CETH"]
    assert ceth["venues"]["cantex"]["price_usd"] == pytest.approx(2950, rel=1e-3)  # the dust CC pool alone
    assert ceth["price_usd"] == pytest.approx(1500, rel=1e-3)
    assert ceth["liquidity_usd"] > 59_000 and ceth["reserves_usd"] > 59_000
    assert ceth["depth_1pct_usd"] > 290  # the pool's ~$299 within 1%, against the CC pool's $0.12
    assert ceth["venues_trading"] == ["cantex", "oneswap"]
    (row,) = ceth["other_pools"]
    assert (row["venue"], row["pair"], row["vs"]) == ("oneswap", "USDM1/cETH", "USDM1")
    assert row["price_usd"] == pytest.approx(1500, rel=1e-3)
    assert row["volume_24h_usd"] is None  # this OneSwap gives no volume: unknown, not 0
    # one figure for the pool in the token's row and in lp.json (the self-check compares them)
    (lp,) = [x for x in got["lp"]["other_pools"] if x["pair"] == "USDM1/cETH"]
    assert row["liquidity_usd"] == pytest.approx(lp["tvl_usd"], rel=1e-9)


def test_a_pool_weighs_what_the_thinner_leg_of_its_path_trades(tmp_path, monkeypatch):
    # the same pool prices USDM1 through cETH, whose own market is the $0.12-deep dust pool: weighed by the
    # pool's depth alone, USDM1 would read about $1.48 (cETH's $2,950 times 20/30,000)
    usdm1 = _rows(tmp_path, monkeypatch, ("USDM1", "30000", "cETH", "20"))["tokens"]["USDM1"]
    assert usdm1["price_usd"] == pytest.approx(1.0, abs=1e-3)
    assert [x["pair"] for x in usdm1["other_pools"]] == ["USDM1/cETH"]
    assert usdm1["liquidity_usd"] > 59_000  # its reserves count all the same


def test_no_pool_moves_the_dollar_every_price_is_read_in(tmp_path, monkeypatch):
    # USDCx/USDM1 2% off: USDCx stays $1 (CoinGecko, the anchor); the pool counts in its liquidity
    toks = _rows(tmp_path, monkeypatch, ("USDCx", "10000", "USDM1", "10200"))["tokens"]
    assert toks["USDCX"]["price_usd"] == pytest.approx(1.0, abs=2e-4)
    assert [x["pair"] for x in toks["USDCX"]["other_pools"]] == ["USDCx/USDM1"]
    assert toks["USDM1"]["price_usd"] < 0.9995  # the pool's $0.98 for USDM1 weighs in, by USDCx's thin market


def _cbnb(tmp_path, still: bool):
    """cBNB as it stood on 11 Dec 2026: a CC pool at $856 ($752 of reserves), USDXLR's $70K CC pool at $1,
    and Tradecraft's USDXLR/cBNB pool (24,681 USDXLR, 55.24 cBNB)."""
    c = collect.Collector(tmp_path)
    asyncio.run(c.http.aclose())
    cc_usd = D("0.1")
    books = {"CBNB": {"cantex": m.VenuePool("cantex", "cBNB", D(3760), D("0.43925"), D("0.003"), D("0.9"),
                                            lambda s, a: a, "cp", D("0.003"))},
             "USDXLR": {"cantex": m.VenuePool("cantex", "USDXLR", D(700000), D(70000), D("0.003"), D("0.9"),
                                              lambda s, a: a, "cp", D("0.003"))}}
    c._other("tradecraft", "USDXLR", "cBNB", D("24681.28"), D("55.24"), lambda s, a: a, formula="tradecraft",
             fee=D("0.003"), pool_id="TC USDXLR/cBNB LP")
    if still:
        c.other_pools[0]["still"] = {"pair": "USDXLR/cBNB", "since": 1, "gap": 0.1}
    base = c._prices(books, cc_usd, {})
    return c, base, c._with_other_pools(base, books, cc_usd, {})


def test_cbnb_reads_its_deep_pool(tmp_path):
    _, base, prices = _cbnb(tmp_path, still=False)
    assert float(base["CBNB"]) == pytest.approx(856, rel=1e-3)
    assert 446 < prices["CBNB"] < 460  # the pool's $446.8, with the CC pool's $856 weighing $3.75 of $250
    # USDXLR through the pool at cBNB's CC-pool price ($1.92) weighs that pool's $3.75 against its own $698:
    # +0.5%, the dust pool's weight and no more
    assert float(prices["USDXLR"]) == pytest.approx(1.0, abs=6e-3)


def test_a_pool_marked_not_trading_prices_nothing_but_is_listed(tmp_path):
    c, base, prices = _cbnb(tmp_path, still=True)
    assert prices["CBNB"] == base["CBNB"]
    (row,) = c._other_rows("CBNB", prices, {"TC USDXLR/cBNB LP": 9.4}, True)
    assert row["not_trading_since"] == 1


def test_tradecrafts_own_volume_of_the_pool_is_its_tokens(tmp_path):
    c, _, prices = _cbnb(tmp_path, still=False)
    tc_vol = {"TC USDXLR/cBNB LP": 9.4, "TC CC/cBNB LP": 0.0}
    (row,) = c._other_rows("CBNB", prices, tc_vol, True)
    assert row["volume_24h_usd"] == 9.4 and row["pair"] == "USDXLR/cBNB" and row["vs"] == "USDXLR"
    assert c._other_rows("USDXLR", prices, tc_vol, True)[0]["volume_24h_usd"] == 9.4
    # a Tradecraft volume past its age limit is unknown, not $0
    assert c._other_rows("CBNB", prices, tc_vol, False)[0]["volume_24h_usd"] is None


def test_the_step_drops_only_its_keys_samples(tmp_path):
    c = collect.Collector(tmp_path)
    asyncio.run(c.http.aclose())
    step = next(s for s in collect.STEPS if s["id"] == "pools-without-cc")
    assert "CBNB" in step["keys"] and step["drops_keys"] and step["premium"]
    c.history = {"t": [1, 2, 3], "usd": {"CC": [0.1, 0.1, 0.1], "CBNB": [484.0, 485.0, 483.0], "CETH": [1, 2, 3]},
                 "premium": {"CBNB": [0.0, 0.0, 0.0]},
                 "steps": [{"id": s["id"], "t": 0} for s in collect.STEPS if s["id"] != "pools-without-cc"]}
    c._mark_steps(4)
    h = c.history
    assert h["usd"]["CBNB"] == [None, None, None] and h["premium"]["CBNB"] == [None, None, None]
    assert h["usd"]["CC"] == [0.1, 0.1, 0.1] and h["usd"]["CETH"] == [1, 2, 3]
    assert h["steps"][-1]["id"] == "pools-without-cc" and h["steps"][-1]["t"] == 4
    c._mark_steps(5)  # once only
    assert [s["id"] for s in h["steps"]].count("pools-without-cc") == 1
