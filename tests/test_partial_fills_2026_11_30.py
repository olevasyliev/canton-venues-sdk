"""Partial fills (30 Nov 2026): a trader at a venue asked, for a size a venue cannot fill, for the cost of
the part it does fill with the rest marked unfilled. Where a venue's ``out`` is null, best execution's
row now carries ``partial`` for it; the quote, the trade check and the exit ladder say the same; the
home page writes "fills $10.5K of $50K" with that part's cost; the self-check recomputes it.

Every figure that was published before is unchanged: the full-fill rows of a fixture with books that run
out at every kind of place hash the same as the model at 4344624 made them."""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import re
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

SITE = Path(__file__).resolve().parents[1] / "examples" / "canton_venues"
sys.path.insert(0, str(SITE))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import exit_cost  # noqa: E402
import model as m  # noqa: E402
import selfcheck as sc  # noqa: E402
import trade_check  # noqa: E402
from test_accuracy_batch1 import TEMPLE_CC_MID, _book, _tick  # noqa: E402
from test_audit_collect_2026_11_30 import _crossed, _rocky  # noqa: E402
from test_audit_mcp_2026_11_30 import _fn, _write_api, ms  # noqa: E402, F401  (ms: the server, as a fixture)
from test_kora_venue_2026_11_23 import _kora  # noqa: E402

D = Decimal
FEES = {"cantex": {"unit": "cc", "point": 1.1, "low": 0.7, "high": 3.6, "basis": "measured"},
        "tradecraft": {"unit": "usd", "point": 0.0, "low": 0.0, "high": 0.0, "basis": "measured"},
        "temple": {"unit": "cc", "point": 0.0, "low": 0.0, "high": 0.0, "basis": "documented"},
        "kora": {"unit": "cc", "point": 1.5, "low": 1.5, "high": 1.5, "basis": "assumed"},
        "rocky": {"unit": "cc", "point": 1.5, "low": 1.5, "high": 1.5, "basis": "assumed"}}
CC_USD, USDCX_USD, CBTC_USD = D("0.0735"), D("0.9996"), D("59000")


def levels(start, step, n, size, down):
    return tuple((start - i * step if down else start + i * step, size) for i in range(n))


def book(venue, symbol, bid, ask, step, n, size, fee="0.00025", quote_usd=USDCX_USD):
    return m.BookVenue(venue, symbol, levels(D(bid), D(step), n, D(size), True),
                       levels(D(ask), D(step), n, D(size), False), quote_usd, D(fee))


def pool(venue, token, cc, tok, formula, fee):
    cc, tok, fee = D(cc), D(tok), D(fee)
    return m.VenuePool(venue, token, cc, tok, fee, D("0.9"), m.FORMULAS[formula](cc, tok, fee), formula, fee)


def markets() -> dict[str, list[m.Hop]]:
    """Two CC/USDCx pools, three CC/USDCx books (deep, thin, tiny), a CC/CBTC pool, three CBTC books: a
    two-swap route through each book venue, limited by its first leg (Rocky) or its second (Temple, Kora)."""
    tc = pool("tradecraft", "USDCx", "3800000", "279300", "tradecraft", "0.003")
    cx_u = pool("cantex", "USDCx", "556000", "40866", "cantex", "0.0005")
    cx_b = pool("cantex", "CBTC", "2000000", "2.4915", "cantex", "0.003")
    temple_cc = book("temple", "CC/USDCx", "0.07349", "0.07351", "0.00001", 60, "400000")   # ~$1.7M a side
    kora_cc = book("kora", "CC-USDCx", "0.0734", "0.0735", "0.0001", 4, "40000")           # ~$11.7K a side
    rocky_cc = book("rocky", "CC-USDCX", "0.0733", "0.0737", "0.0002", 2, "3000")          # ~$440 a side
    temple_b = book("temple", "CBTC/USDCx", "58990", "59010", "5", 40, "0.08")             # ~$190K a side
    kora_b = book("kora", "CBTC-USDCx", "58980", "59020", "4", 10, "0.004")               # ~$2.4K a side
    rocky_b = book("rocky", "CBTC-USDCX", "58950", "59050", "10", 5, "0.01")
    return {"tradecraft": [m.replace(m.pool_hop(tc), usd=D(560000))],
            "cantex": [m.replace(m.pool_hop(cx_u), usd=D(81700)), m.replace(m.pool_hop(cx_b), usd=D(294000))],
            "temple": [m.pool_hop(m.CCBook("temple", "USDCx", temple_cc)), m.book_hop(temple_b, "CBTC", "USDCX")],
            "kora": [m.pool_hop(m.CCBook("kora", "USDCx", kora_cc)), m.book_hop(kora_b, "CBTC", "USDCX")],
            "rocky": [m.pool_hop(m.CCBook("rocky", "USDCx", rocky_cc)), m.book_hop(rocky_b, "CBTC", "USDCX")]}


def ladders() -> dict[str, list[dict]]:
    hops = markets()
    with m.fees_from(FEES):
        out = {}
        for sym, label in (("USDCX", "USDCx"), ("CBTC", "CBTC")):
            routes = {v: m.Route(v, label, m.CC, sym, tuple(ps)) for v, hs in hops.items()
                      if (ps := m.venue_paths(hs, m.CC, sym, m.MIN_MARKET_USD))}
            out[sym] = m.ladder(routes, CC_USD, CC_USD / (USDCX_USD if sym == "USDCX" else CBTC_USD))
        dollar = {"USDCX": USDCX_USD}
        dr = m.DollarRoutes({v: [m.Route(v, "CBTC", d, "CBTC", tuple(ps)) for d in dollar
                                 if (ps := m.venue_paths(hs, d, "CBTC", m.MIN_MARKET_USD))]
                             for v, hs in hops.items()}, dollar)
        out["CBTC:USD"] = m.usd_ladder(dr, CBTC_USD, CC_USD)
    return out


def _row(rows, side, size):
    return next(r for r in rows if r["side"] == side and r["size_usd"] == size)


# === the model ======================================================================================

def test_every_figure_published_before_is_unchanged_bit_for_bit(monkeypatch):
    """The rows without ``partial`` hash as the model at 4344624 (before partial fills) made them: 42 rows,
    70 cells where a venue cannot fill, every one of them now with a partial fill. From 3 Dec 2026 a row
    whose best venue would lose more than 10% names none: the hash is of the rows before that rule, which
    ``test_past_a_ten_percent_loss_only_the_best_and_its_edge_change`` checks on its own."""
    monkeypatch.setattr(m, "drop_ruinous_best", lambda r: r)
    # $1M and $2M joined on 4 Dec 2026 (John Cutrone, Temple): the seven sizes before them hash as before
    got = {k: [r for r in rs if r["size_usd"] <= 500_000] for k, rs in ladders().items()}
    bare = {k: [{f: x for f, x in r.items() if f != "partial"} for r in rs] for k, rs in got.items()}
    digest = hashlib.sha256(json.dumps(bare, sort_keys=True).encode()).hexdigest()
    assert digest == "3b73fb33c0597b083a0388576eb45a35c22a1d5729a275311d5c5ac67589beba"
    nulls = [(k, r["side"], r["size_usd"], v) for k, rs in got.items() for r in rs for v, o in r["out"].items() if o is None]
    parts = [(k, r["side"], r["size_usd"], v) for k, rs in got.items() for r in rs for v in r.get("partial") or {}]
    assert len(nulls) == 70 and sorted(parts) == sorted(nulls)
    # a row where every venue fills has no ``partial`` key at all
    assert "partial" not in _row(got["USDCX"], "sell", 100)


def test_a_partial_fill_never_wins_a_size():
    for rows in ladders().values():
        for r in rows:
            for v in r.get("partial") or {}:
                assert r["out"][v] is None and v not in r["out_net"] and v not in r["cost_bps"]
                assert v not in (r["best"], r["best_net"]) and v not in r["swaps"]


def test_a_book_that_runs_out_mid_level_fills_its_whole_side():
    """Kora's CC bids: four levels of 40,000 CC from 0.0734 down. Selling $50K of CC (680K CC) takes all
    160,000 CC; the cost of that part is measured against the market price as a full fill's is."""
    r = _row(ladders()["USDCX"], "sell", 50_000)
    p = r["partial"]["kora"]
    quote = sum((D("0.0734") - i * D("0.0001")) * 40_000 for i in range(4)) * (1 - D("0.00025"))
    mid = CC_USD / USDCX_USD
    assert p["amount_in"] == 160_000.0 and p["out"] == float(quote)
    assert p["filled_usd"] == float(160_000 * CC_USD) and p["filled_share"] == pytest.approx(160_000 / r["amount_in"])
    assert p["cost_bps"] == pytest.approx(float((1 - quote / (160_000 * mid)) * 10_000))
    assert p["fee_usd"] == float(D("1.5") * CC_USD) and p["out_net"] == pytest.approx(float(quote - D("1.5") * mid))
    assert p["swaps"] == 1 and "via" not in p
    # mid-level: a sale that ends inside the third level takes exactly what was asked, no partial
    b = book("kora", "CC-USDCx", "0.0734", "0.0735", "0.0001", 4, "40000")
    assert b.sell_base_fill(D(90_000)) == (D(90_000), b.sell_base(D(90_000)))
    assert b.sell_base_fill(D(170_000))[0] == 160_000 and b.sell_base(D(170_000)) is None
    spent, got = b.buy_base_fill(D(1_000_000))
    assert spent == sum((D("0.0735") + i * D("0.0001")) * 40_000 for i in range(4)) and got == 160_000 * (1 - D("0.00025"))


def test_exactly_at_a_level_boundary_is_a_full_fill():
    b = book("kora", "CC-USDCx", "0.0734", "0.0735", "0.0001", 4, "40000")
    hop = m.book_hop(b, m.CC, "USDCX")
    route = m.Route("kora", "USDCx", m.CC, "USDCX", ((hop,),))
    for qty in (D(80_000), D(160_000)):  # the end of the second level, the end of the book
        assert m.walk_most((hop,), m.CC, qty) == (qty, b.sell_base(qty))
        assert route.partial(True, qty) == (0, 0, ())  # it fills: no partial
        assert route.best(True, qty)[0] > 0
    took, got, path = route.partial(True, D("160000.000001"))
    assert (took, got, path) == (D(160_000), b.sell_base(D(160_000)), (hop,))


def test_an_empty_side_is_no_market_and_has_no_partial_fill():
    raw = {"cc_usd": 0.1, "pools": {}, "other_pools": [], "not_trading": [],
           "books": {"CC": {"CC-USDCx": {"venue": "kora", "symbol": "CC-USDCx", "quote": "USDCX", "quote_usd": 1.0,
                                         "fee": 0.0, "bids": [], "asks": [["0.1", "1000"]]}}}}
    assert not m.venue_hops(raw).get("kora")  # book_hop refuses it (ValueError), as before
    assert m.venue_partials(raw, m.CC, "USDCX", D(5000), D(1)) == {}
    assert m.BookVenue("kora", "X", (), (), D(1), D(0)).sell_base_fill(D(5)) == (0, 0)


def test_a_two_swap_route_limited_by_its_first_leg():
    """Rocky, CC to USDCx to CBTC: its CC bids (6,000 CC, ~$440) run out before its CBTC asks (~$2,950);
    the USDCx they bring is spent on the asks, which hold it."""
    r = _row(ladders()["CBTC"], "sell", 10_000)
    p = r["partial"]["rocky"]
    rocky = markets()["rocky"]
    usdcx = rocky[0].out(m.CC, D(6_000))
    assert p["amount_in"] == 6_000.0 and p["swaps"] == 2 and p["via"] == "USDCX"
    assert p["out"] == float(rocky[1].out("USDCX", usdcx))
    assert p["fee_usd"] == float(2 * D("1.5") * CC_USD)  # its route's network fee, charged whole
    # Kora's CC bids (160,000 CC) hold more than its CBTC asks take: its second leg limits it
    assert _row(ladders()["CBTC"], "sell", 50_000)["partial"]["kora"]["amount_in"] < 160_000


def test_a_two_swap_route_limited_by_its_second_leg():
    """Temple, CC to USDCx to CBTC at $500K: its CBTC asks (~$190K) run out first. The CC in is the amount
    whose USDCx is exactly what those asks take (here: the CC book's own walk inverted by hand), and the
    CBTC out is the asks' whole side."""
    r = _row(ladders()["CBTC"], "sell", 500_000)
    p = r["partial"]["temple"]
    cbtc = book("temple", "CBTC/USDCx", "58990", "59010", "5", 40, "0.08")
    cap = sum(px * q for px, q in cbtc.asks)
    gross, acc, need = cap / (1 - D("0.00025")), D(0), D(0)
    for px, q in book("temple", "CC/USDCx", "0.07349", "0.07351", "0.00001", 60, "400000").bids:
        if acc + px * q >= gross:
            need += (gross - acc) / px
            break
        acc, need = acc + px * q, need + q
    assert p["amount_in"] == pytest.approx(float(need), rel=1e-15)
    assert p["out"] == pytest.approx(float(sum(q for _, q in cbtc.asks) * (1 - D("0.00025"))), rel=1e-15)
    assert p["filled_share"] < 1 and p["filled_usd"] == pytest.approx(float(need * CC_USD), rel=1e-15)


def test_a_pool_first_then_a_book_is_cut_where_the_book_runs_out():
    """A pool takes any amount, so the book after it limits: the pool's input is found whose output is what
    the book takes, whatever the pool's formula (bisection)."""
    for formula in ("cantex", "tradecraft", "cp"):
        p = pool("x", "USDCx", "5000000", "367500", formula, "0.003")
        b = book("x", "CBTC-USDCx", "58980", "59020", "4", 10, "0.004")
        path = (m.pool_hop(p), m.book_hop(b, "CBTC", "USDCX"))
        cap = sum(px * q for px, q in b.asks)
        took, got = m.walk_most(path, m.CC, D(10_000_000))
        assert path[0].out(m.CC, took) <= cap and abs(path[0].out(m.CC, took) / cap - 1) < D("1e-20")
        # the bisection stops a hair under what the book takes, at the last of Decimal's 28 digits
        assert abs(got / (sum(q for _, q in b.asks) * (1 - D("0.00025"))) - 1) < D("1e-24")


def test_a_partial_fill_its_network_fee_would_take_is_not_published():
    """A book holding 10 CC of bids, its venue's fee 1.5 CC a trade: the part returns ~1 USDCx and the fee
    takes ~0.11, so it is a partial fill; at a fee of 15 CC it would return nothing and is not one."""
    tiny = m.CCBook("rocky", "USDCx", book("rocky", "CC-USDCX", "0.0733", "0.0737", "0.0002", 1, "10"))
    pools = {"tradecraft": pool("tradecraft", "USDCx", "3800000", "279300", "tradecraft", "0.003"), "rocky": tiny}
    with m.fees_from(FEES):
        assert "rocky" in _row(m.ladder(pools, CC_USD, CC_USD / USDCX_USD), "sell", 1_000)["partial"]
    with m.fees_from({**FEES, "rocky": {**FEES["rocky"], "point": 15.0, "low": 15.0, "high": 15.0}}):
        row = _row(m.ladder(pools, CC_USD, CC_USD / USDCX_USD), "sell", 1_000)
    assert row["out"]["rocky"] is None and "partial" not in row


def test_dollar_pairs_say_what_a_book_fills_in_dollars():
    rows = ladders()["CBTC:USD"]
    buy, sell = _row(rows, "buy", 10_000), _row(rows, "sell", 10_000)
    kb = book("kora", "CBTC-USDCx", "58980", "59020", "4", 10, "0.004")
    spent = sum(px * q for px, q in kb.asks)  # USDCx: the dollars are that at USDCx's price
    assert buy["partial"]["kora"]["amount_in"] == pytest.approx(float(spent * USDCX_USD), rel=1e-15)
    assert buy["partial"]["kora"]["filled_usd"] == buy["partial"]["kora"]["amount_in"]
    assert buy["partial"]["kora"]["out"] == float(D("0.04") * (1 - D("0.00025")))
    assert sell["partial"]["kora"]["amount_in"] == 0.04  # its bids: ten levels of 0.004 CBTC
    assert sell["partial"]["kora"]["filled_usd"] == pytest.approx(0.04 * float(CBTC_USD))
    for r in (buy, sell):
        p = r["partial"]["kora"]
        assert p["filled_share"] == pytest.approx(p["filled_usd"] / r["size_usd"], rel=1e-12)


# === the collector writes it, and a crossed or stale book stays refused =============================

def _usdcx(out):
    return next(p for p in out["execution"]["pairs"] if p["key"] == "USDCX")


def test_the_collector_publishes_the_partial_fill_of_a_thin_book(tmp_path, monkeypatch):
    rocky = _rocky([SimpleNamespace(symbol="CBTC-USDCX", turnover_24h=D(1), last_price=D("83690"))],
                   cc_book=_book("CC-USDCX", TEMPLE_CC_MID, "100", "0.00001"))  # 6,000 CC a side, ~$700
    out = _tick(tmp_path, monkeypatch, optional={"rocky": rocky})
    row = next(r for r in _usdcx(out)["rows"] if r["side"] == "sell" and r["size_usd"] == 1_000)
    assert row["out"]["rocky"] is None and row["partial"]["rocky"]["amount_in"] == 6000.0
    assert 0 < row["partial"]["rocky"]["filled_usd"] < 1_000 and row["best"] != "rocky"
    # and the self-check finds nothing wrong with what the tick wrote
    snap = sc.load(tmp_path / "www" / "api" / "v1")
    assert not [f for f in sc.check_consistency(snap).findings if "partial" in f.key]
    assert not [f for f in sc.check_recompute(snap).findings if "partial" in f.key]


@pytest.mark.parametrize("case", ["crossed", "stale"])
def test_a_crossed_or_stale_book_stays_refused_and_has_no_partial_fill(case, tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from cantonvenues.core.models import OrderBook
    if case == "crossed":
        venue, optional = "rocky", {"rocky": _rocky(
            [SimpleNamespace(symbol="CBTC-USDCX", turnover_24h=D(1), last_price=D("83690"))],
            cc_book=_crossed("CC-USDCX", TEMPLE_CC_MID, "100", "0.00001"))}
    else:
        kora = _kora()
        old = _book("CC-USDCx", TEMPLE_CC_MID, "100", "0.00001")
        kora.reads["order_book"] = lambda s, *_: (OrderBook(s, datetime.now(UTC) - timedelta(minutes=20), old.bids, old.asks)
                                                  if s == "CC-USDCx" else _kora().reads["order_book"](s))
        venue, optional = "kora", {"kora": kora}
    out = _tick(tmp_path, monkeypatch, optional=optional)
    pair = _usdcx(out)
    assert venue not in pair["venues"]
    # every CC pair goes through that CC book on this venue: none has a partial fill for it (its other
    # books, read and fresh, still fill and fill part in the dollar pairs)
    assert not any(venue in (r.get("partial") or {}) for p in out["execution"]["pairs"] if p["kind"] == "cc"
                   for r in p["rows"])


# === quote, check and exit ==========================================================================

def test_quote_says_what_a_venue_that_cannot_fill_does_fill(ms, tmp_path, monkeypatch):  # noqa: F811
    """Temple's CC book in the fixture: 1,000,000 CC of bids (0.0998 and 0.0980). Selling 2,000,000 CC:
    Temple fills half, for 98,900 USDCx, 110 bp under our prices; the pools fill it all and one is best."""
    import time
    _write_api(ms, tmp_path, monkeypatch, int(time.time()) - 60)
    q = _fn(ms, "quote")("CC", "USDCx", amount=2_000_000)
    t = q["by_venue"]["temple"]
    assert t["amount_out"] is None and t["note"] == "no fill: its order book runs out before this size"
    assert t["partial"] == {"amount_in": 1_000_000.0, "filled_share": 0.5, "filled_usd": 100_000.0,
                            "amount_out": 98_900.0, "after_network_fee": 98_899.85, "cost_bps": 110.0,
                            "swaps": 1, "markets": ["CC/USDCx"]}
    # the pools fill it all, but the most any returns is more than 10% under the sale's value: no venue
    # is best (3 Dec 2026), the note names the one that returns the most
    full = {v: x["after_network_fee"] for v, x in q["by_venue"].items() if x["amount_out"]}
    top = max(full, key=full.get)
    assert top in ("tradecraft", "oneswap") and q["best_venue"] is None and q["amount_out"] is None
    assert q["no_best"].startswith("No venue fills the whole amount within 10% of its value") and f"{top}'s" in q["no_best"]
    # the same sale through exit_cost's amount_usd
    sale = _fn(ms, "exit_cost")("CC", amount_usd=200_000)["this_sale"]
    assert sale["by_venue"]["temple"]["partial"]["filled_share"] == 0.5
    assert sale["by_venue"]["temple"]["usdcx_after_network_fee"] is None


def test_no_place_says_too_thin_of_a_pool_any_more():
    for f in ("mcp_server.py", "trade_check.py"):
        assert "too thin for this size" not in (SITE / f).read_text()
    pool_only = [m.pool_hop(pool("cantex", "USDCx", "556000", "40866", "cantex", "0.0005"))]
    assert trade_check.no_fill_note(pool_only, m.CC, "USDCX") == "no fill: its markets cannot fill this size"
    assert trade_check.no_fill_note(markets()["kora"], m.CC, "CBTC") == "no fill: its order book runs out before this size"


def _reading(t: int) -> dict:
    return {"t": t, "cc_usd": 0.1, "tokens": {"USDCX": ["USDCx", 1.0]}, "fees": json.loads(json.dumps(FEES)),
            "pools": {"USDCX": {"tradecraft": {"venue": "tradecraft", "token": "USDCx", "cc_reserve": "1000000",
                                               "token_reserve": "100000", "formula": "cp", "fee_param": "0.003",
                                               "fee": "0.003", "lp_share": "0"}}},
            "books": {"CC": {"CC/USDCx": {"venue": "temple", "symbol": "CC/USDCx", "quote": "USDCX", "quote_usd": 1.0,
                                          "fee": 0.0, "bids": [["0.0998", "500000"], ["0.0980", "500000"]],
                                          "asks": [["0.1002", "500000"], ["0.1020", "500000"]]}}},
            "other_pools": [], "not_trading": []}


def test_the_trade_check_names_the_partial_fill_and_compares_only_full_ones():
    got = trade_check._priced(_reading(1_796_000_000), m.CC, "USDCX", D(2_000_000))
    t = got["by_venue"]["temple"]
    assert t["note"] == "no fill: its order book runs out before this size"
    assert t["partial"]["amount_in"] == 1_000_000.0 and t["partial"]["after_network_fee"] == 98_900.0  # Temple: no fee
    assert got["best_venue"] == "tradecraft" and set(got["net"]) == {"tradecraft"}


def test_the_exit_ladder_says_what_a_venue_that_cannot_take_the_sale_takes():
    raw = _reading(1_796_000_000)
    tokens = [{"key": "USDCX", "symbol": "USDCx", "price_usd": 1.0}]
    with m.fees_from(FEES):
        doc = exit_cost.build(raw, tokens, raw["t"])
    cc = next(x for x in doc["tokens"] if x["key"] == "CC")
    step = next(s for s in cc["ladder"] if s["usd"] == 500_000)
    assert step["by_venue"]["temple"] is None
    assert step["partial"] == {"temple": {"filled_usd": 100_000.0, "filled_share": 0.2, "keeps": 0.989}}
    assert "partial" not in next(s for s in cc["ladder"] if s["usd"] == 1_000)


# === the self-check =================================================================================

def _snapshot():
    """The self-check's live tick (test_selfcheck) with $50K rows on CC/USDCx priced by the model from its
    pools.json: Kora's CC book (~137,800 CC of bids) cannot fill them and fills part."""
    import test_selfcheck as ts
    s = ts.snapshot()
    raw = copy.deepcopy(s["pools"])
    for p in raw["pools"]["USDCX"].values():
        p["lp_share"] = "0.9"
    hops = m.venue_hops(raw)
    routes = {v: m.Route(v, "USDCx", m.CC, "USDCX", tuple(m.venue_paths(hops[v], m.CC, "USDCX", m.MIN_MARKET_USD)))
              for v in ("cantex", "tradecraft", "kora")}
    pair = s["execution"]["pairs"][0]
    rows = m.ladder(routes, D(str(ts.CC_USD)), D(str(pair["market_mid"])))
    pair["rows"] += [r for r in rows if r["size_usd"] == 50_000]
    return s, pair


def test_the_self_check_recomputes_partial_fills_and_finds_them_consistent():
    s, pair = _snapshot()
    assert {r["side"]: list(r["partial"]) for r in pair["rows"] if r.get("partial")} == {"sell": ["kora"], "buy": ["kora"]}
    rec, con = sc.check_recompute(s), sc.check_consistency(s)
    assert not rec.findings and not con.findings
    # four more full-fill cells, Kora's two null cells (its one market cannot fill), its two partial fills
    assert rec.counts["recomputed"] == 26 + 4 + 2 + 2
    assert con.counts["partials"] == 2


def test_the_self_check_finds_a_partial_fill_that_does_not_follow():
    s, pair = _snapshot()
    sell = next(r for r in pair["rows"] if r.get("partial") and r["side"] == "sell")
    sell["partial"]["kora"]["out"] *= 1.001
    assert "recompute:execution_partial:USDCX:kora" in {f.key for f in sc.check_recompute(s).findings}
    (f,) = sc.check_consistency(s).findings
    assert f.key == "consistency:execution_partial:USDCX" and "after fees is not its output less its fee" in f.published
    # a share that is not the part over the size, a part as large as the size
    s, pair = _snapshot()
    buy = next(r for r in pair["rows"] if r.get("partial") and r["side"] == "buy")
    buy["partial"]["kora"]["filled_share"] = 0.5
    sell = next(r for r in pair["rows"] if r.get("partial") and r["side"] == "sell")
    sell["partial"]["kora"]["filled_usd"] = 50_000.0
    (f,) = sc.check_consistency(s).findings
    assert "kora's filled_share 0.500000 is not" in f.published and "is not part of the size" in f.published
    # a partial fill dropped: its venue's one market still takes part of the size (fee from the table)
    s, pair = _snapshot()
    s["execution"]["network_fee"] = FEES
    del next(r for r in pair["rows"] if r.get("partial") and r["side"] == "sell")["partial"]
    (f,) = sc.check_recompute(s).findings
    assert f.key == "recompute:execution_partial:USDCX:kora" and "none published" in f.published


def test_a_venue_that_fills_part_of_a_size_fills_no_larger_one():
    s, pair = _snapshot()
    sell50 = next(r for r in pair["rows"] if r.get("partial") and r["side"] == "sell")
    bigger = copy.deepcopy(sell50)
    bigger["size_usd"], bigger["amount_in"] = 100_000, sell50["amount_in"] * 2
    bigger["out"]["kora"], bigger.pop("partial")  # Kora "fills" $100K whole
    bigger["out"]["kora"] = 13_000.0
    pair["rows"].append(bigger)
    got = {f.key: f for f in sc.check_consistency(s).findings}
    assert "sell: kora fills part of $50,000 but all of $100,000" in got["consistency:execution_partial:USDCX"].published


def test_the_partial_recompute_is_independent_of_the_sites_pricing():
    def names(code) -> set[str]:
        return set(code.co_names) | {n for c in code.co_consts if inspect.iscode(c) for n in names(c)}
    used: set[str] = set()
    for fn in (sc.fill_sell, sc.fill_buy, sc.take, sc.needs, sc.path_most, sc._recompute_partials, sc._unit_fair,
               sc._fee_point_usd, sc._partials_consistent):
        used |= names(fn.__code__)
        assert "import " not in inspect.getsource(fn)
    assert not used & {"model", "m", "cantonvenues", "exit_cost", "venue_pages", "collect", "channel", "xpost"}


# === the home page ==================================================================================

PAGE = (SITE / "site" / "index.html").read_text()


def test_the_page_writes_the_filled_part_and_never_plots_it():
    assert re.search(r"const partOf = \(r, v\) => r && r\.out\[v\] == null && \(r\.partial \|\| \{\}\)\[v\]", PAGE)
    # what the part returns in the column's unit, then its share of the size and its cost (30 Nov 2026 redesign)
    assert "${fmt(p.out_net ?? p.out, outU)}<small><span>${sharePct(p.filled_share)} filled</span><span>· ${c}%</span></small>" in PAGE
    # the row keeps its height and the cost line never adds one: one flex line, clipped below
    assert "#fills tbody td { vertical-align: baseline; }" in PAGE and "height: 14px; -webkit-clip-path: inset(0 0 0 -24px)" in PAGE
    # the lead over a next venue that would lose over 10% is not given (alone within 10%)
    assert "alone within 10%" in PAGE and "c > NO_FILL_BP" in PAGE
    # chart labels sit on a plain y, never on a dominant-baseline keyword (WebKit does not pass it to a tspan)
    exec_chart = PAGE.split("function drawExec(", 1)[1].split("/* ---------- desk", 1)[0]
    assert "dominant-baseline=" not in exec_chart and "<tspan class=\"stop\">${stop(v)}</tspan>" in exec_chart
    # the cost curve reads execCost, which has no figure where ``out`` is null: a partial is never a point
    assert "const c = r ? execCost(pair, r, v) : null;" in PAGE
    assert "noFillWhy(pair, r, v) + partNote(r, v)" in PAGE  # the no-fill ring's hover carries it
    # its width is 0 to the table: it wraps inside the column the full fills size
    assert "#fills .part { display: block; width: 0; min-width: 100%;" in PAGE
    for text in ("Where a venue cannot fill a size, its cell says", "The rest is not filled"):
        assert text in PAGE and "—" not in PAGE
