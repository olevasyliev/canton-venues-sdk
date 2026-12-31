"""Temple moved every pair from USDCx to USDC on 29 Dec 2026, about 13:20 UTC.

Its USDCx books answered "Symbol not supported" from then on while its USDC/USDCx book still answered, so
Temple passed for read with none of its markets in any price. USDC (issued on Canton by Circle) and USDCx
(backed by USDC on Ethereum) are two tokens of one dollar: a USDC book is a market in USDC and, while USDC
trades within 1% of USDCx, the venue's market in USDCx for every comparison."""

from __future__ import annotations

import json
import sys
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import channel  # noqa: E402
import collect  # noqa: E402
import exit_cost  # noqa: E402
import model as m  # noqa: E402
import selfcheck as sc  # noqa: E402
import venue_overview as vo  # noqa: E402
import watchdog as wd  # noqa: E402
import xfigures  # noqa: E402
from test_accuracy_batch1 import TEMPLE_CC_MID, _book, _tick, _Venue  # noqa: E402

D = Decimal
VOLUME = {"CC": "4000000", "CBTC": "1000000", "BETH": "2900000"}


def _temple(quote: str = "USDC", usdc: tuple[str, str] | None = ("1", "5000"), volume: dict | None = None):
    """Temple with its books in ``quote``, the other dollar's markets listed and closed, and its
    USDC/USDCx book at (mid, size a level)."""
    books = {f"CC/{quote}": _book(f"CC/{quote}", TEMPLE_CC_MID, "50000", "0.00001"),
             f"CBTC/{quote}": _book(f"CBTC/{quote}", "83700", "0.5", "1"),
             f"BETH/{quote}": _book(f"BETH/{quote}", "2230", "2", "0.5")}
    if usdc:
        books["USDC/USDCx"] = _book("USDC/USDCx", usdc[0], usdc[1], "0.0001")
    other = "USDCx" if quote == "USDC" else "USDC"
    listed = [*books, *(f"{b}/{other}" for b in VOLUME)]

    def book(s, *_):
        if s not in books:
            raise RuntimeError('HTTP 404: {"error": {"message": "Symbol not supported"}}')
        return books[s]
    volume = volume or {f"{b}/{quote}": v for b, v in VOLUME.items()}
    return _Venue(tickers=[SimpleNamespace(symbol=s) for s in listed], order_book=book,
                  settled_volume={"markets": [{"symbol": s, "quote_volume": v} for s, v in volume.items()],
                                  "total_volume_usd": str(sum(map(float, volume.values())))})


@pytest.fixture(scope="module")
def ticks(tmp_path_factory):
    with pytest.MonkeyPatch.context() as mp:
        return {q: _tick(tmp_path_factory.mktemp(q), mp, optional={"temple": _temple(q)}) for q in ("USDC", "USDCx")}


def test_the_same_books_in_usdc_give_the_figures_they_gave_in_usdcx(ticks):
    now, before = ticks["USDC"], ticks["USDCx"]
    assert now["summary"]["cc_usd"] == before["summary"]["cc_usd"]
    assert now["summary"]["cc_depth_1pct_usd"] == before["summary"]["cc_depth_1pct_usd"]
    for k in ("price_usd", "liquidity_usd"):
        assert {t["key"]: t[k] for t in now["tokens"]["tokens"]} == {t["key"]: t[k] for t in before["tokens"]["tokens"]}
    pairs = [{p["key"]: [(r["side"], r["size_usd"], r["out"], r["best"]) for r in p["rows"]]
              for p in t["execution"]["pairs"]} for t in (now, before)]
    assert pairs[0] == pairs[1] and "USDCX" in pairs[0]
    rows = [{x["key"]: (x["venues"], x["capacity_usd"]) for x in t["exit"]["tokens"] if x["key"] != "USDC"} for t in (now, before)]
    assert rows[0] == rows[1]
    # USDCx apart: in this fixture all its volume was Temple's CC market, which is USDC's now, and a token
    # under $1K a day shows no peg
    gaps = [{a["key"]: a.get("premium") for a in t["premium"]["assets"] if a["key"] != "USDCX"} for t in (now, before)]
    assert gaps[0] == gaps[1]


def test_the_data_names_usdc_and_what_it_counts_as(ticks):
    books = ticks["USDC"]["pools"]["books"]
    assert books["CC"]["CC/USDC"]["quote"] == "USDC" and books["CC"]["CC/USDC"]["counts_as"] == "USDCX"
    assert books["CBTC"]["CBTC/USDC"]["quote"] == "USDC"
    assert books["USDC"]["USDC/USDCx"]["quote"] == "USDCX" and "counts_as" not in books["USDC"]["USDC/USDCx"]
    assert all("counts_as" not in b for vs in ticks["USDCx"]["pools"]["books"].values() for b in vs.values())
    pair = next(p for p in ticks["USDC"]["execution"]["pairs"] if p["key"] == "USDCX")
    assert pair["books"]["temple"]["market"] == "CC/USDC"


def test_closed_markets_are_no_error_and_no_unread_market(tmp_path, monkeypatch):
    # for a day the 24h volume holds the closed USDCx names, most of the money still in them
    volume = {"CC/USDCx": "2800000", "CC/USDC": "13448", "CBTC/USDCx": "6300000", "CBTC/USDC": "6714", "BETH/USDC": "9957"}
    out = _tick(tmp_path, monkeypatch, optional={"temple": _temple(volume=volume)})
    s = out["summary"]
    assert s["temple_priced"] is True and "temple_unread" not in s and not s.get("temple_error")
    tokens = {t["key"]: t for t in out["tokens"]["tokens"]}
    # both names of a pair are one token's volume: Cantex's 500,000 CC side of its CBTC pool beside them
    assert tokens["CBTC"]["volume_24h_usd"] == pytest.approx(6_306_714 + 500_000 * s["cc_usd"], rel=1e-6)
    assert s["cc_24h"]["venues"]["temple"] == pytest.approx(2_813_448)


def test_a_market_unread_in_both_dollars_is_still_told(tmp_path, monkeypatch):
    volume = {"CC/USDC": "13448", "cSOL/USDC": "8077", "CBTC/eXAU": "7.25"}
    s = _tick(tmp_path, monkeypatch, optional={"temple": _temple(volume=volume)})["summary"]
    assert s["temple_unread"] == {"CBTC/eXAU": None, "cSOL/USDC": 8077.0}


def test_usdcs_own_book_alone_is_not_temple_read(tmp_path, monkeypatch):
    # what happened from 13:23 UTC: every pair closed, USDC/USDCx still answering
    temple = _temple("USDCx")
    keep = temple.reads["order_book"]

    def only_usdc(s, *_):
        if s != "USDC/USDCx":
            raise RuntimeError("Symbol not supported")
        return keep(s)
    temple.reads["order_book"] = only_usdc
    s = _tick(tmp_path, monkeypatch, optional={"temple": temple})["summary"]
    assert s["temple_priced"] is False and "temple_unread" not in s
    got = wd.troubles({**s, "t": time.time()}, time.time(), False)
    assert "order books are not read" in got["temple_book"][1]
    assert not [k for k in got if k.startswith("unread")]


def test_temple_is_asked_for_the_closed_books_only_where_the_usdc_one_is_missing(tmp_path, monkeypatch):
    # it lists 19 dollar markets and refuses a burst of that many ("rate limit exceeded", read 29 Dec 2026)
    for quote, asked_for in (("USDC", 4), ("USDCx", 7)):
        temple, asked = _temple(quote), []
        keep = temple.reads["order_book"]
        temple.reads["order_book"] = lambda s, *_, keep=keep, asked=asked: (asked.append(s), keep(s))[1]
        s = _tick(tmp_path / quote, monkeypatch, optional={"temple": temple})["summary"]
        assert len(asked) == asked_for and s["temple_priced"] is True, asked


def test_a_book_refused_for_too_many_requests_is_asked_again_after_a_wait(tmp_path, monkeypatch):
    temple, seen, waits = _temple(), [], []
    keep = temple.reads["order_book"]

    def busy(s, *_):
        seen.append(s)
        if s == "CC/USDC" and seen.count(s) == 1:
            raise RuntimeError("HTTP 429: rate limit exceeded")
        return keep(s)
    temple.reads["order_book"] = busy
    monkeypatch.setattr(collect, "TEMPLE_WAIT_S", 0.01)
    monkeypatch.setattr(collect.temple_routes, "WAIT_S", 0.01)  # the same wait since the books are read by two routes
    sleep = collect.asyncio.sleep

    async def wait(s, *a):
        waits.append(s)
        await sleep(s, *a)
    monkeypatch.setattr(collect.asyncio, "sleep", wait)
    s = _tick(tmp_path, monkeypatch, optional={"temple": temple})["summary"]
    assert seen.count("CC/USDC") == 2 and 0.01 in waits and not s.get("temple_error")


def test_without_its_own_book_usdc_is_checked_at_coingecko(tmp_path, monkeypatch):
    now = int(time.time())
    for usd, counts in ((0.9997, True), (0.95, False)):
        out = _tick(tmp_path / str(usd), monkeypatch, optional={"temple": _temple(usdc=None)},
                    gecko={"usd-coin": {"usd": usd, "last_updated_at": now}})
        book = out["pools"]["books"]["CBTC"]["CBTC/USDC"]
        assert ("counts_as" in book) is counts and book["quote_usd"] == pytest.approx(1.0 if counts else 0.95)


@pytest.mark.parametrize("size,par", [("5000", False), ("1", True)])
def test_off_its_peg_usdc_counts_as_itself_unless_the_book_is_too_thin_to_say(tmp_path, monkeypatch, size, par):
    out = _tick(tmp_path, monkeypatch, optional={"temple": _temple(usdc=("0.97", size))})
    cc = next(p for p in out["execution"]["pairs"] if p["key"] == "USDCX") if par else None
    cbtc = next(t for t in out["tokens"]["tokens"] if t["key"] == "CBTC")["venues"]["temple"]["price_usd"]
    if par:  # 120 levels of one dollar each say nothing about a dollar
        assert "temple" in cc["venues"] and cbtc == pytest.approx(83700, rel=1e-4)
        return
    assert cbtc == pytest.approx(83700 * 0.97, rel=1e-4)  # worth what USDC is worth there
    assert all("counts_as" not in b for vs in out["pools"]["books"].values() for b in vs.values())
    assert not any("temple" in p["venues"] for p in out["execution"]["pairs"] if p["key"] == "USDCX")
    assert out["summary"]["cc_usd"] > float(TEMPLE_CC_MID) * 1.005  # the pool's own price, Temple's book left out


def test_no_route_turns_usdc_into_usdcx_through_one_book(ticks):
    raw = ticks["USDC"]["pools"]
    hops = m.venue_hops(raw)["temple"]
    paths = m.venue_paths(hops, "USDC", "USDCX")
    assert [[h.market for h in p] for p in paths] == [["USDC/USDCx"]]
    # its own book: 60 levels of 5,000, so 1,000,000 cannot be turned whole however deep CC/USDC is
    assert m.venue_quotes(raw, "USDC", "USDCX", D(1_000_000), D(1))["temple"][0] == 0


@pytest.fixture
def mcp(ticks, monkeypatch):
    pytest.importorskip("mcp")
    import mcp_server
    monkeypatch.setattr(mcp_server, "load", lambda name: ticks["USDC"][name])
    return mcp_server


def test_a_quote_says_when_temple_pays_usdc(mcp):
    for sell, buy in (("CC", "USDCx"), ("USDCx", "CC")):
        t = mcp.quote(sell, buy, amount_usd=1000)["by_venue"]["temple"]
        assert t["markets"] == ["CC/USDC"] and t["swaps"] == 1 and t["settles_in"] == "USDC"
    q = mcp.quote("CC", "USDC", amount_usd=1000)  # asked for USDC itself: its own market, nothing to say
    assert q["best_venue"] == "temple" and "settles_in" not in q["by_venue"]["temple"]
    t = mcp.quote("CC", "CBTC", amount_usd=1000)["by_venue"]["temple"]
    assert t["via"] == "USDC" and t["markets"] == ["CC/USDC", "CBTC/USDC"] and "settles_in" not in t
    assert "settles_in" not in mcp.quote("CC", "USDCx", amount_usd=1000)["by_venue"]["cantex"]


def test_the_exit_table_names_usdc_and_has_no_row_for_it(ticks):
    rows = {x["key"]: x for x in ticks["USDC"]["exit"]["tokens"]}
    assert "USDC" not in rows and "USDCX" not in rows
    assert rows["CBTC"]["settles_in"] == {"temple": "USDC"} and rows["CC"]["settles_in"] == {"temple": "USDC"}
    assert not any("settles_in" in x for x in ticks["USDCx"]["exit"]["tokens"])


def test_the_self_check_recomputes_a_usdc_tick_and_finds_nothing(ticks):
    for t in ticks.values():
        r = sc.check_recompute(t)
        assert not [f for f in r.findings], [f.key for f in r.findings]
        assert not [f.key for f in sc.check_coverage(t).findings if f.key.startswith(("coverage:execution", "coverage:exit"))]
    # as much is recomputed as before the move, not skipped
    n = [sc.check_recompute(ticks[q]).counts.get("recomputed") for q in ("USDC", "USDCx")]
    assert n[0] >= n[1] - len(exit_cost.LADDER_USD) > 0  # the USDC row's own ladder is gone


def test_the_worst_record_is_repaired_once(tmp_path):
    p = tmp_path / "exit_worst.json"
    false, later = {"best": 0.4037, "venue": None, "t": 1798553970}, {"best": 0.41, "venue": None, "t": 1799000000}
    cc = {"best": 0.9, "venue": "temple", "t": 1798553970}
    p.write_text(json.dumps({"since": 1, "tokens": {"SBC": {"50000": false}, "CC": {"50000": cc}}}))
    w = exit_cost.WorstRecord(p)
    assert w.data["tokens"] == {"SBC": {"50000": exit_cost.REPAIR["tokens"]["SBC"]["50000"]}, "CC": {"50000": cc}}
    w.data["tokens"]["SBC"]["50000"] = later  # a real one afterwards stays, whatever restarts
    p.write_text(json.dumps(w.data))
    assert exit_cost.WorstRecord(p).data["tokens"]["SBC"]["50000"] == later


def test_many_unread_markets_are_one_line():
    now = time.time()
    s = {"t": now, "status": "ok", "temple_unread": {f"T{i}/USDZ": 1000.0 for i in range(16)}}
    got = {k: v for k, v in wd.troubles(s, now, False).items() if k.startswith("unread")}
    assert list(got) == ["unread"] and "16 of Temple's markets" in got["unread"][1]
    few = wd.troubles({**s, "temple_unread": {"A/USDZ": 5.0}}, now, False)
    assert "unread:A/USDZ" in few and "unread" not in few


def test_an_hour_of_the_gap_does_not_count_as_one_with_temple_read(monkeypatch):
    monkeypatch.setattr(channel.repairs, "STILL", {})  # Rocky's books stood still in these hours too: another test
    t0 = channel.TEMPLE_UNREAD[0]
    both, alone = {"USDCX": ["cantex", "temple"]}, {"USDCX": ["cantex"]}

    def hour(t, venues, best):
        return {"t": t, "venues": venues, "read": ["cantex", "temple"],
                "rows": [["USDCX", "sell", s, best, 1.0, best, 1.0] for s in channel.EXEC_SIZES]}
    hours = [hour(t0 - 3600 * k, both, "temple") for k in range(40, 0, -1)] + [hour(t0 + 1800, alone, "cantex")]
    st = channel.execution_stats(hours)
    assert st["hours"] == (40, 41)
    assert all(dict(ranked) == {"temple": 100.0} for _, ranked, _ in st["rows"])


def test_a_moved_pair_is_one_market_for_charts_and_figures():
    assert m.moved_to("CC/USDCx", {"CC/USDC", "CBTC/USDC"}) == "CC/USDC"
    assert m.moved_to("CC/USDCx", {"CBTC/USDC"}) is None and m.moved_to("CBTC/eXAU", {"CBTC/USDC"}) is None
    assert m.moved_to("USDC/USDCx", {"CC/USDC", "USDC/USDCx"}) is None
    rows = [{"parts": {"CC/USDCx": 5.0, "CBTC/eXAU": 1.0}}, {"parts": {"CC/USDCx": 2.0, "CC/USDC": 3.0, "USDC/USDCx": 4.0}}, {}]
    got = vo.one_dollar(rows)
    assert got[0]["parts"] == {"CC/USDC": 5.0, "CBTC/eXAU": 1.0} and got[0]["moved"]
    assert got[1]["parts"] == {"CC/USDC": 5.0, "USDC/USDCx": 4.0}
    same = [{"parts": {"CBTC/USDCx": 1.0, "CBTC/USDC.B": 2.0}}]  # Rocky's two books stay two
    assert vo.one_dollar(same) == [{"parts": {"CBTC/USDCx": 1.0, "CBTC/USDC.B": 2.0}}]
    assert xfigures._dollar("CC/USDC") == "CC/USDCx" == xfigures._dollar("CC/USDCx")
    assert xfigures._dollar("USDC/USDCx") == "USDC/USDCx" and xfigures._dollar("CBTC/eXAU") == "CBTC/eXAU"


def test_a_closed_pair_says_once_where_it_trades_now():
    row = vo._unread_row("CC/USDCx", {"sym": {"CC": "CC", "USDCX": "USDCx", "USDC": "USDC"}}, {}, 2_800_000.0, now="CC/USDC")
    assert row.count("closed, now CC/USDC") == 1 and row.count(">closed<") == 3 and "not read" not in row
