"""The 30 Nov 2026 audit of the public posts (docs/2026-11-30-audit/B-posts-findings.md): each fix,
with the case that went wrong before it."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

# appended, not inserted: PYTHONPATH decides which copy of the example is tested
sys.path.append(str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import alerts as al  # noqa: E402
import channel  # noqa: E402
import publish_guard as pg  # noqa: E402
import venue_history as vh  # noqa: E402
import volume_ledger as vl  # noqa: E402
import weekly as wk  # noqa: E402
import xpost  # noqa: E402

WED = datetime(2026, 11, 25, 9, 5, tzinfo=UTC)
NOW = int(WED.timestamp())
CHECKED = {"tradecraft", "cantex", "temple", "rocky", "kora"}
SPOT = {"rule": "spot_volume", "title": "The largest spot venue", "sub": "$4.3M traded in the last 24 hours"}


def _entry(t: int, head: dict) -> dict:
    """A published.json entry whose card was drawn with its head, when it was accepted (10 Dec 2026)."""
    return {"t": t, "head": head, "card": {"t": t, "head": head}}


# === 1. an old headline is not posted as current ===========================

def test_a_headline_accepted_long_ago_is_not_posted_as_current():
    # Rocky down for three days keeps its last accepted head in published.json
    pub = {"venues": {"rocky": _entry(NOW - 3 * 86400, SPOT)}}
    cards = {"rocky": NOW - 3 * 86400}
    assert channel.venue_post(pub, 0, cards, CHECKED, now=NOW) == (None, 0)
    assert xpost.venue(pub, 0, cards, CHECKED, now=NOW) == (None, 0)
    # the same head drawn five minutes ago goes out
    pub["venues"]["rocky"] = _entry(NOW - 300, SPOT)
    post, _ = xpost.venue(pub, 0, {"rocky": NOW - 300}, CHECKED, now=NOW)
    assert post.text.startswith("Rocky (@Rocky_exchange): the largest spot venue.")
    # a card file drawn long before its recorded card is not that card
    assert channel.venue_post(pub, 0, {"rocky": NOW - 3 * 3600}, CHECKED, now=NOW) == (None, 0)
    # a card without its time cannot be shown current, nor an entry with no card recorded
    assert channel.venue_post({"venues": {"rocky": {"t": NOW - 300, "head": SPOT, "card": {"head": SPOT}}}}, 0,
                              {"rocky": NOW - 300}, CHECKED, now=NOW) == (None, 0)
    assert channel.venue_post({"venues": {"rocky": {"t": NOW - 300, "head": SPOT}}}, 0, {"rocky": NOW - 300},
                              CHECKED, now=NOW) == (None, 0)
    # the collector passes no time: the clock is read
    t = int(time.time())
    fresh = {"venues": {"rocky": _entry(t - 60, SPOT)}}
    assert channel.venue_post(fresh, 0, {"rocky": t - 60}, CHECKED)[0] is not None
    old = {"venues": {"rocky": _entry(t - 3600, SPOT)}}
    assert channel.venue_post(old, 0, {"rocky": t - 3600}, CHECKED)[0] is None
    # the X draft falls back the same way: no current venue, nothing
    src = {"now": WED, "published": {"venues": {"rocky": _entry(NOW - 86400, SPOT)}}, "card_v": cards}
    assert xpost.build("venue", src, {}, CHECKED) is None


# === 2 and 3. best-price shares ============================================

def _sample(h: int, best: str, venues=("temple", "tradecraft", "poolparty"), read=None, n=168) -> dict:
    s = {"t": NOW - 3600 * (n - 1 - h), "venues": {"USDCX": list(venues)},
         "rows": [["USDCX", "buy", 1000, best, 5.0, best, 5.0]]}
    if read is not None:
        s["read"] = sorted(read)
    return s


def test_checks_won_by_an_unchecked_venue_stay_in_the_count(monkeypatch):
    monkeypatch.setattr(channel, "EXEC_SINCE", 0)
    # the audit's case: Pool Party best in half the $1K checks, Temple and Tradecraft a quarter each.
    # It posted "Temple 50%, Tradecraft 50%"; the named shares rest on unchecked quotes: no row, no post
    s = [_sample(h, "poolparty" if h % 2 else ("temple" if h % 4 == 0 else "tradecraft"), n=40) for h in range(40)]
    assert channel.execution_stats(s, CHECKED) is None
    assert channel.execution_post(s, CHECKED) is None and xpost.execution(s, CHECKED) is None
    # a small remainder: every share over all checks, the rest said without a name
    s = [_sample(h, "poolparty" if h < 2 else "temple" if h < 26 else "tradecraft", n=40) for h in range(40)]
    st = channel.execution_stats(s, CHECKED)
    assert st["rows"][0][1] == [("temple", 60.0), ("tradecraft", 35.0), ("other", 5.0)]  # was 63% and 37%
    post = channel.execution_post(s, CHECKED)
    assert "<b>$1K</b>: Temple 60% of the time, Tradecraft 35%, other venues 5%." in post.html
    assert "Pool Party" not in post.html
    assert "Venues are named only when their quotes passed today's check; the rest are counted as other venues." \
        in post.html
    x = xpost.execution(s, CHECKED)
    assert "$1K: @temple_ny 60%, @TradecraftFi 35%, other venues 5%" in x.text and "PoolParty" not in x.text


def test_an_hour_without_a_venue_that_always_competes_is_not_counted(monkeypatch):
    monkeypatch.setattr(channel, "EXEC_SINCE", 0)
    trio = ("temple", "tradecraft", "cantex")
    s = []
    for h in range(168):
        if 50 <= h < 60:  # Temple's book unread: Tradecraft "won" those hours
            s.append(_sample(h, "tradecraft", venues=("tradecraft", "cantex")))
        else:
            s.append(_sample(h, "temple", venues=trio))
    st = channel.execution_stats(s, CHECKED)
    assert st["hours"] == (158, 168) and st["rows"][0][1] == [("temple", 100.0)]
    post = channel.execution_post(s, CHECKED)
    assert "checked every hour; 158 of 168 hours counted, the rest missed a venue's prices." in post.html
    assert "(158 of 168 hours counted)" in xpost.execution(s, CHECKED).reply
    # ``read`` where a sample has it: Temple read but quoting nothing is a real hour, Temple unread is not
    s = []
    for h in range(168):
        if 50 <= h < 60:
            s.append(_sample(h, "tradecraft", venues=("tradecraft", "cantex"), read=trio))
        elif 60 <= h < 65:
            s.append(_sample(h, "tradecraft", venues=("tradecraft", "cantex"), read=("tradecraft", "cantex")))
        else:
            s.append(_sample(h, "temple", venues=trio, read=trio))
    st = channel.execution_stats(s, CHECKED)
    assert st["hours"] == (163, 168)
    assert [(v, round(p, 1)) for v, p in st["rows"][0][1]] == [("temple", 93.9), ("tradecraft", 6.1)]


def test_a_venue_unread_at_the_start_of_the_week_has_not_joined(monkeypatch):
    monkeypatch.setattr(channel, "EXEC_SINCE", 0)
    # Temple unread for the first 50 hours: it read "Temple joined the comparison on ..."
    s = [_sample(h, "temple" if h >= 50 else "tradecraft",
                 venues=("tradecraft", "cantex") + (("temple",) if h >= 50 else ())) for h in range(168)]
    assert channel.execution_stats(s, CHECKED)["joined"] == []
    assert "joined the comparison" not in channel.execution_post(s, CHECKED).html
    # absent for the first four days: it did join (Kora, 23 Nov 2026)
    s = [_sample(h, "kora" if h >= 100 and h % 2 else "temple",
                 venues=("temple", "tradecraft") + (("kora",) if h >= 100 else ())) for h in range(168)]
    assert [v for v, _, _ in channel.execution_stats(s, CHECKED)["joined"]] == ["kora"]


# === 4. pegs ===============================================================

def _pegs_history(col):
    ts = [NOW - 300 * i for i in range(7 * 288)][::-1]
    return {"t": ts, "premium": {"USDCX": col(len(ts))}}


TOKENS = [{"key": "USDCX", "symbol": "USDCx", "liquidity_usd": 2e6}]


def test_a_coin_that_slipped_never_reads_100_and_a_short_read_is_not_a_week():
    def slipped(n):
        col = [0.001] * n
        col[500:506] = [-0.012] * 6  # 30 minutes off the peg in a week: 2,010 of 2,016 inside
        return col
    h = _pegs_history(slipped)
    post = channel.pegs_post(h, TOKENS, {"USDCX": "USDCx"}, NOW)
    assert "USDCx: within 0.5% of $1 99.7% of the time, furthest −1.20% held 30 min" in post.html
    assert xpost.pegs(h, TOKENS, {"USDCX": "USDCx"}, NOW).text.endswith("USDCx 99.7%, furthest −1.20% for 30 min")
    assert channel.peg_share(1.0) == "100%" and channel.peg_share(0.99999) == "99.9%"
    assert channel.peg_share(0.987) == "98%" and channel.peg_share(0.0) == "0%"

    def nine_hours(n):  # readable for 9 hours of the week: not "last 7 days"
        return [None] * (n - 108) + [0.001] * 108
    assert channel.pegs_stats(_pegs_history(nine_hours), TOKENS, {}, NOW) is None

    def spread_out(n):  # six off readings five hours apart, unreadable between: not "held 30 min"
        col = [0.001] * n
        for k in range(6):
            col[300 + 60 * k] = -0.012
            col[301 + 60 * k:300 + 60 * (k + 1)] = [None] * 59
        return col
    st = channel.pegs_stats(_pegs_history(spread_out), TOKENS, {}, NOW)
    assert abs(st["stable"][0][2]) <= channel.PEG_BAND

    # a coin read from its last method step on says since when, as the outside prices do
    h = _pegs_history(lambda n: [0.001] * n)
    h["steps"] = [{"t": NOW - 3 * 86400, "premium": True, "keys": ["USDCX"]}]
    since = datetime.fromtimestamp(NOW - 3 * 86400, UTC).strftime("%-d %b")
    assert f"USDCx (since {since}): within 0.5% of $1 100% of the time" in \
        channel.pegs_post(h, TOKENS, {"USDCX": "USDCx"}, NOW).html


# === 5 and 6. the spread study =============================================

def test_the_study_prices_with_the_quote_checks_pair_fees_and_lists_them(tmp_path):
    import collect
    import spread_study
    from cantonvenues.core.models import Instrument

    c = collect.Collector(tmp_path / "out")
    collect.write_json(c.state / "quote_check.json", {"t": int(time.time()), "cantex_fee_cc": {"USDCX": "3.45"}})
    state = SimpleNamespace(symbol_a="CC", symbol_b="USDCx", token_a=Instrument(admin="DSO::1220", id="Amulet"),
                            token_b=Instrument(admin="usdc::1220", id="USDCx"),
                            reserve_a=Decimal("4000000"), reserve_b=Decimal("480000"), fee=Decimal("0.003"))

    async def ret(value):
        return value

    async def fails():
        raise OSError("502")

    async def reserve_venues(books, cx):
        return None

    c.cantex.pool_states = lambda: ret([state])
    c.tradecraft.pool_states = fails
    c.tradecraft.pools = lambda: ret([])
    c.optional = {}
    c._reserve_venues = reserve_venues
    c._rocky_spot = lambda books, cc_usd, usdcx: ret(({}, {}, None))
    c._temple_spot = lambda books, usdcx: ret(({}, {}, None, None))

    async def go():
        try:
            return await spread_study.sample(c)
        finally:
            await c.http.aclose()
    try:
        s = asyncio.run(go())
        assert s["fees"]["cantex"]["pairs_cc"] == {"CC/USDCX": 3.45}  # not the stand-in 1.10 CC
        assert s["unread"] == ["tradecraft"]
        s2 = {**s, "routes": [("X:cantex>temple", 5.0, 900.0, "fp", ("cantex:CC/X", "temple:CC/X"))]}
        run = spread_study.run_record([s2] * 3, 20, 0)
        assert list(run)[-1] == "fees_used" and run["fees_used"] == [s["fees"]] and run["v"] == 5
    finally:
        spread_study.m.PAIR_FEE_CC.clear()


def test_a_failed_read_does_not_split_an_episode_and_one_pool_is_taken_once():
    import spread_study

    def s(t, routes, unread=()):
        return {"t": t, "routes": routes, "unread": list(unread)}
    spread = ("X:cantex>tradecraft", 50.0, 1000.0, "fp")
    # a $50 spread standing ten samples, Tradecraft's read failing on two of them: one episode, $50
    samples = [s(20 * k, [] if k in (3, 6) else [spread], ["tradecraft"] if k in (3, 6) else ())
               for k in range(10)]
    out = spread_study.summarize(samples, 20)
    assert out["episodes"] == 1 and out["capture_usd"] == 50.0 and out["median_life_s"] == 200
    # gone while every venue was read: it closed
    out = spread_study.summarize([s(0, [spread]), s(20, []), s(40, [spread])], 20)
    assert out["episodes"] == 2
    # two trips through one Cantex pool cannot both be taken: the better one counts
    a = ("X:cantex>tradecraft", 50.0, 1000.0, "fa", ("cantex:CC/X", "tradecraft:CC/X"))
    b = ("X:cantex>poolparty", 40.0, 1000.0, "fb", ("cantex:CC/X", "poolparty:CC/X"))
    other = ("Y:cantex>tradecraft", 10.0, 500.0, "fc", ("cantex:CC/Y", "tradecraft:CC/Y"))
    out = spread_study.summarize([s(0, [a, b, other]), s(20, [a, b, other])], 20)
    assert out["episodes"] == 2 and out["capture_usd"] == 60.0


# === 7. the publish guard ==================================================

def test_a_figure_coming_back_is_checked_against_its_last_value(tmp_path):
    g = pg.PublishGuard(tmp_path / "published.json")
    t = 1_800_000_000
    g.accept("kora", {"spot_volume": 5e6, "tvl": 2e6}, {"rule": "spot_volume"}, t)
    for k in range(1, 4):  # its volume read fails: held, then the missing level is confirmed
        why = g.check("kora", {"spot_volume": None, "tvl": 2e6}, t + 300 * k)
    assert why is None
    g.accept("kora", {"spot_volume": None, "tvl": 2e6}, {"rule": "tvl"}, t + 900)
    # back with one market in the wrong unit: 100x its last value is held, not published at once
    why = g.check("kora", {"spot_volume": 5e8, "tvl": 2e6}, t + 1200)
    assert why and "spot_volume 5,000,000 -> 500,000,000" in why
    # back at a plausible level: published
    assert g.check("kora", {"spot_volume": 5.5e6, "tvl": 2e6}, t + 1500) is None
    # still missing is not a jump again
    assert g.check("kora", {"spot_volume": None, "tvl": 2e6}, t + 1500) is None
    # a tile that appears again is held the same way
    g.accept("temple", {"depth": 4e5}, {"rule": "tvl"}, t)
    g.accept("temple", {}, {"rule": "tvl"}, t + 300)
    assert g.check("temple", {"depth": 9e7}, t + 600)


# === 8. the weekly card ====================================================

DAY = 86400
END = 1791331200  # 2026-10-07 00:00 UTC
START = END - 7 * DAY
DAYS = [START + n * DAY for n in range(7)]


def test_tradecrafts_own_day_wins_over_our_reading_as_documented():
    h = {"daily": {"tradecraft": {"source": "tradecraft", "t": END + 7 * 3600,
                                  "points": [[t, 200_000.0] for t in DAYS]}},
         "hourly": {"t": [t + DAY + 25 * 60 for t in DAYS], "venues": {"tradecraft": {"spot_volume": [150_000.0] * 7}}}}
    figs, _ = wk.day_figures(h, {}, "tradecraft")
    assert set(figs.values()) == {(200_000.0, "tradecraft")}
    # a day its record lacks falls back to our reading, and says so
    h["daily"]["tradecraft"]["points"].pop(3)
    w = wk.week(h, END + 7 * 3600)
    tc = next(v for v in w["venues"] if v["slug"] == "tradecraft")
    assert tc["src"] == ["tradecraft"] * 3 + ["reading"] + ["tradecraft"] * 3
    # weekly.json and volume.json give the same figure for every day
    ledger = vl.venue_days(h, {}, "tradecraft", DAYS)
    assert [r["usd"] for r in ledger] == tc["daily"]
    # the ledger counts a day of Tradecraft's history only from a read after it closed, as the card does
    h["daily"]["tradecraft"]["t"] = END - 600
    assert vl.venue_days(h, {}, "tradecraft", DAYS)[-1]["source"] == "venue_24h"


def test_a_reading_far_under_the_venues_other_days_is_no_figure():
    # Rocky's candles failed for one day; its broken 24-hour counter read $740 for a $1.45M day
    cache = {"rocky": {str(t): {"usd": 1.45e6, "t": END + 7 * 3600} for t in DAYS if t != DAYS[2]},
             "temple": {str(t): {"usd": 30e6, "t": END + 7 * 3600} for t in DAYS}}
    vols = [1.4e6] * 7
    vols[2] = 740.0
    h = {"daily": {}, "hourly": {"t": [t + DAY + 25 * 60 for t in DAYS], "venues": {"rocky": {"spot_volume": vols}}}}
    w = wk.week(h, END + 7 * 3600, cache)
    assert "rocky" not in [v["slug"] for v in w["venues"]]
    assert any(x["slug"] == "rocky" and "2 Oct" in x["why"] for x in w["left_out"])
    # a real reading fills the day
    vols[2] = 1.3e6
    w = wk.week(h, END + 7 * 3600, cache)
    rocky = next(v for v in w["venues"] if v["slug"] == "rocky")
    assert rocky["src"][2] == "reading" and rocky["daily"][2] == 1.3e6


def test_the_0020_run_waits_for_the_reading_of_the_day_that_just_closed(tmp_path):
    cache = {"temple": {str(t): {"usd": 30e6, "t": END + 600} for t in DAYS}}
    ts = [t + DAY + 25 * 60 for t in DAYS[:-1]] + [END - 600]  # no sample after midnight yet
    h = {"daily": {}, "hourly": {"t": ts, "venues": {"kora": {"spot_volume": [6e6] * 7}}}}
    w = wk.week(h, END + 20 * 60, cache)
    assert [x["slug"] for x in w["pending"]] == ["kora"] and not w["left_out"]
    assert wk.build(tmp_path, h, END + 20 * 60, None, cache) is None
    assert not (tmp_path / "api" / "v1" / "weekly.json").exists()
    # the sample comes at 00:50: the next run counts Kora
    h["hourly"] = {"t": ts + [END + 50 * 60], "venues": {"kora": {"spot_volume": [6e6] * 8}}}
    w = wk.build(tmp_path, h, END + 70 * 60, None, cache)
    assert "kora" in [v["slug"] for v in w["venues"]]
    assert json.loads((tmp_path / "api" / "v1" / "weekly.json").read_text())["left_out"] == []
    # the window passed with no sample at all: left out, as before
    h["hourly"] = {"t": ts, "venues": {"kora": {"spot_volume": [6e6] * 7}}}
    assert [x["slug"] for x in wk.week(h, END + 6 * 3600, cache)["left_out"]] == ["kora"]


# === 9. alerts =============================================================

def test_a_loud_peg_needs_two_readings_in_a_row_for_the_channel():
    peg = al.Alert("peg:USDCB:below", "peg", "USDC.B is −1.20% off", "<b>USDC.B</b>", loud=True)
    state, site = {}, {"active": []}
    t = 10 * 86400
    assert al.fire(site, [peg], t) == [peg]  # the site's feed: at once
    assert al.channel(state, [peg], t) == []  # one five-minute reading: not the channel's
    assert al.channel(state, [], t + 300) == []
    assert al.channel(state, [peg], t + 600) == []
    assert al.channel(state, [peg], t + 900) == [peg]  # two in a row
    # two readings far apart are not in a row
    state = {}
    al.channel(state, [peg], t)
    assert al.channel(state, [peg], t + 2 * 3600) == []
    # a route alert still goes at once
    route = al.Alert("route:X:cantex", "route", "x", "x", loud=True)
    assert al.channel({}, [route], t) == [route]


# === 10. a corrupt line in the hourly execution history ====================

def test_a_line_cut_short_does_not_stop_the_posts(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(channel, "EXEC_SINCE", 0)
    path = tmp_path / (WED.strftime("%Y-%m-%d") + ".jsonl")
    good = [json.dumps(_sample(h, "temple", venues=("temple",), n=30)) for h in range(30)]
    path.write_text("\n".join(good[:10] + ['{"t": 17949', "42"] + good[10:]) + "\n")
    with caplog.at_level(logging.WARNING, logger="venues.channel"):
        samples = channel.read_exec(tmp_path, NOW)
    assert len(samples) == 30 and "2 unreadable line(s)" in caplog.text
    assert channel.execution_post(samples, CHECKED) is not None


# === 11. wording ===========================================================

def test_x_says_what_the_share_is_of_and_no_best_price_rests_on_an_assumed_fee(monkeypatch):
    monkeypatch.setattr(channel, "EXEC_SINCE", 0)
    s = [_sample(h, "temple", venues=("temple", "tradecraft"), n=30) for h in range(30)]
    text = xpost.execution(s, CHECKED).text
    assert "Share of hourly buy and sell checks:" in text and "Share of hours" not in text
    # Pool Party's network fee is assumed (model.NETWORK_FEE): its best-price headline is not posted. Kora's
    # was until 1 Dec 2026; it is observed now (none per trade, its validator pays), so its claim stands
    head = {"rule": "best_count", "title": "Best price on 19 of 32 CC trades at $1K",
            "sub": "Pool fees, price impact and network fees included"}
    pub = {"venues": {"pool-party": _entry(NOW - 60, head), "tradecraft": _entry(NOW - 60, head)}}
    cards = {"pool-party": NOW - 60, "tradecraft": NOW - 60}
    v, _ = channel.pick_venue(pub, 0, cards, CHECKED, NOW)
    assert v["slug"] == "tradecraft"  # measured fee: its claim stands
    assert channel.pick_venue({"venues": {"pool-party": pub["venues"]["pool-party"]}}, 0, cards, CHECKED, NOW) == (None, 0)
    kora = {"venues": {"kora": _entry(NOW - 60, head)}}
    assert channel.pick_venue(kora, 0, {"kora": NOW - 60}, CHECKED, NOW)[0]["slug"] == "kora"


# === 12. Tradecraft's day record ===========================================

def test_a_short_tradecraft_read_does_not_lower_a_complete_day():
    day = END - DAY
    full = [(day + 3600 * k, 1000.0) for k in range(24)]
    state = {}
    vh.set_daily(state, "tradecraft", "tradecraft", vh.hourly_to_days([full, full]), END + 600)
    assert state["daily"]["tradecraft"]["points"] == [[day, 48_000.0]]
    # one pool missing from a later read: the day it covers less of keeps its fuller figure
    vh.set_daily(state, "tradecraft", "tradecraft", vh.hourly_to_days([full]), END + 4200)
    assert state["daily"]["tradecraft"]["points"] == [[day, 48_000.0]]
    # a null hour in one pool: the same
    holed = [(t, None if k == 5 else v) for k, (t, v) in enumerate(full)]
    vh.set_daily(state, "tradecraft", "tradecraft", vh.hourly_to_days([full, holed]), END + 7800)
    assert state["daily"]["tradecraft"]["points"] == [[day, 48_000.0]]
    # as full a read with a lower figure is a correction, and a fuller one wins
    lower = [(t, 900.0) for t, _ in full]
    vh.set_daily(state, "tradecraft", "tradecraft", vh.hourly_to_days([lower, full]), END + 9000)
    assert state["daily"]["tradecraft"]["points"] == [[day, 45_600.0]]
    vh.set_daily(state, "tradecraft", "tradecraft", vh.hourly_to_days([full, full, full]), END + 9600)
    assert state["daily"]["tradecraft"]["points"] == [[day, 72_000.0]]
    assert json.loads(json.dumps(state))["daily"]["tradecraft"]["cover"] == {str(day): 72}
