"""Kora quotes gold and CBTC in trUSD since 16 Dec 2026 (in USDCx until 14 Dec): $9M of its $9.1M a day on
29 Dec was in no price, depth or comparison of ours. A trUSD book now counts, trUSD worth what Kora's own
trUSD/USDCx book says, and a trade against USDCx is an order on each of the two books."""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import collect  # noqa: E402
import model as m  # noqa: E402
import selfcheck as sc  # noqa: E402
import xfigures  # noqa: E402
from cantonvenues.core.models import Market, OrderBook  # noqa: E402
from test_accuracy_batch1 import TEMPLE_CC_MID, _book, _tick, _Venue  # noqa: E402

D = Decimal
VOLUME = {"CBTC-trUSD": "3000000", "eXAU-trUSD": "5950000", "CC-USDCx": "50000", "trUSD-USDCx": "80000"}
FEE = D("0.00025")


def _books(trusd: str = "0.9990", size: str = "3000", **more) -> dict:
    return {"CBTC-trUSD": _book("CBTC-trUSD", "83800", "0.02", "4"),
            "eXAU-trUSD": _book("eXAU-trUSD", "3560", "0.5", "0.4"),
            "CC-USDCx": _book("CC-USDCx", TEMPLE_CC_MID, "20000", "0.00001"),
            "trUSD-USDCx": _book("trUSD-USDCx", trusd, size, "0.0001"), **more}


def _kora(books: dict | None = None, volume: dict | None = None, fail: dict | None = None) -> _Venue:
    books, fail = _books() if books is None else books, fail or {}

    def book(s, *_):
        if s in fail:
            raise RuntimeError(fail[s])
        return books[s]
    listed = [*books, *(s for s in fail if s not in books)]
    # trUSD's own book is listed last: it has to be read first all the same
    markets = [Market(s, *s.split("-"), True, D("0.01"), D("0.0001"), D("0.0001"), D(10), D(1), 0) for s in listed]
    vols = {s: {"usd": D(v), "stale": False, "as_of": None} for s, v in (volume or VOLUME).items()}
    vols |= {s: {"usd": D(0), "stale": False, "as_of": None} for s in listed if s not in vols}
    return _Venue(markets=markets, taker_fees={s: FEE for s in listed}, order_book=book, volumes_usd=vols)


@pytest.fixture(scope="module")
def out(tmp_path_factory):
    with pytest.MonkeyPatch.context() as mp:
        return _tick(tmp_path_factory.mktemp("trusd"), mp, optional={"kora": _kora()})


def _token(out: dict, key: str) -> dict:
    return next(t for t in out["tokens"]["tokens"] if t["key"] == key)


def _pair(out: dict, key: str) -> dict:
    return next(p for p in out["execution"]["pairs"] if p["key"] == key)


def _row(pair: dict, side: str, size: int) -> dict:
    return next(r for r in pair["rows"] if r["side"] == side and r["size_usd"] == size)


def _walk(levels, amount: D, buying: bool) -> D:
    """A market order on one book by hand, Kora's fee off what comes out."""
    got = D(0)
    for lv in levels:
        take = min(amount, lv.size * (lv.price if buying else 1))
        got += take / lv.price if buying else take * lv.price
        amount -= take
    assert amount <= D("1e-20")
    return got * (1 - FEE)


def test_a_trusd_book_is_a_market_at_the_price_of_trusds_own_book(out):
    kora = _token(out, "CBTC")["venues"]["kora"]
    assert kora["market"] == "CBTC-trUSD" and kora["price_usd"] == pytest.approx(83800 * 0.9990)  # not 83,800
    gold = _token(out, "EXAU")
    assert gold["venues"]["kora"]["price_usd"] == pytest.approx(3560 * 0.9990) and gold["volume_24h_usd"] == 5_950_000
    assert "kora" in gold["venues_trading"]
    b = out["pools"]["books"]["CBTC"]["CBTC-trUSD"]
    assert b["quote"] == "TRUSD" and b["quote_usd"] == pytest.approx(0.9990) and "counts_as" not in b


def test_a_trade_against_usdcx_walks_both_of_koras_books(out):
    pair, books = _pair(out, "CBTC:USD"), _books()
    assert pair["books"]["kora"] == {"market": "CBTC-trUSD", "fee": 0.00025}
    sell, buy = _row(pair, "sell", 10_000), _row(pair, "buy", 10_000)
    assert sell["via"]["kora"] == buy["via"]["kora"] == "TRUSD" and sell["swaps"]["kora"] == 2
    by_hand = _walk(books["trUSD-USDCx"].bids, _walk(books["CBTC-trUSD"].bids, D(str(sell["amount_in"])), False), False)
    assert sell["out"]["kora"] == pytest.approx(float(by_hand), rel=1e-9)
    by_hand = _walk(books["CBTC-trUSD"].asks, _walk(books["trUSD-USDCx"].asks, D(10_000), True), True)
    assert buy["out"]["kora"] == pytest.approx(float(by_hand), rel=1e-9)
    # $250K is past what trUSD's own book holds a side ($180K), whatever rests on the other
    assert _row(pair, "sell", 250_000)["out"]["kora"] is None


def test_the_exit_table_and_the_routes_from_the_published_files_say_the_same(out):
    row = next(t for t in out["exit"]["tokens"] if t["key"] == "EXAU")
    assert "kora" in row["venues"] and row["capacity_usd"]["1pct"]["by_venue"]["kora"] > 50_000
    got, path, _ = m.venue_quotes(out["pools"], "EXAU", "USDCX", D(3), D(1))["kora"]
    books = _books()
    assert float(got) == pytest.approx(float(_walk(books["trUSD-USDCx"].bids, _walk(books["eXAU-trUSD"].bids, D(3), False), False)))
    assert m.via(path) == "TRUSD" and m.settles_in(path, "EXAU", "USDCX") is None  # it does pay USDCx


def test_nothing_of_koras_is_called_unread_and_the_self_check_agrees(out):
    assert not [x for x in out["summary"]["not_read"] if x["venue"] == "kora"]
    snap = {k: out[k] for k in ("summary", "tokens", "execution", "pools", "exit", "venues", "premium") if k in out}
    for check in (sc._execution_coverage, sc._tables_coverage):
        r = sc.Result()
        check(snap, r)
        assert not [f for f in r.findings if "kora" in str(f).lower()], r.findings
    r = sc.check_recompute(snap)
    assert not [f for f in r.findings if "kora" in str(f).lower()], r.findings


def test_the_self_check_misses_kora_on_a_pair_it_has_a_trusd_book_for(out):
    pairs = [{**p, "venues": [v for v in p["venues"] if v != "kora"]} if p["key"] == "CBTC:USD" else p
             for p in out["execution"]["pairs"]]
    r = sc.Result()
    sc._execution_coverage({**{k: out[k] for k in ("summary", "pools")}, "execution": {**out["execution"], "pairs": pairs}}, r)
    assert "coverage:execution:CBTC:USD:kora" in str(r.findings)


@pytest.mark.parametrize("case", ["fails", "one side", "under $1K"])
def test_without_trusds_own_market_its_books_are_left_out_and_named(tmp_path, monkeypatch, case):
    books = _books()
    full = books["trUSD-USDCx"]
    if case == "one side":
        books["trUSD-USDCx"] = OrderBook("trUSD-USDCx", full.timestamp, full.bids, ())
    if case == "under $1K":
        books["trUSD-USDCx"] = _book("trUSD-USDCx", "0.9990", "5", "0.0001")
    kora = _kora(books, fail={"trUSD-USDCx": "HTTP 502"} if case == "fails" else None)
    out = _tick(tmp_path, monkeypatch, optional={"kora": kora})
    assert "kora" not in _token(out, "CBTC")["venues"] and "kora" not in _pair(out, "CBTC:USD")["venues"]
    assert "kora" in _pair(out, "USDCX")["venues"]  # its CC book is as good as before
    named = {s for x in out["summary"]["not_read"] if x["venue"] == "kora" for s in x.get("markets") or ()}
    assert {"CBTC-trUSD", "eXAU-trUSD"} <= named


def test_trusd_off_a_dollar_is_priced_as_it_trades(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch, optional={"kora": _kora(_books("0.9000"))})
    assert _token(out, "CBTC")["venues"]["kora"]["price_usd"] == pytest.approx(83800 * 0.9)
    assert _row(_pair(out, "CBTC:USD"), "sell", 1_000)["best"] == "temple"


def test_a_trusd_book_weighs_no_more_than_trusds_own(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch, optional={"kora": _kora(_books(size="100"))})
    way = _token(out, "TRUSD")["venues"]["kora"]["depth_1pct_usd"]
    gold = _token(out, "EXAU")["venues"]["kora"]
    assert way == pytest.approx(12_000, rel=0.01) and gold["depth_1pct_usd"] == way


def test_a_market_kora_has_not_opened_is_no_failed_read(tmp_path, monkeypatch):
    kora = _kora(fail={"cSOL-trUSD": 'HTTP 503: {"code":"ENGINE_UNAVAILABLE","error":"order book is not available"}'})
    out = _tick(tmp_path, monkeypatch, optional={"kora": kora})
    assert not [x for x in out["summary"]["not_read"] if x["venue"] == "kora"]


def test_two_dollar_books_of_one_token_are_one_quote_and_the_deeper_cc_book_counts(tmp_path, monkeypatch):
    books = _books(**{"CBTC-USDC": _book("CBTC-USDC", "83700", "0.01", "4"),
                      "CC-USDC": _book("CC-USDC", TEMPLE_CC_MID, "50000", "0.00001")})
    out = _tick(tmp_path, monkeypatch, optional={"kora": _kora(books, {**VOLUME, "CBTC-USDC": "1000", "CC-USDC": "700"})})
    kora = _token(out, "CBTC")["venues"]["kora"]
    assert kora["market"] == "CBTC-trUSD" and kora["books"] == 2
    assert 83700 < kora["price_usd"] < 83800 * 0.9990
    assert {"CBTC-trUSD", "CBTC-USDC"} <= set(out["pools"]["books"]["CBTC"])
    assert out["pools"]["books"]["CBTC"]["CBTC-USDC"]["counts_as"] == "USDCX"
    assert _pair(out, "USDCX")["books"]["kora"]["market"] == "CC-USDC"
    left = [x for x in out["summary"]["not_read"] if x["venue"] == "kora"]
    assert [x["markets"] for x in left] == [["CC-USDCx"]]  # the thinner CC book trades and is in no figure: said


def test_the_x_figures_walk_both_books_too(out):
    books = xfigures._dollar_books(out["pools"], "CBTC")
    assert set(books) == {"temple", "kora"} and books["kora"]["on"]["symbol"] == "trUSD-USDCx" and "on" not in books["temple"]
    pair, price = _pair(out, "CBTC:USD"), _token(out, "CBTC")["price_usd"]
    usdcx = out["pools"]["books"]["TRUSD"]["trUSD-USDCx"]["quote_usd"]
    sell, buy = _row(pair, "sell", 10_000), _row(pair, "buy", 10_000)
    assert xfigures._sold(books["kora"], sell["amount_in"]) == pytest.approx(sell["out"]["kora"] * usdcx, rel=1e-6)
    assert xfigures._bought(books["kora"], 10_000) == pytest.approx(buy["out"]["kora"], rel=1e-6)
    row = next(t for t in out["exit"]["tokens"] if t["key"] == "CBTC")["capacity_usd"]["1pct"]["by_venue"]
    for v in ("temple", "kora"):
        assert xfigures._sells_within(books[v], price) == pytest.approx(row[v], rel=0.03, abs=3_000)
    assert xfigures._sold(books["kora"], 1_000) is None  # more than the book holds


def test_the_method_step_is_recorded_for_the_tokens_it_moves():
    step = next(s for s in collect.STEPS if s["id"] == "kora-trusd-books")
    assert step["keys"] == ["CBTC", "EXAU"] and step["premium"] is True and "drops_keys" not in step


def test_a_quote_is_named_by_its_market():
    assert [m.quote_key(s) for s in ("CBTC-trUSD", "trUSD-USDCx", "CC/USDC", "CC-USDCX")] == ["TRUSD", "USDCX", "USDC", "USDCX"]
