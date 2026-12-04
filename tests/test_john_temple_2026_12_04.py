"""2026-12-04: what F promised John Cutrone (Temple, 2-3 Dec): the execution table to $1M and $2M (exit to
$2M); each venue against the outside price, a venue more than 1% off it marked, never dropped (F: 1%, one
rule for every venue); each venue's taker delay where it states one (Kora: 400 ms on every market, with the
most one order may be; Rocky states none)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import exit_cost  # noqa: E402
import model as m  # noqa: E402
import venue_pages as vp  # noqa: E402
from cantonvenues.venues.kora import KoraAdapter  # noqa: E402
from test_accuracy_batch1 import _tick  # noqa: E402

SITE = (ROOT / "examples" / "canton_venues" / "site" / "index.html").read_text()


# --- 1. $1M and $2M ------------------------------------------------------------------------------------

def test_the_sizes_reach_two_million_and_the_seven_before_stay():
    assert m.SIZES_USD == (100, 1_000, 10_000, 50_000, 100_000, 250_000, 500_000, 1_000_000, 2_000_000)
    assert exit_cost.LADDER_USD[-2:] == (1_000_000, 2_000_000)
    assert vp.SIZE_LABEL[1_000_000] == "$1M" and vp.SIZE_LABEL[2_000_000] == "$2M"
    # the page writes a million as one, not "$1,000K"
    assert 'v >= 1e6 ? "$" + (v / 1e6)' in SITE and "nine trade sizes, $100 to $2M" in SITE


def test_a_tick_publishes_both_new_sizes(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch)
    assert out["execution"]["sizes_usd"][-2:] == [1_000_000, 2_000_000]
    assert out["exit"]["ladder_usd"][-1] == 2_000_000
    assert out["execution"]["off_reference_limit"] == 0.01


# --- 2. against the outside price ----------------------------------------------------------------------

def _prem(key, canton, ref, by_venue=None, status="ok", name="BTC"):
    return {"key": key, "status": status, "canton_usd": canton, "reference_usd": ref, "reference": name,
            "kind": "reference", "premium": canton / ref - 1, "premium_by_venue": by_venue or {}}


def test_a_dollar_pair_marks_a_venue_more_than_one_percent_off_and_draws_the_line():
    pairs = [{"key": "CBTC:USD", "kind": "usd", "token": "CBTC", "venues": ["temple", "kora", "cantex"], "rows": []}]
    prem = [_prem("CBTC", 100.0, 101.0, {"temple": -0.004, "kora": 0.0101, "cantex": -0.0125, "rocky": -0.05})]
    m.reference_marks(pairs, prem)
    ref = pairs[0]["reference"]
    assert ref["name"] == "BTC" and ref["off"] == ["cantex", "kora"]  # Temple at -0.4% is not
    assert "rocky" not in ref["gap"]  # a venue not in the pair is not in its reference
    # selling at the outside price returns 1% more than at the Canton price; buying there gets 0.99% less
    assert ref["sell_cost_bps"] == pytest.approx(-100.0) and ref["buy_cost_bps"] == pytest.approx(99.01, abs=0.01)


def test_a_cc_pair_compares_each_venues_rate_so_canton_cc_alone_marks_nobody():
    # Canton CC is 2% below global CC markets; a pool whose CBTC/CC rate matches outside markets is not marked
    cc_ref, cc_canton, btc_ref, btc_canton = 0.10, 0.098, 50_000.0, 49_000.0
    outside = cc_ref / btc_ref  # CBTC per CC at outside prices
    pairs = [{"key": "CBTC", "kind": "cc", "venues": ["cantex", "oneswap"], "rows": [],
              "market_mid": cc_canton / btc_canton, "mid": {"cantex": outside, "oneswap": outside / 1.02}},
             {"key": "USDCX", "kind": "cc", "venues": ["temple", "tradecraft"], "rows": [],
              "market_mid": 0.098, "mid": {"temple": 0.0995, "tradecraft": 0.0985}}]
    prem = [_prem("CC", cc_canton, cc_ref, name="global CC markets"), _prem("CBTC", btc_canton, btc_ref),
            {**_prem("USDCX", 1.0, 1.0, name="1.00 peg"), "kind": "peg"}]
    m.reference_marks(pairs, prem)
    cbtc, usdcx = pairs[0]["reference"], pairs[1]["reference"]
    assert cbtc["gap"]["cantex"] == pytest.approx(0.0) and cbtc["gap"]["oneswap"] == pytest.approx(0.02)
    assert cbtc["off"] == ["oneswap"] and cbtc["name"] == "BTC over global CC markets"
    # the line: a CC sale at the outside rate against the Canton mid
    assert cbtc["sell_cost_bps"] == pytest.approx((1 - outside / (cc_canton / btc_canton)) * 1e4, abs=0.01)
    # CC/USDCx: CC's own price on each venue against global CC markets
    assert usdcx["gap"] == {"temple": pytest.approx(-0.005), "tradecraft": pytest.approx(-0.015)}
    assert usdcx["off"] == ["tradecraft"] and usdcx["name"] == "global CC markets"


def test_no_outside_price_this_tick_means_no_reference_and_an_old_one_goes():
    pairs = [{"key": "EXAU:USD", "kind": "usd", "token": "EXAU", "venues": ["kora"], "rows": [],
              "reference": {"off": ["kora"]}}]
    m.reference_marks(pairs, [{"key": "EXAU", "status": "spot market closed", "reference": "gold spot"}])
    assert "reference" not in pairs[0]
    pairs = [{"key": "HANDL", "kind": "cc", "venues": ["cantex"], "rows": [], "market_mid": 1.0, "mid": {"cantex": 1.0}}]
    m.reference_marks(pairs, [_prem("CC", 0.1, 0.1, name="global CC markets")])
    assert "reference" not in pairs[0]  # HANDL has no outside price at all


def test_the_page_marks_draws_and_explains_and_never_drops():
    assert "${refTag(pair, v)}</th>" in SITE  # under the venue's name in the table
    assert SITE.count("${V[v]}${refTag(pair, v)}</td>") == 2  # and in the hover card, filled or not
    assert 'class="refline"' in SITE and "The dashed line is a trade at" in SITE
    assert "It stays in the comparison and can still be best." in SITE
    # the mark touches nothing that picks the best
    fill = SITE[SITE.index("const fillable"):SITE.index("function execCost")]
    assert "reference" not in fill


# --- 3. taker delay --------------------------------------------------------------------------------------

def test_kora_states_its_delay_and_caps_and_a_bad_field_is_left_out():
    k = KoraAdapter()

    async def raw():
        return [{"symbol": "CC-USDCx", "takerDelayMs": 400, "maxOrderQtyMarket": "500000.0", "maxOrderQtyLimit": "10000000.0"},
                {"symbol": "CBTC-USDCx", "takerDelayMs": "400", "maxOrderQtyMarket": "1.0", "maxOrderQtyLimit": "n/a"},
                {"symbol": "X-USDCx"}, {"takerDelayMs": 400}]
    k._markets_raw = raw
    got = asyncio.run(k.order_rules())
    assert got == {"CC-USDCx": {"taker_delay_ms": 400, "max_market_qty": 500000.0, "max_limit_qty": 10000000.0},
                   "CBTC-USDCx": {"taker_delay_ms": 400, "max_market_qty": 1.0}}


def test_the_venue_page_says_it_once_where_markets_agree_and_market_by_market_where_not():
    same = {"CC-USDCx": {"taker_delay_ms": 400, "max_market_qty": 500000.0, "max_limit_qty": 1e7},
            "CBTC-USDCx": {"taker_delay_ms": 400, "max_market_qty": 1.0, "max_limit_qty": 10.0},
            "CBTC-eXAU": {"taker_delay_ms": 400, "max_market_qty": 1.0, "max_limit_qty": 10.0}}
    delay, caps = vp.order_rule_lines("Kora", same)
    assert delay.startswith("Taker delay: 400 ms on every market, as Kora's market list states it, read every tick.")
    assert "a market order 1 CBTC, 500,000 CC; a limit order 10 CBTC, 10,000,000 CC." in caps
    assert "do not apply these caps" in caps
    apart = {"CC-USDCx": {"taker_delay_ms": 400}, "CBTC-USDCx": {"taker_delay_ms": 250, "max_market_qty": 1.0},
             "CBTC-eXAU": {"max_market_qty": 2.0}}
    delay, caps = vp.order_rule_lines("Kora", apart)
    assert "250 ms on CBTC-USDCx, 400 ms on CC-USDCx" in delay
    assert "1 CBTC on CBTC-USDCx, 2 CBTC on CBTC-eXAU" in caps and "limit order" not in caps
    assert vp.order_rule_lines("Kora", {}) == []
    assert any("Rocky's market list states neither" in c for c in vp.CAVEATS["rocky"])
