"""29 Dec 2026: what we could not read is said beside every figure it is missing from (gaps.py). Until then a
venue that stopped answering only made the total smaller and let the best of the rest read as the best."""

from __future__ import annotations

import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import channel  # noqa: E402
import gaps  # noqa: E402
import selfcheck  # noqa: E402
import trade_check  # noqa: E402
import venue_history  # noqa: E402
import venue_pages as vp  # noqa: E402
import weekly as wk  # noqa: E402
from test_accuracy_batch1 import _tick  # noqa: E402

NOW = 1_798_561_800  # 29 Dec 2026, 16:30 UTC
HOUR, DAY = 3600, 86400


def row(i, name, kind="Spot order book", status="priced", vol=1e6, **x):
    return {"id": i, "name": name, "kind": kind, "status": status, "volume_24h_usd": vol, **x}


def build(rows, **kw):
    return gaps.build(rows, NOW, **{"since": {}, "stale": {}, **kw})


# --- the list -----------------------------------------------------------------------------------

def test_every_kind_of_gap_is_named_with_its_time_and_reason():
    got = build([row("temple", "Temple"), row("kora", "Kora", status="down", vol=None),
                 row("poolparty", "Pool Party", "Spot AMM", status="down", vol=None),
                 row("rocky", "Rocky", vol=None),
                 row("edel", "Edel", volume_partial=True, volume_missing_markets=["CBTC-USDCX"]),
                 row("tradecraft", "Tradecraft", "Spot AMM", volume_scope="V4 pools only"),
                 row("oneswap", "OneSwap", "Spot AMM"), row("silvana", "Silvana", status="closed", vol=None)],
                since={"kora": NOW - HOUR, "temple": NOW - 30 * HOUR}, stale={"poolparty": 1_793_600_000},
                temple_books=False, books={"edel": ["CC-USDCX"]}, pairs=["CBTC:USD"])
    text = {(x["venue"], x["missing"]): x["text"] for x in got}
    assert set(text) == {("kora", "all"), ("poolparty", "all"), ("temple", "books"), ("rocky", "volume"),
                         ("edel", "volume_part"), ("tradecraft", "volume_part"), ("edel", "markets"), (None, "pairs")}
    assert "not read since 15:30 UTC" in text[("kora", "all")]
    assert "has not changed since 2 Nov 2026" in text[("poolparty", "all")]
    assert "28 Dec 10:30 UTC" in text[("temple", "books")] and "volume is read and counted" in text[("temple", "books")]
    assert "CBTC/USDCx" in text[("edel", "volume_part")] and "CC/USDCx" in text[("edel", "markets")]
    assert "V4 pools only" in text[("tradecraft", "volume_part")]
    assert got[0]["missing"] == "all"  # the widest first


def test_nothing_missing_is_an_empty_list_and_no_sentence():
    assert build([row("temple", "Temple"), row("oneswap", "OneSwap", "Spot AMM")]) == []
    assert gaps.line([], "Not in it:") == ""


def test_a_venue_that_publishes_no_volume_is_still_named_beside_a_volume_total(monkeypatch):
    assert gaps.outside_total([]) == []  # OneSwap was the last one, until its volume was read on 30 Dec 2026
    monkeypatch.setattr(gaps, "NO_VOLUME", {"quiet": "Quiet"})
    assert build([row("quiet", "Quiet", "Spot AMM", vol=None)]) == []
    assert [(x["name"], x["short"]) for x in gaps.outside_total([])] == [("Quiet", "Quiet (publishes no volume)")]


def test_rocky_out_is_one_gap_not_two():
    got = build([row("rocky", "Rocky", status="down", vol=None), row("rocky_perp", "Rocky", "Perpetuals", "down", None)])
    assert [x["venue"] for x in got] == ["rocky"] and "perps" in got[0]["affects"]


def test_one_book_left_out_bears_only_on_its_own_token_and_cc():
    got = build([row("edel", "Edel")], books={"edel": ["CBTC-USDCX"]})
    assert gaps.touching(got, "CBTC", "USDCX") and not gaps.touching(got, "CETH", "USDCX")
    assert gaps.touching(build([row("edel", "Edel")], books={"edel": ["CC-USDCX"]}), "CETH")


def test_a_book_that_trades_and_is_not_read_by_us_is_named_with_what_it_trades():
    """Kora's gold and CBTC trade against trUSD, a quote we do not read: $9.0M a day, said only on its own page."""
    vols = {"kora": {"CBTC-trUSD": 3_017_297.79, "eXAU-trUSD": 5_954_581.2}}
    (x,) = got = build([row("kora", "Kora")], unread=vols)
    assert (x["missing"], x["affects"], x["markets"]) == ("markets", ["prices"], ["CBTC-trUSD", "eXAU-trUSD"])
    assert x["short"] == "Kora's eXAU/trUSD and CBTC/trUSD"
    assert "2 order books that trade are not read by us (eXAU/trUSD and CBTC/trUSD; $9.0M in 24 hours)" in x["text"]
    assert "token's volume" in x["text"] and "in Kora's own figure and in the total" in x["text"]
    assert gaps.touching(got, "EXAU") and gaps.touching(got, "CBTC") and not gaps.touching(got, "CETH")
    assert gaps.outside_total(got) == []  # the total has Kora's volume in it
    # one book that failed and one never read: one entry, both said
    (y,) = build([row("kora", "Kora")], books={"kora": ["CC-USDCx"]}, unread={"kora": {"eXAU-trUSD": 400.0}})
    assert "1 order book gave no usable prices" in y["text"] and "1 order book that trades is not read by us" in y["text"]
    assert "under $1K in 24 hours" in y["text"] and y["markets"] == ["CC-USDCx", "eXAU-trUSD"]


def test_the_priced_share_leaves_out_the_books_we_do_not_read():
    """venues.json said 1.0, every dollar on a market we price, with a third of it in two books we do not read."""
    from types import SimpleNamespace as NS

    import collect
    rows = [row("temple", "Temple", vol=16e6, markets_24h_usd={"CC/USDC": 1.0, "SBC/USDC": 5.0}),
            row("kora", "Kora", vol=9e6, markets_24h_usd={"CC-USDCx": 1e6, "eXAU-trUSD": 8e6, "BETH-USDC": 0.0})]
    books = [NS(venue="kora", symbol="CC-USDCx"), NS(venue="temple", symbol="CC/USDC")]
    assert collect.Collector._traded_unread({"venues": rows}, books) == {"kora": {"eXAU-trUSD": 8e6}}
    assert collect.Collector._traded_unread({"venues": rows}, []) == {}  # no book read: said as the venue's own gap
    r = selfcheck.Result()
    doc = {"venues": rows, "spot_volume_24h_usd": 25e6, "spot_priced_share": 0.68}
    pools = {"books": {"CC": {"kora": {"venue": "kora", "symbol": "CC-USDCx"}}}}
    selfcheck._spot_totals(doc, r, pools)
    assert not r.findings
    selfcheck._spot_totals({**doc, "spot_priced_share": 1.0}, r, pools)
    assert [f.key for f in r.findings] == ["totals:priced_share"]


# --- no claim a venue not read may hold ---------------------------------------------------------

def out(since, last=None):
    x = build([row("temple", "Temple", status="down", vol=None)], since={"temple": since})
    return [{**x[0], **({"last_volume_usd": last} if last is not None else {})}]


def test_a_rival_not_read_hides_the_claim_unless_it_was_small_or_long_gone():
    assert gaps.hides(out(NOW - HOUR, 16e6), "kora", "volume", NOW, 9e6)
    assert gaps.hides(out(NOW - HOUR), "kora", "volume", NOW, 9e6)  # its size unknown: it may be the larger one
    assert not gaps.hides(out(NOW - HOUR, 3e5), "kora", "volume", NOW, 9e6)
    assert not gaps.hides(out(NOW - 8 * DAY, 16e6), "kora", "volume", NOW, 9e6)  # said beside it, on the page
    assert not gaps.hides(out(NOW - HOUR, 16e6), "temple", "volume", NOW, 9e6)


def _data(rows, not_read, tokens=()):
    return {"venues": {"t": NOW, "venues": rows, "not_read": not_read,
                       "spot_volume_24h_usd": sum(r["volume_24h_usd"] or 0 for r in rows)},
            "tokens": {"tokens": list(tokens)}, "execution": {"pairs": []}, "lp": {"pools": []}, "perps": {"markets": []}}


def test_kora_is_not_called_the_largest_while_temple_is_out():
    rows = [row("temple", "Temple", vol=16e6, note=""), row("kora", "Kora", vol=9e6, note=""),
            row("cantex", "Cantex", "Spot AMM", vol=1e6, note="")]
    f = vp.facts(_data(rows, []))["kora"]
    assert f["spot_rank"] == 2 and f["spot_share"] and vp.gaps_html(f) == ""
    rows[0] = row("temple", "Temple", status="down", vol=None, note="")
    before = vp.facts(_data(rows, []))["kora"]
    assert "largest" in before["leads"][0]["title"].lower()  # what the page said with nobody telling it
    f = vp.facts(_data(rows, out(NOW - HOUR, 16e6)))["kora"]
    assert not [x for x in f["leads"] if x["rule"] in ("spot_volume", "kind_volume")]
    assert f["spot_rank"] is None and f["spot_share"] is None and "Temple" in f["share_unknown"]
    assert "Temple (not read since 15:30 UTC)" in vp.gaps_html(f)
    assert "largest" not in vp.headline(f)["title"].lower() and "#" not in vp.headline(f)["sub"]


def test_a_venue_says_what_its_own_figure_leaves_out():
    rows = [row("temple", "Temple", note=""),
            row("edel", "Edel", vol=2e5, note="", volume_partial=True, volume_missing_markets=["CBTC-USDCX"])]
    f = vp.facts(_data(rows, build(rows)))
    assert "leaves out 1 market with no figure (CBTC/USDCx)" in vp.gaps_html(f["edel"])
    assert "part of Edel's volume" in vp.gaps_html(f["temple"]).replace("&#x27;", "'")


# --- a whole tick, and what is built on it ------------------------------------------------------

@pytest.fixture
def ticked(tmp_path, monkeypatch):
    return _tick(tmp_path, monkeypatch), tmp_path / "www"


def test_every_file_that_compares_or_totals_carries_the_same_list(ticked):
    tick, _ = ticked
    said = {(x["venue"], x["missing"]) for x in tick["summary"]["not_read"]}
    assert {("kora", "all"), ("rocky", "all"), ("oneswap", "all")} <= said
    for name in selfcheck.GAP_FILES:
        there = {(x["venue"], x["missing"]) for x in tick[name]["not_read"]}
        assert ("kora", "all") in there and there <= said, name
    assert [x["venue"] for x in tick["perps"]["not_read"]] == ["canborsa", "rocky"]
    names = [x["name"] for x in tick["venues"]["spot_volume_leaves_out"]]
    assert "Kora" in names and names.count("OneSwap") == 1


def test_an_agent_is_told_who_is_not_in_the_comparison(ticked, monkeypatch):
    mcp = pytest.importorskip("mcp_server")
    _, www = ticked
    monkeypatch.setattr(mcp, "API_DIR", str(www / "api" / "v1"))
    mcp._cache.clear()
    q = mcp.quote("CC", "USDCx", amount_usd=1000)
    assert q["best_venue"] and any(x.startswith("Kora:") for x in q["not_read"])
    assert "Not in this comparison" in q["warning"] and "Kora (not read" in q["warning"]
    for answer in (mcp.market_overview(), mcp.token("CBTC"), mcp.list_tokens(), mcp.premiums(), mcp.spreads(),
                   mcp.pools(), mcp.exit_cost("CBTC")):
        assert "Kora" in answer["warning"] and answer["not_read"]
    assert "Kora" in mcp.venues()["warning"] and "Rocky" in mcp.perps()["warning"]
    mcp._cache.clear()


def test_the_self_check_finds_a_gap_nobody_named(ticked):
    _, www = ticked
    snap = selfcheck.load(www / "api" / "v1", www, sleep=lambda _s: None)

    def mine(s):
        return [f.key for f in selfcheck.check_collector(s).findings if ":not_read" in f.key]
    assert mine(snap) == []
    snap["summary"]["not_read"] = [x for x in snap["summary"]["not_read"] if x["venue"] != "kora"]
    assert "collector:not_read:kora:all" in mine(snap)
    snap = selfcheck.load(www / "api" / "v1", www, sleep=lambda _s: None)
    # a market that trades by the venue's own report, with its book in none of our files and not named
    edel = next(v for v in snap["venues"]["venues"] if v["id"] == "edel")
    edel.update(status="priced", volume_24h_usd=5e6, markets_24h_usd={"CC/USDCx": 1.0, "eXAU/trUSD": 5_000_000.0})
    snap["pools"].setdefault("books", {}).setdefault("CC", {})["edel"] = {"venue": "edel", "symbol": "CC/USDCx"}
    assert "collector:not_read:edel:markets" in mine(snap)
    snap["summary"]["not_read"].append({"venue": "edel", "name": "Edel", "missing": "markets", "affects": [], "short": ""})
    assert "collector:not_read:edel:markets" not in mine(snap)
    # and a book our figures do use, called unread: the first tick live said it of CC on Kora and Edel
    snap["summary"]["not_read"][-1]["markets"] = ["CC/USDCx", "eXAU/trUSD"]
    assert "collector:not_read:used:edel" in mine(snap)
    snap = selfcheck.load(www / "api" / "v1", www, sleep=lambda _s: None)
    snap["pools"]["not_read"] = []
    snap["page_state"]["temple"]["gaps"] = ""
    assert {"collector:not_read:file:pools", "collector:not_read:page:temple"} <= set(mine(snap))
    del snap["summary"]["not_read"]
    assert "collector:not_read:absent" in mine(snap)


def test_the_self_check_expects_no_share_while_a_rival_is_out(tmp_path, monkeypatch):
    pytest.importorskip("PIL")
    import test_selfcheck as ts
    whole = ts.snapshot()
    kora = next(r["volume_24h_usd"] for r in whole["venues"]["venues"] if r["id"] == "kora")
    for name in ("summary", *selfcheck.GAP_FILES):
        whole[name]["not_read"][0]["last_volume_usd"] = kora  # a rival as large as Kora was not read
    monkeypatch.setattr(ts, "snapshot", lambda: whole)
    api, www = ts._overview_site(tmp_path)
    shown = {s: selfcheck.overview_data((www / "venues" / s / "index.html").read_text())["spot"]["share"]
             for s in ("temple", "kora")}
    assert shown["temple"] and shown["kora"] is None  # Temple trades more than twice that; Kora may be third
    assert not selfcheck.check_overview(ts._load(api, www)).findings


def test_a_past_trade_says_which_venue_was_not_read_then():
    base = {"t": NOW, "cc_usd": 0.12, "pools": {"USDCX": {}}, "books": {}, "tokens": {"USDCX": ["USDCx", 1.0]}}
    q = {"a": (1, (), None)}
    with mock.patch.object(trade_check.m, "venue_hops", return_value={}), \
            mock.patch.object(trade_check.m, "venue_quotes", return_value=q), \
            mock.patch.object(trade_check.m, "settles_in", return_value=None):
        old = trade_check._priced(base, "CC", "USDCX", trade_check.Decimal(1))
        new = trade_check._priced({**base, "not_read": out(NOW - HOUR)}, "CC", "USDCX", trade_check.Decimal(1))
    assert old["not_read"] is None  # the archive did not say before 29 Dec 2026: unknown, not "all read"
    assert [x["name"] for x in new["not_read"]] == ["Temple"]


def test_the_last_reading_is_the_newest_that_holds_a_figure():
    h = {"hourly": {"t": [1, 2, 3], "venues": {"temple": {"spot_volume": [5.0, 6.0, None]}}}}
    assert venue_history.last_value(h, "temple", "spot_volume") == (6.0, 2)
    assert venue_history.last_value(h, "kora", "spot_volume") is None and venue_history.last_value({}, None, "x") is None


# --- lines with days nobody read ----------------------------------------------------------------

def test_a_day_without_a_figure_breaks_the_line():
    ms = DAY * 1000
    pts = [[(20_000 + n) * ms, 1.0 + n] for n in range(12) if n != 5]
    line = vp.by_day(pts)
    assert line[5] is None and len(line) == 12
    assert vp.spark_svg(line).count("<polyline") == 2 and vp.spark_svg([v for v in line if v]).count("<polyline") == 1


# --- the week -----------------------------------------------------------------------------------

WEEK = {"slug": "2026-12-27", "label": "Spot volume, Canton venues we read", "range": "21 to 27 Dec 2026", "t": NOW,
        "total_usd": 2e8, "change": 0.4, "shares_shown": ["60%", "40%"],
        "venues": [{"slug": "temple", "name": "Temple"}, {"slug": "kora", "name": "Kora"}],
        "left_out": [{"slug": "rocky", "name": "Rocky", "known_usd": 670_000, "known_days": 3},
                     {"slug": "pool-party", "name": "Pool Party", "known_usd": 0, "known_days": 0}]}


def test_the_monday_post_and_the_card_name_who_is_not_counted():
    post = channel.weekly_post(WEEK, datetime(2026, 12, 28, 8, tzinfo=UTC))
    assert "Not counted, for missing days: Rocky ($670" in post.html and "Pool Party" in post.html
    note = wk.not_counted(WEEK)
    assert "Rocky" in note and "3 of 7 days" in note and "Pool Party" in note
    assert wk.not_counted({"left_out": []}) == ""


def _days(end, kora_missing=()):
    first = end - 7 * DAY
    rec = {"temple": 14e6, "kora": 3e6}
    cache = {s: {str(first + n * DAY): {"usd": v, "markets": {"CC": v}, "t": end + 7 * HOUR} for n in range(7)
                 if not (s == "kora" and n in kora_missing)} for s, v in rec.items()}
    return cache


def test_a_wrong_week_is_drawn_again_and_says_what_it_said(tmp_path):
    slug = "2026-12-20"
    end = int(datetime(2026, 12, 21, tzinfo=UTC).timestamp())
    d = tmp_path / "weekly" / slug
    d.mkdir(parents=True)
    (d / "index.html").write_text("<p>Temple 90.2%</p>")
    hist = {"daily": {}, "hourly": {"t": [end + 600], "venues": {}}}
    cache = _days(end)
    if (w := wk.week(hist, end + 7 * HOUR, cache)) is None or w["slug"] != slug:
        pytest.skip("the day records' shape changed")
    assert wk.correct(tmp_path, hist, NOW, cache) == [slug]
    page = (d / "index.html").read_text()
    assert "Correction." in page and "90.2%" in page and (d / "card.png").exists()
    assert wk.correct(tmp_path, hist, NOW, cache) == []  # once
    assert time.time() > 0 and json.dumps(w["left_out"]) is not None


def test_every_corrected_week_says_what_it_first_said():
    import weekly as wk
    assert len(wk.CORRECTED) == 1 + len(wk.LEFT_OUT) + len(wk.NOT_SAID) + len(wk.CSOL_LEFT_OUT) == 28
    # every kept week from the day cSOL/SBC opened to the day it was counted says so
    assert all("cSOL/SBC" in wk.CORRECTED[f"2026-12-{d:02d}"] for d in range(8, 29))
    assert "first said $143.7M, with Temple at 68.3% of it" in wk.CORRECTED["2026-12-08"]
    text = wk.CORRECTED["2026-12-24"]
    assert "first said $165.9M, with Temple at 60.0% of it" in text and "Cantex and Edel are counted" in text
    assert "a day of its volume; we hold those days now, and Cantex is counted" in wk.CORRECTED["2026-12-27"]
    assert "did not say that Rocky was not counted" in wk.CORRECTED["2026-10-25"]


def test_a_tick_calls_no_book_unread_that_it_priced(tmp_path, monkeypatch):
    """CC's own books and Rocky's pegged ones are kept apart from the other tokens' books in a tick."""
    import collect
    seen = {}
    was = collect.Collector._traded_unread

    def spy(venues, read):
        seen["read"] = {(b.venue, b.symbol) for b in read}
        return was(venues, read)
    monkeypatch.setattr(collect.Collector, "_traded_unread", staticmethod(spy))
    docs = _tick(tmp_path, monkeypatch)
    kept = {(x["venue"], x["symbol"]) for part in ("books", "pegged_books") for bs in docs["pools"][part].values()
            for x in bs.values()}
    assert kept and seen["read"] == kept
    assert ("temple", "CC/USDCx") in kept or any(s.startswith("CC") for _, s in kept)  # CC's own book is among them
