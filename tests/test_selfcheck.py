"""The hourly self-check (selfcheck.py): each check with a case that passes and one that fails, the
23-29 Nov 2026 weekly card that left Kora out, new, standing and cleared findings, the daily line, a
check that crashes, the hold on the Monday posts, and the dry run.

The market figures are trimmed from the live API files the 30 Nov 2026 audit read (the tick of 15:48
UTC): two CC/USDCx pools, Kora's CC and CBTC books and best execution's published outputs for them."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

# appended, not inserted: PYTHONPATH decides which copy of the example is tested
SITE = Path(__file__).resolve().parents[1] / "examples" / "canton_venues"
sys.path.append(str(SITE))

import collect  # noqa: E402
import gaps  # noqa: E402
import selfcheck as sc  # noqa: E402
import volume_ledger as vl  # noqa: E402
import watchdog as wd  # noqa: E402
import weekly as wk  # noqa: E402
import xpost  # noqa: E402
from venue_pages import VENUES  # noqa: E402

T = 1796048880          # 30 Nov 2026 15:48 UTC, the tick the audit read
CC_USD = 0.07348770774684728
USDCX_USD = 0.999634
CBTC_USD = 58967.04403674
DAY = 86400
WEEK_NOW = 1796019600   # 30 Nov 2026 06:20 UTC, the weekly card's second run
DAYS = [1795392000 + n * DAY for n in range(7)]  # 23 to 29 Nov 2026

POOLS_USDCX = {
    "cantex": {"venue": "cantex", "token": "USDCx", "cc_reserve": "556386.8310507100",
               "token_reserve": "40966.5112497021", "formula": "cantex", "fee_param": "0.0005000000",
               "fee": "0.0005000000"},
    "tradecraft": {"venue": "tradecraft", "token": "USDCx", "cc_reserve": "3789100.6285275063",
                   "token_reserve": "279597.9080127515", "formula": "tradecraft", "fee_param": "0.003",
                   "fee": "0.00299775"}}
KORA_CC = {"venue": "kora", "symbol": "CC-USDCx", "quote": "USDCX", "quote_usd": USDCX_USD, "fee": 0.00025,
           "bids": [["0.0734", "34765"], ["0.0733", "44421"], ["0.0732", "58092"], ["0.0729", "258"],
                    ["0.0723", "139"], ["0.0708", "142"]],
           "asks": [["0.0735", "52012"], ["0.0736", "45736"], ["0.0738", "57627"], ["0.074", "243"],
                    ["0.0743", "4025"], ["0.0747", "2169"], ["0.0756", "133"], ["0.0761", "132"]]}
# its first ten levels a side: every size below walks fewer
KORA_CBTC = {"venue": "kora", "symbol": "CBTC-USDCx", "quote": "USDCX", "quote_usd": USDCX_USD, "fee": 0.00025,
             "bids": [["58995", "0.002"], ["58986", "0.0042"], ["58983", "0.0424"], ["58977", "0.0169"],
                      ["58976", "0.001"], ["58974", "0.063"], ["58969", "0.0067"], ["58968", "0.063"],
                      ["58960", "0.0254"], ["58959", "0.0424"]],
             "asks": [["59002", "0.001"], ["59005", "0.002"], ["59011", "0.0034"], ["59012", "0.001"],
                      ["59020", "0.0136"], ["59026", "0.0062"], ["59037", "0.0237"], ["59040", "0.0283"],
                      ["59058", "0.0062"], ["59063", "0.0078"]]}
FEE = {"cantex": 0.14697541549369456, "tradecraft": 0.0, "kora": 0.11023156162027092}
# best execution's published rows for those three venues on CC/USDCx, $100 and $1K each way
CC_ROWS = [
    ("sell", 100, 1360.771795257012,
     {"cantex": 99.89871351756922, "tradecraft": 100.07451881335918, "kora": 99.85567960942171},
     {"cantex": 13.784941157820645, "tradecraft": -3.789153947348094, "kora": 18.086756931533532},
     {"cantex": 99.751684289378, "tradecraft": 100.07451881335918, "kora": 99.7454076882783}),
    ("sell", 1000, 13607.71795257012,
     {"cantex": 977.5332978086781, "tradecraft": 997.5270202120845, "kora": 998.5567960942171},
     {"cantex": 228.24479378319884, "tradecraft": 28.380746773131484, "kora": 18.086756931533532},
     {"cantex": 977.3862685804869, "tradecraft": 997.5270202120845, "kora": 998.4465241730737}),
    ("buy", 100, 100.03661340050458,
     {"cantex": 1354.6620167622123, "tradecraft": 1351.145802799756, "kora": 1360.702098600741},
     {"cantex": 44.89936164238187, "tradecraft": 70.73921204721913, "kora": 0.5121847506979094},
     {"cantex": 1352.6620167622123, "tradecraft": 1351.145802799756, "kora": 1359.202098600741}),
    ("buy", 1000, 1000.3661340050459,
     {"cantex": 13256.141821778145, "tradecraft": 13468.169870309606, "kora": 13607.02098600741},
     {"cantex": 258.3652395040806, "tradecraft": 102.55068685793661, "kora": 0.5121847506979094},
     {"cantex": 13254.141821778145, "tradecraft": 13468.169870309606, "kora": 13605.52098600741})]
CBTC_ROWS = [
    ("buy", 100, 100.0, {"kora": 0.0016950191254496137}, {"kora": 4.973258649549725}, {"kora": 0.0016931497497089613}),
    ("buy", 1000, 1000.0, {"kora": 0.016946842101347757}, {"kora": 6.94815526141338}, {"kora": 0.016944972725607105}),
    ("sell", 100, 0.0016958625217450853, {"kora": 99.98578942045553}, {"kora": 1.4210579544460704},
     {"kora": 99.87555785883526}),
    ("sell", 1000, 0.016958625217450854, {"kora": 999.6910934992319}, {"kora": 3.0890650076808037},
     {"kora": 999.5808619376116})]


def _rows(rows) -> list[dict]:
    out = []
    for side, size, amount, outs, cost, net in rows:
        out.append({"side": side, "size_usd": size, "amount_in": amount, "out": dict(outs), "cost_bps": dict(cost),
                    "best": max(outs, key=outs.get), "swaps": {v: 1 for v in outs}, "via": {},
                    "fee_usd": {v: FEE[v] for v in outs}, "out_net": dict(net), "best_net": max(net, key=net.get)})
    return out


def _liq(v: str) -> float:
    return round(2 * float(POOLS_USDCX[v]["cc_reserve"]) * CC_USD, 2)


def tick() -> dict:
    """One tick's API files, as the collector writes them, cut down to three venues and two pairs."""
    venues = [
        {"id": "temple", "name": "Temple", "kind": "Spot order book", "status": "priced", "volume_24h_usd": 14818162.14},
        {"id": "cantex", "name": "Cantex", "kind": "Spot AMM", "status": "priced", "volume_24h_usd": 1074321.85},
        {"id": "tradecraft", "name": "Tradecraft", "kind": "Spot AMM", "status": "priced", "volume_24h_usd": 97800.88},
        {"id": "rocky", "name": "Rocky", "kind": "Spot order book", "status": "priced", "volume_24h_usd": 188958.39},
        {"id": "rocky_perp", "name": "Rocky perps", "kind": "Perpetuals", "status": "priced", "volume_24h_usd": 224483.45},
        # Kora's figure is its own as reported: in the total by the founder's decision of 30 Nov 2026
        {"id": "kora", "name": "Kora", "kind": "Spot order book", "status": "priced", "volume_24h_usd": 6068282.91},
        {"id": "ekiden", "name": "Ekiden", "kind": "Perpetuals", "status": "priced", "volume_24h_usd": 151402.49},
        {"id": "poolparty", "name": "Pool Party", "kind": "Spot AMM", "status": "down", "volume_24h_usd": None},
        {"id": "oneswap", "name": "OneSwap", "kind": "Spot AMM", "status": "priced", "volume_24h_usd": 1500.0}]
    usdcx_pair = {"key": "USDCX", "kind": "cc", "symbol": "USDCx", "venues": ["cantex", "kora", "tradecraft"],
                  "market_mid": 0.073514614096, "books": {"kora": {"market": "CC-USDCx", "fee": 0.00025}},
                  "rows": _rows(CC_ROWS)}
    cbtc_pair = {"key": "CBTC:USD", "kind": "usd", "token": "CBTC", "symbol": "CBTC", "venues": ["kora"],
                 "books": {"kora": {"market": "CBTC-USDCx", "fee": 0.00025}}, "rows": _rows(CBTC_ROWS)}
    out = {
        "summary": {"t": T, "status": "ok", "cc_usd": 0.07348771, "cantex_24h": {"volume_usd": 1074321.85},
                    "cc_24h": {"volume_usd": 2913646.2, "venues": {"temple": 1714056.49, "cantex": 1074285.02,
                                                                   "tradecraft": 97800.88, "kora": 27403.81,
                                                                   "oneswap": 100.0}},
                    "down_since": {}, "optional_down": {"poolparty": T - 3600}},
        "venues": {"t": T, "venues": venues, "spot_volume_24h_usd": 22249026.17, "spot_priced_share": 1.0,
                   "perp_volume_24h_usd": 375885.94},
        "tokens": {"t": T, "tokens": [
            {"key": "USDCX", "symbol": "USDCx", "price_usd": USDCX_USD, "liquidity_usd": _liq("cantex") + _liq("tradecraft"),
             "venues": {v: {"price_usd": USDCX_USD, "liquidity_usd": _liq(v)} for v in POOLS_USDCX}},
            {"key": "CBTC", "symbol": "CBTC", "price_usd": CBTC_USD, "liquidity_usd": 5000.0,
             "venues": {"kora": {"price_usd": CBTC_USD, "liquidity_usd": 5000.0, "depth_1pct_usd": 5000.0,
                                 "market": "CBTC-USDCx"}}}]},
        "premium": {"t": T, "assets": [{"key": "CC", "canton_usd": 0.07348771, "premium": -0.001281}]},
        "execution": {"t": T, "pairs": [usdcx_pair, cbtc_pair], "pairs_failed": []},
        "scan": {"t": T, "routes": []},
        "pools": {"t": T, "cc_usd": CC_USD, "pools": {"USDCX": copy.deepcopy(POOLS_USDCX)},
                  "books": {"CC": {"CC-USDCx": copy.deepcopy(KORA_CC)}, "CBTC": {"CBTC-USDCx": copy.deepcopy(KORA_CBTC)}},
                  "other_pools": [], "not_trading": []},
        "exit": {"t": T, "tokens": [
            {"key": "CC", "symbol": "CC", "price_usd": CC_USD, "venues": ["cantex", "kora", "tradecraft"], "ladder": [
                {"usd": 1000, "best_venue": "kora", "best": 0.998081,
                 "by_venue": {"cantex": 0.977029, "kora": 0.998081, "tradecraft": 0.997162}},
                {"usd": 10000, "best_venue": "kora", "best": 0.996599,
                 "by_venue": {"cantex": 0.804407, "kora": 0.996599, "tradecraft": 0.966095}}]},
            {"key": "CBTC", "symbol": "CBTC", "price_usd": CBTC_USD, "venues": ["kora"], "ladder": [
                {"usd": 1000, "best_venue": "kora", "best": 0.999581, "by_venue": {"kora": 0.999581}},
                {"usd": 10000, "best_venue": "kora", "best": 0.99952, "by_venue": {"kora": 0.99952}}]}]},
        "lp": {"t": T, "pools": [{"venue": v, "pair": "CC/USDCx", "tvl_usd": _liq(v)} for v in POOLS_USDCX]},
        "perps": {"t": T, "markets": []},
        "history": {"t": [T - 300, T], "usd": {"CC": [0.0736, 0.07348771]}},
    }
    # what the collector says these figures leave out: Pool Party (29 Dec 2026)
    said = gaps.build(venues, T, since={"poolparty": T - 3600}, stale={})
    said[0]["last_volume_usd"] = 0.0  # what it traded when last read: hides nobody's place
    for name in ("summary", *sc.GAP_FILES):
        out[name]["not_read"] = copy.deepcopy(said)
    return out


def week_files(card_venues=None) -> tuple[dict, dict, dict]:
    """(venue_history.json, weekly.json, volume.json) for 23-29 Nov 2026, built by weekly.py and
    volume_ledger.py themselves: Temple, Cantex and Rocky from their own day records, Tradecraft from its
    hourly history, Kora from our reading of its 24-hour counter just after each midnight (the card's
    figures). ``card_venues``: the venues the card knows (all by default)."""
    daily = {"temple": [17455544.99, 17744968.13, 17576502.6, 14014145.91, 15186634.92, 13409673.96, 14010149.34],
             "kora": [8882198.16, 8503923.06, 10363226.16, 6590792.56, 6792675.26, 4854544.05, 5527545.67],
             "cantex": [1327569.16, 1334401.88, 1509303.75, 1337171.26, 1545405.56, 769786.85, 1040766.72],
             "rocky": [191457.05, 190740.59, 189611.1, 189797.39, 194486.14, 194831.63, 192402.57],
             "tradecraft": [66154.66, 64221.8, 78108.9, 62578.72, 65652.74, 51092.14, 115157.83]}
    cache = {s: {str(d): {"usd": v, "t": d + DAY + 7 * 3600} for d, v in zip(DAYS, daily[s])}
             for s in ("temple", "cantex", "rocky")}
    hist = {"t": WEEK_NOW, "daily": {"tradecraft": {"source": "tradecraft", "t": WEEK_NOW,
                                                    "points": [[d, v] for d, v in zip(DAYS, daily["tradecraft"])]}},
            "hourly": {"t": [d + DAY + 25 * 60 for d in DAYS], "venues": {"kora": {"spot_volume": list(daily["kora"])}}}}
    saved = wk.VENUES
    try:
        if card_venues is not None:
            wk.VENUES = [v for v in VENUES if v["slug"] in card_venues]
        w = wk.week(hist, WEEK_NOW, cache)
    finally:
        wk.VENUES = saved
    return hist, wk._api(w, WEEK_NOW), vl.build(hist, cache, WEEK_NOW, VENUES)


def snapshot(**changes) -> dict:
    hist, weekly, volume = week_files()
    return {**tick(), "venue_history": hist, "weekly": weekly, "volume": volume, **changes}


def keys(result: sc.Result) -> set[str]:
    return {f.key for f in result.findings}


def test_the_live_figures_pass_every_check():
    results = sc.run_checks(snapshot())
    assert {n: [(f.key, f.published, f.expected) for f in r.findings] for n, r in results.items()} == {
        n: [] for n, _ in sc.CHECKS}
    assert results["recompute"].counts["recomputed"] == 26 and not results["recompute"].skipped
    assert results["coverage"].counts["outputs"] >= 6


# === 1. totals ===================================================================================

def test_the_spot_total_is_the_sum_of_its_rows_and_names_the_one_left_out():
    s = snapshot()
    assert not sc.check_totals(s).findings  # Kora's own as-reported figure is in the total: no finding
    s["venues"]["spot_volume_24h_usd"] = 22249026.17 - 6068282.91
    (f,) = [f for f in sc.check_totals(s).findings if f.key == "totals:spot_volume"]
    assert f.key == "totals:spot_volume" and f.published == "$16.2M"
    assert f.expected.startswith("$22.2M, the sum of the 6 spot venue rows") and "(Kora is not in the total)" in f.expected


def test_the_cc_price_and_the_priced_share_are_one_figure_everywhere():
    s = snapshot()
    s["summary"]["cc_usd"] = 0.0736
    s["venues"]["spot_priced_share"] = 0.9
    got = {f.key: f for f in sc.check_totals(s).findings}
    assert set(got) == {"totals:price:CC:summary.json", "totals:priced_share"}
    assert got["totals:price:CC:summary.json"].published == "0.0736 in the home page (summary.json)"
    # another tick's file is not compared: its time is the consistency check's
    s["summary"]["t"] = T - 300
    assert "totals:price:CC:summary.json" not in keys(sc.check_totals(s))


def test_the_weekly_card_adds_up():
    s = snapshot()
    s["weekly"]["shares_shown"][0] = "60.0%"
    s["weekly"]["venues"][1]["daily"][2] += 1_000_000
    got = keys(sc.check_totals(s))
    assert {"totals:weekly:shares_shown", "totals:weekly:venue:kora", "totals:weekly:day:2"} <= got
    assert all(f.about == "weekly" and f.source_t == WEEK_NOW for f in sc.check_totals(s).findings)


# === 2. coverage =================================================================================

def test_a_weekly_card_built_without_kora_while_the_ledger_has_its_days_is_a_finding():
    """The 23-29 Nov 2026 card: built without Kora (the card did not know it, b102477), while the volume
    ledger had all seven of its days. $120.1M shown, $171.6M with Kora's $51.5M."""
    hist, card, ledger = week_files(card_venues={"temple", "cantex", "rocky", "tradecraft", "pool-party"})
    assert round(card["total_usd"] / 1e5) == 1201 and "kora" in {v["slug"] for v in ledger["venues"]}
    r = sc.check_coverage(snapshot(venue_history=hist, weekly=card, volume=ledger))
    (f,) = [f for f in r.findings if f.key.startswith("coverage:weekly")]
    assert f.key == "coverage:weekly:kora" and f.figure == "Kora on the weekly card"
    assert f.published == "not counted and not named as left out (total $120.1M)"
    assert f.expected == "counted: the ledger has Kora on all 7 days, $51.5M, so the total would be $171.6M"
    assert f.about == "weekly" and f.source_t == WEEK_NOW
    # the message the owner gets says it in plain words and holds the Monday posts
    text = sc.new_text([{"figure": f.figure, "published": f.published, "expected": f.expected, "where": f.where,
                         "about": f.about}])
    assert "Kora on the weekly card: published not counted" in text and "the Monday posts" in text
    # the same card, Kora named as left out: a reason the card states
    card["left_out"].append({"slug": "kora", "name": "Kora", "why": "no daily figure for 29 Nov"})
    assert not [f for f in sc.check_coverage(snapshot(weekly=card, volume=ledger)).findings
                if f.key.startswith("coverage:weekly")]


def test_a_counted_day_that_is_not_the_ledgers_is_a_finding_when_both_come_from_one_run():
    s = snapshot()
    s["weekly"]["venues"][4]["daily"][0] = 64821.0  # Tradecraft read before the fix (5740baf): our reading
    (f,) = [f for f in sc.check_coverage(s).findings if f.key.startswith("coverage:weekly")]
    assert f.key == "coverage:weekly_day:tradecraft" and f.figure == "Tradecraft's 23 Nov on the weekly card"
    s["weekly"]["t"] = WEEK_NOW - 18 * 3600  # a card held from an earlier run: its days may differ
    assert not [f for f in sc.check_coverage(s).findings if f.key.startswith("coverage:weekly")]


def test_a_venue_with_midnight_readings_missing_from_the_ledger_is_a_finding():
    s = snapshot()
    s["volume"]["venues"] = [v for v in s["volume"]["venues"] if v["slug"] != "kora"]
    got = {f.key: f for f in sc.check_coverage(s).findings}
    assert got["coverage:ledger:kora"].expected.startswith("listed: our midnight reading of its 24h volume exists for 7")


def test_the_monday_posts_name_the_four_largest_venues_and_the_x_draft_the_left_out(monkeypatch):
    s = snapshot()
    assert not [f for f in sc.check_coverage(s).findings if f.key.startswith("coverage:posts")]
    real = xpost.weekly

    def without_kora(w, now):
        post = real(w, now)
        return xpost.XPost(post.kind, post.text.replace("Kora", "K."), post.reply, post.photo)
    monkeypatch.setattr(xpost, "weekly", without_kora)
    assert "coverage:posts:x:kora" in keys(sc.check_coverage(s))
    # the fifth venue (Tradecraft, 0.3%) is past the four the posts name: no finding for it
    assert not [k for k in keys(sc.check_coverage(s)) if k.endswith(":tradecraft")]


def test_the_x_draft_may_count_the_venues_left_out_when_their_names_do_not_fit():
    """31 Dec 2026: five names made the draft 283 characters; it says how many they are, and that is no finding."""
    s = snapshot()
    s["weekly"]["change"] = 0.039
    names = ["Rocky", "OneSwap", "Pool Party", "Supanova", "Cardiv"]
    s["weekly"]["left_out"] = [{"slug": n.lower().replace(" ", "-"), "name": n, "why": "no daily figure for 29 Nov",
                                "known_days": 0, "known_usd": 0} for n in names + ["Venue Six With A Long Name"]]
    day = datetime.fromisoformat(s["weekly"]["slug"]).replace(tzinfo=UTC) + sc.timedelta(days=1)
    assert "Not counted: 6 venues without" in xpost.weekly(s["weekly"], day).text
    assert not [k for k in keys(sc.check_coverage(s)) if k.startswith("coverage:posts")]


def test_every_venue_with_a_market_is_in_best_execution_tokens_pools_and_exit():
    s = snapshot()
    pair = s["execution"]["pairs"][0]
    pair["venues"].remove("kora")
    for row in pair["rows"]:
        for k in ("out", "cost_bps", "fee_usd", "out_net", "swaps"):
            row[k].pop("kora")
        row["best"], row["best_net"] = "tradecraft", max(row["out_net"], key=row["out_net"].get)
    del s["tokens"]["tokens"][0]["venues"]["tradecraft"]
    s["lp"]["pools"].pop()
    s["exit"]["tokens"][1]["venues"] = []
    assert {"coverage:execution:USDCX:kora", "coverage:tokens:USDCX:tradecraft", "coverage:lp:tradecraft:USDCX",
            "coverage:exit:CBTC:kora"} <= keys(sc.check_coverage(s))
    # a venue its pair names as not trading is accounted for
    pair["not_trading"] = {"kora": {"pair": "CC/USDCx", "since": T - 3600}}
    assert "coverage:execution:USDCX:kora" not in keys(sc.check_coverage(s))


def test_every_venue_the_table_lists_has_a_page_a_link_and_card_figures(tmp_path):
    out = tmp_path / "www"
    listed = [v for v in VENUES if v["rows"][0] in {x["id"] for x in tick()["venues"]["venues"]}]
    for v in listed:
        (out / "venues" / v["slug"]).mkdir(parents=True)
        (out / "venues" / v["slug"] / "index.html").write_text("page")
    (out / "venues" / "index.html").write_text("".join(f'<a href="/venues/{v["slug"]}/">' for v in listed))
    (out / "venues" / "published.json").write_text(json.dumps({"venues": {v["slug"]: {"t": T} for v in listed}}))
    api = tmp_path / "api"
    api.mkdir()
    for name, doc in snapshot().items():
        (api / f"{name}.json").write_text(json.dumps(doc))
    assert not [k for k in keys(sc.check_coverage(sc.load(api, out))) if k.startswith("coverage:page")]
    (out / "venues" / "kora" / "index.html").unlink()
    assert "coverage:page:kora" in keys(sc.check_coverage(sc.load(api, out)))
    assert "coverage:pages" in sc.check_coverage(sc.load(api)).keep  # no web root: not judged, kept


# === 3. recompute ================================================================================

def test_best_execution_and_the_exit_table_recomputed_from_the_published_reserves_and_books():
    r = sc.check_recompute(snapshot())
    assert not r.findings and r.counts == {"recomputed": 26}  # 12 + 4 execution cells, 8 exit, 2 pools
    s = snapshot()
    row = s["execution"]["pairs"][0]["rows"][1]  # $1K sell of CC
    row["out"]["tradecraft"] *= 1.0005
    (f,) = sc.check_recompute(s).findings
    assert f.key == "recompute:execution:USDCX:tradecraft"
    assert f.figure == "Tradecraft's $1,000 sell on USDCx in best execution"
    assert f.expected.endswith("recomputed from its published reserves and books (5.00 bp apart)")


def test_a_book_level_or_an_exit_share_that_does_not_follow_is_a_finding():
    s = snapshot()
    s["pools"]["books"]["CC"]["CC-USDCx"]["bids"][0][0] = "0.0730"
    assert "recompute:execution:USDCX:kora" in keys(sc.check_recompute(s))
    s = snapshot()
    s["exit"]["tokens"][0]["ladder"][1]["by_venue"]["kora"] = 0.9969
    (f,) = sc.check_recompute(s).findings
    assert f.key == "recompute:exit:CC:kora" and f.published == "99.6900%" and f.expected.startswith("99.6599%")
    # a venue published as unable to fill while its one market fills the size
    s = snapshot()
    s["execution"]["pairs"][1]["rows"][0]["out"]["kora"] = None
    assert "recompute:execution:CBTC:USD:kora" in keys(sc.check_recompute(s))


def test_the_recompute_is_independent_of_the_sites_pricing():
    code = "import sys, selfcheck; print('model' in sys.modules, 'cantonvenues' in sys.modules)"
    got = subprocess.run([sys.executable, "-c", code], cwd=SITE, capture_output=True, text=True, check=True)
    assert got.stdout.split() == ["False", "False"]
    def names(code) -> set[str]:  # every global and attribute a function and its inner functions use
        return set(code.co_names) | {n for c in code.co_consts if inspect.iscode(c) for n in names(c)}
    used: set[str] = set()
    for fn in (sc.amm_out, sc.walk_sell, sc.walk_buy, sc.swap, sc.path_outs, sc.check_recompute, sc._recompute_pair,
               sc._recompute_exit, sc._recompute_liquidity, sc._markets, sc._ends, sc._fee_usd, sc._hop):
        used |= names(fn.__code__)
        assert "import " not in inspect.getsource(fn)
    assert not used & {"model", "m", "cantonvenues", "exit_cost", "venue_pages", "collect", "channel", "xpost"}
    assert {"amm_out", "walk_sell", "walk_buy"} <= used  # the recompute's own formulas


def test_files_from_two_ticks_are_not_recomputed_and_say_so():
    s = snapshot()
    s["pools"]["t"] = T + 300
    r = sc.check_recompute(s)
    assert not r.findings and r.skipped == ["execution, pools and tokens are not from one tick: nothing recomputed"]
    assert r.keep == {"recompute:"}


# === 4. consistency ==============================================================================

def test_the_best_venue_returns_the_most_and_fees_and_costs_follow_from_the_row():
    s = snapshot()
    rows = s["execution"]["pairs"][0]["rows"]
    rows[0]["best"] = "cantex"
    rows[2]["out_net"]["kora"] += 1
    rows[3]["cost_bps"]["cantex"] = 100.0
    (f,) = sc.check_consistency(s).findings
    assert f.key == "consistency:execution:USDCX"
    assert "$100 sell: best cantex does not return the most" in f.published
    assert "$100 buy: kora's figure after fees is not its output less its fee" in f.published
    assert "$1,000 buy: cantex's cost 100.00 bp is not its output against the market price" in f.published


def test_a_ladder_runs_the_way_it_must():
    s = snapshot()
    s["execution"]["pairs"][1]["rows"][0]["out"]["kora"] = None  # cannot fill $100, fills $1K
    s["execution"]["pairs"][1]["rows"][0]["best"] = None
    s["exit"]["tokens"][1]["ladder"][0]["by_venue"]["kora"] = None
    s["exit"]["tokens"][1]["ladder"][0]["best_venue"] = s["exit"]["tokens"][1]["ladder"][0]["best"] = None
    s["execution"]["pairs"][1]["rows"][0]["out_net"].pop("kora")
    got = {f.key: f for f in sc.check_consistency(s).findings}
    assert "buy: kora cannot fill $100 but fills $1,000" in got["consistency:execution:CBTC:USD"].published
    assert got["consistency:exit:CBTC"].published == "kora cannot sell $1,000 but sells $10,000"
    # past a venue's capacity at a band, no ladder size keeps more than the band allows
    s = snapshot()
    s["exit"]["tokens"][0]["capacity_usd"] = {
        "1pct": {"by_venue": {"cantex": 443.27, "kora": 500.0, "tradecraft": 3024.49}, "all_venues": 3967.76,
                 "limited_by": {"cantex": "band", "kora": "band", "tradecraft": "band"}}}
    (f,) = sc.check_consistency(s).findings
    assert f.published == ("kora keeps 99.81% of $1,000, past its 1pct capacity of $500.00; "
                           "kora keeps 99.66% of $10,000, past its 1pct capacity of $500.00")


def test_one_tick_one_time_unless_a_failed_section_is_named():
    s = snapshot()
    s["exit"]["t"] = T - 300
    s["history"]["t"][-1] = T - 300
    assert {"consistency:t:exit", "consistency:t:history"} == keys(sc.check_consistency(s))
    s["summary"]["sections_failed"] = ["exit"]
    assert keys(sc.check_consistency(s)) == {"consistency:t:history"}


def test_a_day_without_a_trade_is_no_finding_and_an_unproven_zero_is():
    """Cantex on 24 Dec 2026 traded nothing (its own record and its pools say so): a zero marked still, in the
    weekly card and the ledger alike, is a figure; a bare zero stays a finding."""
    def zeroed(still: bool) -> dict:
        s = snapshot()
        v = s["weekly"]["venues"][-1]
        day = s["weekly"]["by_day"][2][0]
        v["daily"][2] = 0.0
        row = next(d for x in s["volume"]["venues"] if x["slug"] == v["slug"] for d in x["days"] if d["t"] == day)
        row["usd"] = 0.0
        if still:
            v["still_days"], row["still"] = [day], True
        return s

    zero = {"consistency:zero:weekly", "consistency:zero:volume"}
    assert zero <= keys(sc.check_consistency(zeroed(False)))
    assert not zero & keys(sc.check_consistency(zeroed(True)))


def test_no_nan_no_negative_and_no_zero_where_unknown_is_null():
    s = snapshot()
    s["tokens"]["tokens"][1]["price_usd"] = float("nan")
    s["venues"]["venues"][2]["volume_24h_usd"] = -5.0
    s["execution"]["pairs"][0]["rows"][0]["out"]["cantex"] = -1.0
    # Pool Party's frozen feed showed $0.00 traded for four weeks, to 30 Nov 2026
    s["venues"]["venues"][7].update(status="priced", volume_24h_usd=0.0)
    got = keys(sc.check_consistency(s))
    assert {"consistency:nan:tokens", "consistency:negative:venues", "consistency:negative:execution",
            "consistency:zero:venues:poolparty"} <= got
    s = snapshot()
    s["pools"]["books"]["CBTC"]["CBTC-USDCx"]["asks"].reverse()
    assert keys(sc.check_consistency(s)) == {"consistency:book:kora:CBTC-USDCx"}


# === 5. the collector's own failure fields ========================================================

def test_a_failure_field_is_told_once_it_has_stood_an_hour():
    s = snapshot()
    s["summary"]["pairs_failed"] = ["CBTC"]
    s["execution"]["pairs_failed"] = [{"key": "CBTC", "error": "ValueError: no venue fills $500,000"}]
    s["summary"]["sections_failed"] = ["lp"]
    s["venues"]["venues"][5].update(volume_partial=True, volume_missing_markets=["cETH-eXAU"])
    off = {"SELFCHECK_DAILY": "0"}
    msgs, st = sc.evaluate(sc.run_checks(s), {}, T, off)
    assert msgs == [] and set(st["findings"]) >= {"collector:pairs_failed:CBTC", "collector:sections_failed:lp",
                                                  "collector:volume_partial:kora"}
    msgs, st = sc.evaluate(sc.run_checks(s), st, T + 3600, off)
    (kind, text, told), = msgs
    assert kind == "new" and "The CBTC pair in best execution: published left out: it failed to compute " \
                             "(ValueError: no venue fills $500,000)" in text
    assert "Kora's 24h volume: published $6.1M, without cETH-eXAU" in text
    # gone before its hour: never told, dropped without a word
    s2 = snapshot()
    s2["summary"]["sections_failed"] = ["paper"]
    _, st2 = sc.evaluate(sc.run_checks(s2), {}, T, off)
    msgs, st2 = sc.evaluate(sc.run_checks(snapshot()), st2, T + 3600, off)
    assert msgs == [] and not st2["findings"]


def test_pool_partys_frozen_feed_is_told_once_and_never_again_while_it_lasts():
    s = snapshot()
    s["summary"]["stale_feeds"] = {"poolparty": 1793600760}  # its routes said 2 Nov 06:26 UTC
    off = {"SELFCHECK_DAILY": "0"}
    # named beside every figure it is missing from: nothing published is wrong, nothing to tell
    assert "poolparty" in {x["venue"] for x in s["summary"]["not_read"]}
    assert not [f for f in sc.run_checks(s)["collector"].findings if "stale_feeds" in f.key]
    s["summary"]["not_read"] = []
    (kind, text, _), = sc.evaluate(sc.run_checks(s), {}, T, off)[0]
    assert kind == "new" and "Pool Party's feed: published left out: its own time says 2 Nov 06:26:00 UTC" in text
    st = sc.evaluate(sc.run_checks(s), {}, T, off)[1]
    for h in range(1, 48):  # two days of runs, the feed frozen, some ticks not reading it at all
        snap = snapshot() if h % 3 else s
        msgs, st = sc.evaluate(sc.run_checks(snap), st, T + h * 3600, off)
        assert msgs == []
    # read fresh again: one message
    fresh = snapshot()
    fresh["summary"]["optional_down"] = {}
    fresh["summary"]["not_read"] = []
    msgs, st = sc.evaluate(sc.run_checks(fresh), st, T + 49 * 3600, env={"SELFCHECK_DAILY": "0"})
    (kind, text, _), = msgs
    assert kind == "cleared" and "Pool Party's feed, after" in text


# === telling ====================================================================================

def test_new_standing_and_cleared(tmp_path):
    s = snapshot()
    s["venues"]["spot_priced_share"] = 0.5
    sent = []
    state = tmp_path / "selfcheck.json"
    env = {"SELFCHECK_DAILY": "0"}

    def run(snap, now, ok=True):
        def deliver(text):
            sent.append(text)
            return ok
        orig = sc.load
        sc.load = lambda *a, **k: snap
        try:
            return sc.run(tmp_path, state, now=now, deliver=deliver, env=env)
        finally:
            sc.load = orig
    assert run(s, T, ok=False) == [] and len(sent) == 1  # not delivered: told again next run
    assert json.loads(state.read_text())["findings"]["totals:priced_share"]["told"] is None
    (kind, text, _), = run(s, T + 3600)
    assert kind == "new" and text.startswith("<b>cantonvenues.com self-check: 1 published figure wrong or missing</b>")
    assert text.endswith(wd.ACT) and sc.ACT == wd.ACT and "—" not in text
    assert run(s, T + 7200) == [] and len(sent) == 2  # standing: no reminder
    (kind, text, _), = run(snapshot(), T + 3 * 3600)
    assert kind == "cleared" and text == ("<b>cantonvenues.com self-check: right again</b>\n"
                                          "• The share of spot volume on venues we price, after 3.0 h.")
    st = json.loads(state.read_text())
    assert not st["findings"] and [e["event"] for e in st["history"]] == ["new", "cleared"]
    assert st["checks"]["totals"]["status"] == "pass" and st["checks"]["recompute"]["counts"]["recomputed"] == 26


def test_the_daily_line_says_all_passed_or_what_is_still_open():
    at8 = datetime(2026, 11, 30, 8, 40, tzinfo=UTC).timestamp()
    st: dict = {}
    for h in range(23, 0, -1):
        _, st = sc.evaluate(sc.run_checks(snapshot()), st, at8 - h * 3600, env={"SELFCHECK_DAILY": "0"})
    msgs, st = sc.evaluate(sc.run_checks(snapshot()), st, at8)
    (kind, text, _), = msgs
    assert kind == "daily" and text.startswith(
        "<b>cantonvenues.com self-check</b>: All checks passed in the last 24 h: 24 runs, 624 figures recomputed")
    assert sc.evaluate(sc.run_checks(snapshot()), st, at8 + 3600)[0] == []  # once a day
    s = snapshot()
    s["venues"]["spot_priced_share"] = 0.5
    _, st = sc.evaluate(sc.run_checks(s), st, at8 + 2 * 3600)
    msgs, _ = sc.evaluate(sc.run_checks(s), st, at8 + DAY)
    (kind, text, _), = msgs
    assert kind == "daily" and text.endswith("still open after the last 24 h (3 runs): The share of spot volume "
                                             "on venues we price (since 22.0 h).")
    assert [k for k, _, _ in sc.evaluate(sc.run_checks(s), st, at8 + DAY, env={"SELFCHECK_DAILY": "0"})[0]] == []
    early = datetime(2026, 11, 30, 7, 40, tzinfo=UTC).timestamp()
    assert sc.evaluate(sc.run_checks(snapshot()), {}, early)[0] == []  # before 08 UTC: none


def test_a_check_that_crashes_is_a_finding_and_the_others_run():
    def boom(s):
        raise KeyError("venues")
    checks = (("totals", sc.check_totals), ("coverage", boom), ("recompute", sc.check_recompute))
    s = snapshot()
    s["volume"]["venues"] = [v for v in s["volume"]["venues"] if v["slug"] != "kora"]
    _, st = sc.evaluate(sc.run_checks(s, sc.CHECKS), {}, T, env={})  # the ledger finding, told
    assert "coverage:ledger:kora" in st["findings"]
    results = sc.run_checks(s, checks)
    assert results["recompute"].counts["recomputed"] == 26 and "totals:ledger:day:2026-11-23" in keys(results["totals"])
    msgs, st = sc.evaluate(results, st, T + 3600, env={})
    (kind, text, _), = msgs
    assert "The coverage check: published it stopped: KeyError: 'venues', expected it runs to the end" in text
    assert "coverage:ledger:kora" in st["findings"]  # not judged while it crashed: kept, not cleared
    assert st["checks"]["coverage"]["status"] == "crashed"
    msgs, st = sc.evaluate(sc.run_checks(snapshot()), st, T + 7200, env={})
    (kind, text, _), = msgs
    assert kind == "cleared" and "The coverage check" in text and "Kora in the daily volume ledger" in text


# === the hold on the Monday posts ================================================================

def test_held_names_an_open_finding_about_the_same_card(tmp_path):
    assert sc.held(tmp_path, "weekly", {"t": 5}) is None  # no self-check record: nothing held
    (tmp_path / "selfcheck.json").write_text("{torn")
    assert sc.held(tmp_path, "weekly", {"t": 5}) is None
    finding = {"figure": "Kora on the weekly card", "published": "not counted", "expected": "counted",
               "about": "weekly", "source_t": 5}
    (tmp_path / "selfcheck.json").write_text(json.dumps({"findings": {"coverage:weekly:kora": finding}}))
    assert sc.held(tmp_path, "weekly", {"t": 5}) == "Kora on the weekly card: published not counted, expected counted"
    assert sc.held(tmp_path, "weekly", {"t": 6}) is None  # a newer card: not what was found wrong
    assert sc.held(tmp_path, "weekly", None) is None


def _state(folder, results) -> None:
    _, st = sc.evaluate(results, {}, T, env={})
    (folder / "selfcheck.json").write_text(json.dumps(st))


def test_what_is_wrong_with_the_x_draft_is_told_and_holds_no_post(tmp_path, monkeypatch):
    """31 Dec 2026: the draft's length, filed about the weekly card, would have held the channel's post of 4 Jan."""
    s = snapshot()
    monkeypatch.setattr(xpost, "weekly", lambda w, now: None)
    results = {"coverage": sc.check_coverage(s)}
    (f,) = [f for f in results["coverage"].findings if f.key.startswith("coverage:posts")]
    assert f.key == "coverage:posts:x_unbuilt" and f.about == sc.DRAFT and f.source_t == s["weekly"]["t"]
    (kind, text, told), = [m for m in sc.evaluate(results, {}, T, env={})[0] if m[0] == "new"]
    assert f.key in told and "The Monday X draft: published cannot be built from this card" in text  # the owner hears of it
    assert "do not wait for it" in text and "Visitors see this" not in text and "leave this weekly card out" not in text
    _state(tmp_path, results)
    assert sc.held(tmp_path, "weekly", s["weekly"]) is None
    assert "The Monday X draft" in sc.held(tmp_path, sc.DRAFT, s["weekly"])


def test_what_is_wrong_with_the_cards_figures_holds_as_before(tmp_path, monkeypatch):
    monkeypatch.setattr(xpost, "weekly", lambda w, now: None)  # with the draft's own trouble beside it
    for spoil, key in (
            (lambda s: s["weekly"]["venues"][4]["daily"].__setitem__(0, 64821.0), "coverage:weekly_day:tradecraft"),
            (lambda s: s["weekly"].update(venues=[v for v in s["weekly"]["venues"] if v["slug"] != "kora"]), "coverage:weekly:kora"),
            (lambda s: s["weekly"].update(total_usd=s["weekly"]["total_usd"] * 2), "totals:weekly")):
        s = snapshot()
        spoil(s)
        results = {"totals": sc.check_totals(s), "coverage": sc.check_coverage(s)}
        found = [f for r in results.values() for f in r.findings if f.about == "weekly"]
        assert any(f.key.startswith(key) for f in found), (key, [f.key for f in found])
        text = sc.new_text([vars(f) for r in results.values() for f in r.findings])
        assert "leave this weekly card out" in text and "Visitors see this" in text
        _state(tmp_path, results)
        assert sc.held(tmp_path, "weekly", s["weekly"])


def test_the_collector_holds_the_monday_posts_while_a_finding_covers_the_card(tmp_path, monkeypatch):
    mon = datetime(2026, 11, 30, 9, 5, tzinfo=UTC)
    out = tmp_path / "www"
    (out / "venues" / "temple").mkdir(parents=True)
    card = out / "venues" / "temple" / "card.png"
    card.write_bytes(b"png")
    os.utime(card, (mon.timestamp() - 300, mon.timestamp() - 300))
    head = {"rule": "spot_volume", "title": "The largest spot venue on Canton", "sub": "$19.3M traded in 24 hours"}
    drawn = {"t": mon.timestamp() - 300, "head": head}  # the card on file and its headline (10 Dec 2026)
    (out / "venues" / "published.json").write_text(json.dumps({"venues": {"temple": {**drawn, "card": drawn}}}))
    _, card_doc, _ = week_files()
    (out / "api" / "v1").mkdir(parents=True)
    (out / "api" / "v1" / "weekly.json").write_text(json.dumps(card_doc))
    c = collect.Collector(out)
    asyncio.run(c.http.aclose())
    c.state.mkdir(parents=True, exist_ok=True)
    sent = []

    async def fake(body, photo=None, chat=None, html=True):
        sent.append((body, photo, chat))
        return True
    monkeypatch.setattr(c, "_telegram", fake)

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return mon
    monkeypatch.setattr(collect, "datetime", Fixed)
    monkeypatch.setenv("CONTACT_CHAT_ID", "42")
    finding = {"figure": "Kora on the weekly card", "published": "not counted", "expected": "counted",
               "about": "weekly", "source_t": card_doc["t"], "told": 1}
    (c.state / "selfcheck.json").write_text(json.dumps({"findings": {"coverage:weekly:kora": finding}}))
    (c.state / "channel.json").write_text(json.dumps({"date": "2026-11-29", "posts": []}))
    asyncio.run(c._morning([]))
    assert sent == [] and json.loads((c.state / "channel.json").read_text())["posts"][-1]["sent"] is False
    asyncio.run(c._x_morning([]))
    assert sent[1][0].startswith("Temple (@temple_ny)")  # the next venue's card, not the held week
    # a finding about the X draft's own words: the channel's post goes out, the draft alone is not of this week
    sent.clear()
    (c.state / "selfcheck.json").write_text(json.dumps({"findings": {"coverage:posts:x_unbuilt": {**finding, "about": sc.DRAFT}}}))
    (c.state / "channel.json").write_text(json.dumps({"date": "2026-11-29", "posts": []}))
    (c.state / "x.json").unlink()
    asyncio.run(c._morning([]))
    asyncio.run(c._x_morning([]))
    assert sent[0][1].endswith(f"/weekly/2026-11-29/card.png?v={card_doc['t']}") and sent[2][0].startswith("Temple (@temple_ny)")
    # without the finding the week goes out
    sent.clear()
    (c.state / "selfcheck.json").unlink()
    (c.state / "channel.json").write_text(json.dumps({"date": "2026-11-29", "posts": []}))
    (c.state / "x.json").unlink()
    asyncio.run(c._morning([]))
    asyncio.run(c._x_morning([]))
    assert sent[0][1].endswith(f"/weekly/2026-11-29/card.png?v={card_doc['t']}")
    assert sent[2][0].startswith("Spot volume on Canton venues, 23 to 29 Nov: $171.6M")


# === reading, the unit, the dry run ===============================================================

def test_a_read_among_a_ticks_writes_is_read_again(tmp_path):
    files = tick()
    for name, doc in files.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(doc))
    (tmp_path / "summary.json").write_text(json.dumps({**files["summary"], "t": T - 300}))  # not written yet
    waits = []

    def wait(s):
        waits.append(s)
        (tmp_path / "summary.json").write_text(json.dumps(files["summary"]))
    snap = sc.load(tmp_path, sleep=wait)
    assert waits == [sc.READ_WAIT_S] and snap["summary"]["t"] == T


def test_the_unit_runs_hourly_at_40_and_is_installed_like_the_quote_check():
    timer = (SITE / "deploy" / "canton-venues-selfcheck.timer").read_text()
    assert "OnCalendar=*-*-* *:40:00 UTC" in timer and "Persistent=false" in timer
    unit = (SITE / "deploy" / "canton-venues-selfcheck.service").read_text()
    assert "--out /var/www/canton-venues --state /var/www/canton-venues-state" in unit
    sh = (SITE / "deploy" / "deploy.sh").read_text()
    assert ("systemctl is-enabled canton-venues-selfcheck.timer >/dev/null 2>&1 || "
            "systemctl enable --now canton-venues-selfcheck.timer") in sh
    assert "canton-venues-selfcheck.service" in wd.UNIT_NAMES


def test_the_dry_run_prints_and_keeps_and_sends_nothing(tmp_path):
    api, state = tmp_path / "api", tmp_path / "state"
    api.mkdir()
    state.mkdir()
    s = snapshot()
    s["venues"]["spot_volume_24h_usd"] = 1.0
    for name, doc in s.items():
        (api / f"{name}.json").write_text(json.dumps(doc))
    env = {k: v for k, v in os.environ.items() if k not in ("TELEGRAM_BOT_TOKEN", "CONTACT_CHAT_ID")}
    got = subprocess.run([sys.executable, "selfcheck.py", "--api", str(api), "--state", str(state), "--dry-run"],
                         cwd=SITE, capture_output=True, text=True, env=env, check=True)
    assert "totals: fail" in got.stdout and "recompute: pass" in got.stdout
    assert "The 24h spot volume total (the home page headline): published $1.00" in got.stdout
    assert list(state.iterdir()) == []


def test_a_venue_left_out_is_not_told_as_right_again():
    """29 Dec 2026 16:40 UTC: Rocky and Pool Party were left out and named as not read, and the owner was
    told that Rocky's volume and Pool Party's feed were "right again"."""
    def finding(figure):
        return {"figure": figure, "published": "y", "expected": "z", "where": "w", "since": T, "told": T}
    prev = {"collector:volume_partial:rocky": finding("Rocky's 24h volume"),
            "collector:stale_feeds:poolparty": finding("Pool Party's feed"),
            "totals:priced_share": finding("The priced share")}
    results = {"collector": sc.Result(unread={"rocky", "poolparty"}), "totals": sc.Result()}
    (kind, text, keys), = sc.evaluate(results, {"findings": prev}, T + 7200, {sc.DAILY_ENV: "0"})[0]
    right, left_out = text.split("\n\n")
    assert kind == "cleared" and set(keys) == set(prev)
    assert right == "<b>cantonvenues.com self-check: right again</b>\n• The priced share, after 2.0 h."
    assert left_out.startswith("<b>cantonvenues.com self-check: still not read, now left out</b>\n")
    assert "Rocky's 24h volume" in left_out and "Pool Party's feed" in left_out and "right" not in left_out
    del prev["totals:priced_share"]  # nothing agrees again: the good news is not there at all
    (_, text, _), = sc.evaluate(results, {"findings": prev}, T + 7200, {sc.DAILY_ENV: "0"})[0]
    assert "right again" not in text


def test_the_collector_check_knows_which_venues_are_named_as_not_read():
    s = snapshot()
    s["summary"]["not_read"] = [{"venue": "rocky", "missing": "all"}, {"venue": "edel", "missing": "books"},
                                {"venue": "kora", "missing": "volume"}]
    assert sc.run_checks(s)["collector"].unread == {"rocky", "collector:stale_feeds:rocky",
                                                    "collector:stale_feeds:edel"}


@pytest.mark.parametrize("name", ["new_text", "cleared_text", "daily_text"])
def test_owner_messages_have_no_em_dash(name):
    f = {"figure": "x", "published": "y", "expected": "z", "where": "w", "since": T, "told": T}
    text = {"new_text": lambda: sc.new_text([f]), "cleared_text": lambda: sc.cleared_text([f], T),
            "daily_text": lambda: sc.daily_text({"findings": {}, "runs": [{"t": T, "counts": {}}]}, T)}[name]()
    assert "—" not in text and "–" not in text


# === 2b. the venue pages' Overview ===================================================================

def _overview_site(tmp_path, change=None):
    """A web root whose venue pages venue_pages builds from this tick's files, the API files beside them.
    ``change(data)`` alters what the pages are built from (not the published files)."""
    import venue_pages as vp
    s = snapshot()
    data = {k: copy.deepcopy(s[k]) for k in ("venues", "tokens", "execution", "lp", "perps", "summary", "pools")}
    for row in data["venues"]["venues"]:
        row["note"] = f"{row['name']} note."  # the page's method line; the trimmed tick has none
    data["history"] = copy.deepcopy(s["venue_history"])
    data["ledger"] = copy.deepcopy(s["volume"])  # the published ledger, api/v1/volume.json
    # the venues' own day records the ledger was built from (weekly/days.json)
    data["days"] = {x["slug"]: {str(d["t"]): {"usd": d["usd"], "t": d["t"] + DAY + 7 * 3600} for d in x["days"]
                                if d.get("source") == "venue_day"}
                    for x in s["volume"]["venues"] if x["slug"] in vl.OWN_DAY}
    if change:
        change(data)
    out = tmp_path / "www"
    vp.build(out, data, T)
    api = out / "api" / "v1"
    api.mkdir(parents=True)
    for name, doc in s.items():
        (api / f"{name}.json").write_text(json.dumps(doc))
    return api, out


def _load(api, out):
    return sc.load(api, out, sleep=lambda _: None)


def test_every_venue_pages_overview_shows_what_the_api_publishes(tmp_path):
    pytest.importorskip("PIL")
    api, out = _overview_site(tmp_path)
    r = sc.check_overview(_load(api, out))
    assert not r.findings, [(f.key, f.published, f.expected) for f in r.findings]
    assert r.counts["in_overview"] == 7 and r.counts["compared"] >= 40
    # each figure the API publishes too: a page that shows another is a finding
    page = out / "venues" / "kora" / "index.html"
    text = page.read_text()
    blob = sc.OVDATA.search(text).group(1)
    d = json.loads(blob)
    d["spot"]["volume_24h"] += 1000
    d["spot"]["depth_1pct"] *= 1.01
    d["spot"]["volume_7d"] += 1000
    d["split"]["parts"]["USDCx"] += 5
    page.write_text(text.replace(blob, json.dumps(d)))
    got = keys(sc.check_overview(_load(api, out)))
    assert {"overview:volume_24h:kora", "overview:depth:kora", "overview:volume_7d:kora",
            "overview:split_sum:kora"} <= got
    # the shares of every page add up to 100%
    d["spot"]["share"] += 0.01
    page.write_text(text.replace(blob, json.dumps(d)))
    assert {"overview:share:kora", "overview:shares"} <= keys(sc.check_overview(_load(api, out)))


def test_a_venue_page_written_this_tick_without_its_overview_is_a_finding(tmp_path):
    pytest.importorskip("PIL")
    api, out = _overview_site(tmp_path)
    (out / "venues" / "cantex" / "index.html").write_text("<html>the old stats row</html>")
    s = _load(api, out)
    (f,) = [f for f in sc.check_overview(s).findings if f.key.startswith("overview:missing")]
    assert f.key == "overview:missing:cantex" and f.hold_s == sc.COLLECTOR_HOLD_S
    # the collector named it failed: told once, by the collector check
    s["summary"]["sections_failed"] = ["overview:cantex"]
    assert not [f for f in sc.check_overview(s).findings if f.key.startswith("overview:missing")]
    # a page from before this tick (held by the publish guard) is not judged
    os.utime(out / "venues" / "cantex" / "index.html", (T - 3600, T - 3600))
    assert "overview:missing:cantex" not in keys(sc.check_overview(_load(api, out)))
    # no web root: not judged, kept
    assert "overview:" in sc.check_overview(sc.load(api, sleep=lambda _: None)).keep


def test_a_venue_page_of_another_tick_is_named_as_not_compared_and_its_findings_stand(tmp_path):
    """The server's runs of 7-8 Dec 2026: on 3 of 21 the Overview check compared 49 figures, not 61,
    and said nothing. A page of another tick was passed over in silence, so which venue went unchecked
    was nowhere, and a finding already told about it would have been told as cleared."""
    pytest.importorskip("PIL")
    api, out = _overview_site(tmp_path)
    full = sc.check_overview(_load(api, out))
    page = out / "venues" / "kora" / "index.html"
    text = page.read_text()
    blob = sc.OVDATA.search(text).group(1)
    d = json.loads(blob)
    d["t"] = T - 300
    d["spot"]["volume_24h"] += 1000  # wrong, but of another tick: not this run's to judge
    page.write_text(text.replace(blob, json.dumps(d)))
    r = sc.check_overview(_load(api, out))
    assert not r.findings, keys(r)
    assert r.counts["in_overview"] == full.counts["in_overview"]
    assert r.counts["compared"] < full.counts["compared"] and r.counts["not_compared"] == 1
    (why,) = r.skipped
    assert "Kora" in why and "not compared" in why and sc._stamp(T - 300) in why
    assert "not_compared" not in full.counts and not full.skipped  # every page of the tick: nothing to say
    # a finding told before is not told as cleared by the run that could not look at its page
    told = {"figure": "Kora's 24h volume in its Overview", "published": "$1", "expected": "$2", "where": "",
            "about": None, "source_t": None, "hold_s": 0, "since": T - 7200, "seen": T - 3600, "told": T - 3600}
    messages, state = sc.evaluate({"overview": r}, {"findings": {"overview:volume_24h:kora": told}}, T, env={})
    assert not [m for m in messages if m[0] == "cleared"]
    assert state["findings"]["overview:volume_24h:kora"] == told
    assert state["checks"]["overview"]["skipped"] == [why]


def test_the_seven_days_hold_against_the_ledger_the_page_was_built_from(tmp_path):
    """The server's tick of 30 Nov 2026, 20:36 UTC: the ledger file written at 09:49, the day records
    revised and read since, the page's seven days worked out from them: "Temple's 7-day spot volume:
    published $108.9M, expected $109.4M", and Rocky's "$1.3M, expected $1.3M"."""
    pytest.importorskip("PIL")

    def revised(data):  # records revised after the ledger was written, the venues' own ones gone
        data["days"] = {}
        data["history"]["hourly"]["venues"]["kora"]["spot_volume"][-1] += 250_000
    api, out = _overview_site(tmp_path, revised)
    r = sc.check_overview(_load(api, out))
    assert not r.findings, [(f.key, f.published, f.expected) for f in r.findings]  # the ledger's own figure
    # the page the server built: no ledger, its seven days from the records: told, never quiet
    api, out = _overview_site(tmp_path / "old", lambda data: (revised(data), data.pop("ledger")))
    got = {f.key: f for f in sc.check_overview(_load(api, out)).findings}
    assert {"overview:ledger:temple", "overview:ledger:kora"} <= set(got)
    assert got["overview:ledger:temple"].published == "worked out from the day records, no ledger read"
    # a ledger written since the page was built: waits for the page's next tick, then is a finding
    api, out = _overview_site(tmp_path / "since")
    vol = json.loads((api / "volume.json").read_text())
    vol["t"] = T - 300
    (api / "volume.json").write_text(json.dumps(vol))
    assert not [k for k in keys(sc.check_overview(_load(api, out))) if "ledger" in k]
    vol["t"] = T - 3600
    (api / "volume.json").write_text(json.dumps(vol))
    assert "overview:ledger_stale:temple" in keys(sc.check_overview(_load(api, out)))
    # a ledger no run has rewritten for a whole day
    vol["t"] = T - 27 * 3600
    (api / "volume.json").write_text(json.dumps(vol))
    assert "overview:ledger_age" in keys(sc.check_overview(_load(api, out)))


def test_a_finding_shows_both_figures_where_they_differ():
    assert sc.money_pair(1_315_443.12, 1_343_326.47) == ("$1.32M", "$1.34M")
    assert sc.money_pair(108_947_861.70, 109_397_619.85) == ("$108.9M", "$109.4M")
    assert sc.money_pair(8_867_334.37, 8_864_405.18) == ("$8.87M", "$8.86M")
    assert sc.money_pair(8_867_334.37, 8_862_405.18) == ("$8.87M", "$8.86M")
    assert sc.money_pair(1_302_000.0, 1_298_000.0) == ("$1.302M", "$1.298M")
    assert sc.money_pair(109_397_619.85, 109_397_619.84) == ("$109,397,619.85", "$109,397,619.84")
    assert sc.money_pair(None, 5.0) == ("nothing", "$5.00")


def test_a_venue_we_are_not_reading_has_no_live_chip_and_no_zero_volume_on_its_page(tmp_path):
    """30 Nov 2026: Pool Party's feed had stood still since 2 Nov, the collector had it down, and its kept page
    still said "Live" with $0.00 traded."""
    out = tmp_path / "www"
    listed = [v for v in VENUES if v["rows"][0] in {x["id"] for x in tick()["venues"]["venues"]}]
    live = ('<div class="vhead"><h1>{n}</h1><span class="vst priced">Live</span></div><div class="stats"><div class="stat">'
            '<div class="k">Spot volume, 24h</div><div class="v num">$0.00</div></div></div>')
    for v in listed:
        (out / "venues" / v["slug"]).mkdir(parents=True)
        (out / "venues" / v["slug"] / "index.html").write_text(live.format(n=v["name"]))
    (out / "venues" / "index.html").write_text("".join(f'<a href="/venues/{v["slug"]}/">' for v in listed))
    api = tmp_path / "api"
    api.mkdir()
    snap = snapshot()
    snap["summary"]["stale_feeds"] = {"poolparty": T - 28 * DAY, "rocky:CBTC-USDCX": T - 3600}
    for name, doc in snap.items():
        (api / f"{name}.json").write_text(json.dumps(doc))
    got = keys(sc.check_coverage(sc.load(api, out, sleep=lambda _: None)))
    # Pool Party is down (and its feed frozen): told twice; a venue read with one stale book is read: nothing
    assert {"coverage:page_live:pool-party", "coverage:page_zero:pool-party"} <= got
    assert not [k for k in got if k.startswith(("coverage:page_live", "coverage:page_zero")) and "pool-party" not in k]
    # its page marked as the builder marks it: nothing to tell
    (out / "venues" / "pool-party" / "index.html").write_text(
        '<div class="vhead"><h1>Pool Party</h1><span class="vst down">Not read</span></div><p id="notread">Its '
        'feed stood still.</p><div class="stats"><div class="stat"><div class="k">Spot volume, 24h</div>'
        '<div class="v num unk">unknown</div></div></div>')
    got = keys(sc.check_coverage(sc.load(api, out, sleep=lambda _: None)))
    assert not [k for k in got if k.startswith(("coverage:page_live", "coverage:page_zero"))]
