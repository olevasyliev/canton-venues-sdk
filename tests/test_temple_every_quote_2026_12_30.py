"""Temple's books quoted in another token than its dollar: cSOL/SBC, open since 8 Dec 2026, and CBTC/eXAU.

They were in no figure and in no list of what we do not read: books were read in dollars only, and the alarm for
unread markets took its list from Temple's settled-volume report, which holds the dollar markets only. A book now
counts whatever it is quoted in, worth Temple's own dollar book of that token, and the list of markets comes from
Temple's public tickers. All figures here are made up."""

from __future__ import annotations

import sys
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import collect  # noqa: E402
import crosscheck as cx  # noqa: E402
import model as m  # noqa: E402
import selfcheck as sc  # noqa: E402
import watchdog as wd  # noqa: E402
import weekly as wk  # noqa: E402
from cantonvenues.core.models import Market  # noqa: E402
from test_accuracy_batch1 import TEMPLE_CC_MID, _book, _tick, _Venue  # noqa: E402

D = Decimal
REPORT = {"CC/USDC": "4000000", "cSOL/USDC": "900000", "SBC/USDC": "50000", "eXAU/USDC": "600000"}
LISTED = {**REPORT, "cSOL/SBC": "870000", "CBTC/eXAU": "2", "CC/USDA": "0"}
LAST = {"SBC/USDC": "0.999", "eXAU/USDC": "3550", "cSOL/SBC": "60", "CBTC/eXAU": "23"}


def _temple(sbc: str = "0.9990", sbc_size: str = "100000", fail: dict | None = None, listed: dict | None = LISTED, **more):
    books = {"cSOL/SBC": _book("cSOL/SBC", "60.06", "1500", "0.01"),  # listed first: it needs SBC's own book read
             "CC/USDC": _book("CC/USDC", TEMPLE_CC_MID, "50000", "0.00001"),
             "cSOL/USDC": _book("cSOL/USDC", "60", "200", "0.05"),
             "SBC/USDC": _book("SBC/USDC", sbc, sbc_size, "0.0001"),
             "eXAU/USDC": _book("eXAU/USDC", "3550", "5", "0.5"),
             "CBTC/eXAU": _book("CBTC/eXAU", "23.5", "0.05", "0.01"),
             "USDC/USDCx": _book("USDC/USDCx", "1", "5000", "0.0001"), **more}
    fail, asked = fail or {}, []

    def book(s, *_):
        asked.append(s)
        if s in fail or s not in books:
            raise RuntimeError(fail.get(s, "Symbol not supported"))
        return books[s]
    reads = {"tickers": [SimpleNamespace(symbol=s) for s in (*books, "CC/USDA")], "order_book": book,
             "settled_volume": {"markets": [{"symbol": s, "quote_volume": v} for s, v in REPORT.items()],
                                "total_volume_usd": str(sum(map(float, REPORT.values())))}}
    if listed is not None:
        reads["listed_volumes"] = {s: (D(v), D(LAST[s]) if s in LAST else None) for s, v in listed.items()}
    else:
        def down(*_):
            raise RuntimeError("HTTP 502")
        reads["listed_volumes"] = down
    v = _Venue(**reads)
    v.asked = asked
    return v


def _kora():
    """A thin cSOL book on a second venue, so that the pair is compared at all."""
    books = {"cSOL-USDCx": _book("cSOL-USDCx", "60.2", "1", "0.1")}
    markets = [Market(s, *s.split("-"), True, D("0.01"), D("0.0001"), D("0.0001"), D(10), D(1), 0) for s in books]
    return _Venue(markets=markets, taker_fees={s: D("0.00025") for s in books}, order_book=lambda s, *_: books[s],
                  volumes_usd={s: {"usd": D(5000), "stale": False, "as_of": None} for s in books})


@pytest.fixture(scope="module")
def www(tmp_path_factory):
    return tmp_path_factory.mktemp("every")


@pytest.fixture(scope="module")
def out(www):
    with pytest.MonkeyPatch.context() as mp:
        return _tick(www, mp, optional={"temple": _temple(), "kora": _kora()})


def _token(out: dict, key: str) -> dict:
    return next(t for t in out["tokens"]["tokens"] if t["key"] == key)


def _row(out: dict, vid: str = "temple") -> dict:
    return next(x for x in out["venues"]["venues"] if x["id"] == vid)


def test_the_second_csol_book_is_in_its_price_depth_and_venue_figures(out):
    books = {b["symbol"]: b for b in out["pools"]["books"]["CSOL"].values() if b["venue"] == "temple"}
    assert set(books) == {"cSOL/USDC", "cSOL/SBC"}
    b = books["cSOL/SBC"]  # quoted in SBC, which counts as no other dollar, at SBC's own price
    assert b["quote"] == "SBC" and "counts_as" not in b and float(b["quote_usd"]) == pytest.approx(0.999, rel=1e-6)
    one = m.book_depth_usd(*(tuple(map(lambda lv: SimpleNamespace(price=D(str(lv[0])), size=D(str(lv[1]))), books["cSOL/USDC"][s]))
                             for s in ("bids", "asks")), D(60), D(1))
    at = _token(out, "CSOL")["venues"]["temple"]
    assert at["books"] == 2 and at["depth_1pct_usd"] > 5 * float(one)  # the deep book was missing
    assert at["price_usd"] == pytest.approx(60, rel=2e-3)


def test_a_book_in_another_token_weighs_no_more_than_the_way_to_a_dollar(tmp_path, monkeypatch):
    thin = _tick(tmp_path, monkeypatch, optional={"temple": _temple(sbc_size="2000")})
    way = _token(thin, "SBC")["venues"]["temple"]["depth_1pct_usd"]
    csol = _token(thin, "CSOL")["venues"]["temple"]
    alone = _tick(tmp_path / "b", monkeypatch, optional={"temple": _temple(fail={"cSOL/SBC": "Symbol not supported"})})
    assert csol["depth_1pct_usd"] == pytest.approx(
        _token(alone, "CSOL")["venues"]["temple"]["depth_1pct_usd"] + way, rel=1e-3)


def test_a_large_csol_trade_goes_through_sbc_as_two_orders(out):
    p = next(x for x in out["execution"]["pairs"] if x["key"] == "CSOL:USD")
    row = next(r for r in p["rows"] if r["side"] == "sell" and r["size_usd"] == 50000)
    assert row["out"]["temple"] and row["via"]["temple"] == "SBC"
    # two fees of 2.5 bp and SBC's own mid: under the 60 USDC of a cSOL, above what the thin USDC book pays
    assert 0.98 * 50000 < row["out"]["temple"] < 50000 * (1 - 0.0005) and row["best"] == "temple"


def test_the_volume_its_report_leaves_out_is_counted_and_said(out):
    row = _row(out)
    beyond = 870000 * 0.999 + 2 * 3550
    assert row["volume_24h_usd"] == pytest.approx(sum(map(float, REPORT.values())) + beyond, abs=0.05)
    assert row["volume_24h_usd"] == pytest.approx(sum(row["markets_24h_usd"].values()), abs=0.05)
    assert row["volume_from_tickers"] == ["CBTC/eXAU", "cSOL/SBC"] and "public tickers" in row["note"]
    assert "volume_scope" not in row and not row.get("volume_partial")
    assert _token(out, "CSOL")["volume_24h_usd"] == pytest.approx(900000 + 870000 * 0.999 + 5000, rel=1e-6)
    assert not out["summary"].get("temple_unread")
    assert not any("Temple" in n["text"] for n in out["venues"]["not_read"])


def test_the_self_check_recomputes_the_tick_and_finds_nothing(out, www):
    res = sc.run_checks(sc.load(www / "www" / "api" / "v1", www / "www", sleep=lambda s: None))
    found = [f"{f.key}: {f.published} / {f.expected}" for r in res.values() for f in r.findings]
    assert not [x for x in found if not x.startswith("coverage:")], found  # no page or card is drawn in this tick


def test_a_second_book_that_fails_is_named_beside_the_figures(tmp_path, monkeypatch):
    monkeypatch.setattr(collect, "TEMPLE_WAIT_S", 0)
    got = _tick(tmp_path, monkeypatch, optional={"temple": _temple(fail={"cSOL/SBC": "HTTP 502"})})
    said = [n["text"] for n in got["venues"]["not_read"] if "Temple" in n["text"]]
    assert len(said) == 1 and "cSOL/SBC" in said[0] and "no usable prices" in said[0]
    assert _row(got)["volume_24h_usd"] == pytest.approx(5550000 + 870000 * 0.999 + 7100, abs=0.05)  # volume all the same


def test_a_market_with_no_way_to_a_dollar_is_named_with_the_right_reason(tmp_path, monkeypatch):
    # no dollar book of the quote token: never asked for, so "not read by us", not "gave no usable prices"
    listed = {**LISTED, "BETH/WILD": "70"}
    temple = _temple(listed=listed, **{"BETH/WILD": _book("BETH/WILD", "7", "5", "0.01")})
    got = _tick(tmp_path, monkeypatch, optional={"temple": temple})
    assert "BETH/WILD" not in temple.asked
    said = " ".join(n["text"] for n in got["venues"]["not_read"] if "BETH/WILD" in n["text"])
    assert "not read by us (BETH/WILD)" in said and "leaves out 1 market with no figure (BETH/WILD)" in said
    assert "None" not in said and "no usable prices" not in said
    s = got["summary"]
    assert s["temple_unread"] == {"BETH/WILD": None}
    assert _row(got)["volume_partial"] and _row(got)["volume_missing_markets"] == ["BETH/WILD"]
    now = time.time()
    assert "BETH/WILD" in wd.troubles({**s, "t": now}, now, False)["unread:BETH/WILD"][1]


def test_without_its_list_of_markets_the_volume_says_it_reads_low(tmp_path, monkeypatch):
    got = _tick(tmp_path, monkeypatch, optional={"temple": _temple(listed=None)})
    row = _row(got)
    assert row["volume_24h_usd"] == pytest.approx(5550000) and row["volume_scope"] == collect.TEMPLE_REPORT_ONLY
    assert any("Temple" in n["text"] and collect.TEMPLE_REPORT_ONLY in n["text"] for n in got["venues"]["not_read"])


# --- a finished day --------------------------------------------------------------------------------------

DAY0 = 1798070400  # 24 Dec 2026


def _get(pages: dict[str, list[list[tuple]]], report: dict, listed=("cSOL/SBC", "SBC/USDC", "cSOL/USDC"), broken=False):
    """Temple's keyless routes: ``pages`` gives each market's trades, a list of (price, quote amount) a page."""
    calls = []

    def get(url, q=None):
        calls.append((url, q))
        if url == cx.TEMPLE:
            return {"total_volume_usd": sum(report.values()), "trade_count": 10,
                    "markets": [{"symbol": s, "quote_volume": v, "trade_count": 5} for s, v in report.items()]}
        if url == cx.TEMPLE_LIST:
            return [dict(zip(("base_currency", "target_currency"), s.split("/"), strict=True), target_volume="1",
                         last_price="1") for s in listed]
        assert url == cx.TEMPLE_TAPE and q["settled_only"] == "true"
        got = pages.get(q["ticker_id"], [])
        k = int(q.get("cursor") or 0)
        if k >= len(got):
            return {"has_more": False}
        rows = got[k][:q["limit"]]
        more = k + 1 < len(got)
        return {"buy": [{"price": p, "target_volume": v} for p, v in rows[::2]],
                "sell": [{"price": p, "target_volume": v} for p, v in rows[1::2]],
                "has_more": more, **({"next_cursor": str(k + 1)} if more and not broken else {})}
    get.calls = calls
    return get


PAGES = {"cSOL_SBC": [[("60", "100"), ("60", "50")], [("61", "25")]], "SBC_USDC": [[("0.98", "9")]]}


def test_a_finished_day_adds_up_the_trades_its_report_leaves_out():
    get = _get(PAGES, {"cSOL/USDC": 1000.0, "SBC/USDC": 500.0})
    rec = wk.own_day(get, "temple", DAY0)
    assert rec["usd"] == pytest.approx(1500 + 175 * 0.98) and rec["trades"] == 13
    assert rec["markets"]["cSOL/SBC"] == pytest.approx(175 * 0.98) and rec["market_trades"]["cSOL/SBC"] == 3
    assert rec["beyond"] == ["cSOL/SBC"] and sum(rec["markets"].values()) == pytest.approx(rec["usd"])
    tape = [q for u, q in get.calls if u == cx.TEMPLE_TAPE]
    assert {q["start_time"] for q in tape} == {"2026-12-24T00:00:01Z"} and {q["end_time"] for q in tape} == {"2026-12-25T00:00:00Z"}


def test_a_day_whose_trades_cannot_all_be_read_is_no_day():
    with pytest.raises(ValueError, match="end before the day does"):
        wk.own_day(_get(PAGES, {"cSOL/USDC": 1000.0, "SBC/USDC": 500.0}, broken=True), "temple", DAY0)
    no_price = {"cSOL_SBC": PAGES["cSOL_SBC"]}
    with pytest.raises(ValueError, match="no dollar price of SBC"):
        wk.own_day(_get(no_price, {"cSOL/USDC": 1000.0, "SBC/USDC": 500.0}), "temple", DAY0)


def test_the_days_kept_before_this_are_read_again_once():
    now = DAY0 + 10 * 86400
    old = {"usd": 1500.0, "markets": {"cSOL/USDC": 1000.0, "SBC/USDC": 500.0}, "t": now - 3600}
    cache = {"temple": {str(DAY0): dict(old)}}
    get = _get(PAGES, {"cSOL/USDC": 1000.0, "SBC/USDC": 500.0})
    wk.fetch_days(cache, {}, now, lambda u, q=None: get(u, q) if "temple" in u else (_ for _ in ()).throw(OSError()))
    assert cache["temple"][str(DAY0)]["usd"] == pytest.approx(1671.5)
    n = len([c for c in get.calls if (c[1] or {}).get("start_time", "").startswith("2026-12-24")])
    wk.fetch_days(cache, {}, now, lambda u, q=None: get(u, q) if "temple" in u else (_ for _ in ()).throw(OSError()))
    assert len([c for c in get.calls if (c[1] or {}).get("start_time", "").startswith("2026-12-24")]) == n


def test_the_cross_check_counts_the_same_markets():
    def get(url, q=None):
        if url == cx.TEMPLE:
            return {"total_volume_usd": 1500.0, "markets": [{"symbol": "cSOL/USDC"}, {"symbol": "SBC/USDC"}]}
        if url == cx.TEMPLE_LIST:
            return [{"base_currency": "cSOL", "target_currency": "SBC", "target_volume": "1000", "last_price": "60"},
                    {"base_currency": "SBC", "target_currency": "USDC", "target_volume": "500", "last_price": "0.99"}]
        raise OSError("not asked here")
    got = cx.venue_figures(get, cx.datetime.fromtimestamp(DAY0, cx.UTC))
    assert got["temple", "spot_volume"][0] == pytest.approx(1500 + 990)


# --- the ledger's figure for these markets, held against the trade list by itself (31 Dec 2026) ------------

def _ledger(csol_sbc: float | None) -> dict:
    markets = {"cSOL/USDC": 90_000.0, "SBC/USDC": 10_000.0, **({} if csol_sbc is None else {"cSOL/SBC": csol_sbc})}
    return {"venues": [{"slug": "temple", "days": [{"t": DAY0, "usd": sum(markets.values()), "markets_usd": markets}]}]}


def _week(total: float) -> dict:
    return {"t": DAY0 + 90_000, "end": DAY0 + 86400, "by_day": [[DAY0, total]], "venues": [{"slug": "temple", "name": "Temple", "total_usd": total}]}


def _run(record: dict | None, monkeypatch, pages=PAGES) -> tuple[str | None, list[dict], dict]:
    monkeypatch.setattr(cx, "venue_figures", lambda *a: {})
    monkeypatch.setattr(cx, "llama_figures", lambda *a: {})
    get, state = _get(pages, {"cSOL/USDC": 90_000.0, "SBC/USDC": 10_000.0}), {}
    total = 100_000 + 171.5 if record is None else record["venues"][0]["days"][0]["usd"]
    now = cx.datetime.fromtimestamp(DAY0 + 90_000, cx.UTC)
    pub = {"venues": {"temple": {"t": DAY0 + 90_000, "figures": {}}}}
    return *cx.run(pub, lambda u, q=None: {} if u == cx.LLAMA_DEXS else get(u, q), now, _week(total), state=state, record=record), state


def test_the_ledgers_markets_in_another_token_are_checked_by_themselves(monkeypatch, tmp_path):
    text, rows, state = _run(_ledger(171.5), monkeypatch)
    assert text is None and [r["figure"] for r in rows] == ["volume:temple:own", "volume:temple:beyond"]
    assert state["disagree"]["figures"] == []
    # half of it missing: 0.1% of the week's total, which that sum does not show, and half of this one
    text, rows, state = _run(_ledger(85.0), monkeypatch)
    assert [r["figure"] for r in rows if r["over"]] == ["volume:temple:beyond"] and "weekly volume:temple:beyond" in text
    (tmp_path / "crosscheck.json").write_text(cx.json.dumps({"disagree": {**state["disagree"], "t": int(time.time())}}))
    assert "volume:temple:beyond" in sc.held(tmp_path, "weekly", {"t": 1})
    # not in the ledger at all, or in it and not on the list
    assert "volume:temple:beyond" in _run(_ledger(None), monkeypatch)[0]
    assert "volume:temple:beyond" in _run(_ledger(171.5), monkeypatch, pages={})[0]


def test_without_the_ledger_or_such_a_market_that_check_is_not_made(monkeypatch):
    assert [r["figure"] for r in _run(None, monkeypatch)[1]] == ["volume:temple:own"]
    assert [r["figure"] for r in _run(_ledger(None), monkeypatch, pages={})[1]] == ["volume:temple:own"]


def test_the_weekly_check_reads_the_ledger_beside_the_card(monkeypatch, tmp_path):
    for name, doc in (("weekly", _week(1.0)), ("volume", _ledger(171.5)), ("published", {})):
        (tmp_path / f"{name}.json").write_text(cx.json.dumps(doc))
    got = {}
    monkeypatch.setattr(cx, "run", lambda published, **kw: got.update(kw) or (None, []))
    monkeypatch.setattr(sys, "argv", ["crosscheck.py", "--published", str(tmp_path / "published.json"), "--weekly", str(tmp_path / "weekly.json")])
    cx.main()
    assert got["record"] == _ledger(171.5) and got["weekly"] == _week(1.0)
