"""26 Dec 2026: Tradecraft's V7 pools (concentrated liquidity) on the site. The fixture is one live reading of its
public API: all 26 pools, the 8 with liquidity and 64 of its own quotes, some for more than the pool holds."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import channel  # noqa: E402
import market_archive  # noqa: E402
import model as m  # noqa: E402
import quotecheck  # noqa: E402
import selfcheck as sc  # noqa: E402
import venue_history as vh  # noqa: E402
import venue_overview as vo  # noqa: E402
from test_accuracy_batch1 import CC_I, INST, _tick, _Venue  # noqa: E402

from cantonvenues.core.models import Instrument  # noqa: E402
from cantonvenues.core.venue import VenueRequestError  # noqa: E402
from cantonvenues.venues.tradecraft_v7 import ConcentratedPool, TradecraftV7, parse_pool, parse_ticks  # noqa: E402

D = Decimal
LIVE = json.loads((Path(__file__).parent / "data" / "tradecraft_v7_2026_12_26.json").read_text())
ROWS = {r["ammId"]: r for r in LIVE["pools"]}
POOLS = {i: parse_pool(ROWS[i], parse_ticks(q["seed"]["effect"]["newPool"])) for i, q in LIVE["quotes"].items()}
CASES = [(i, side == "a_in", x) for i, q in LIVE["quotes"].items() for side in ("a_in", "b_in") for x in q[side]]


def _pool(name: str) -> ConcentratedPool:
    return next(p for i, p in POOLS.items() if i.startswith(f"TC {name} "))


@pytest.mark.parametrize(("pool_id", "a_in", "x"), CASES)
def test_our_price_is_the_venues_own_quote(pool_id, a_in, x):
    took, got = POOLS[pool_id].fill(a_in, D(x["in"]))
    assert float(got) == pytest.approx(float(x["credit"]), rel=1e-9)
    assert float(took) == pytest.approx(float(x["debit"]), rel=1e-9)
    # a size the pool cannot take whole is not filled, as on an order book
    whole = D(x["remaining"]) == 0
    assert (POOLS[pool_id].out(a_in, D(x["in"])) > 0) is whole


@pytest.mark.parametrize(("pool_id", "a_in", "x"), CASES)
def test_the_self_check_prices_it_alike_by_a_method_of_its_own(pool_id, a_in, x):
    o = m.cl_to_json(POOLS[pool_id], "A", "B")
    took, got = sc.cl_take(o, "A" if a_in else "B", D(x["in"]))
    assert float(got) == pytest.approx(float(x["credit"]), rel=1e-9)
    assert float(took) == pytest.approx(float(x["debit"]), rel=1e-9)
    if D(x["remaining"]) == 0:
        assert float(sc.cl_needs(o, "A" if a_in else "B", got)) == pytest.approx(float(x["in"]), rel=1e-9)


def test_liquidity_over_every_price_is_the_constant_product_and_a_narrow_range_is_not():
    a, b = Instrument("x", "A"), Instrument("y", "B")
    wide = ConcentratedPool("w", a, b, D(2), D(1000), ((-600000, D(1000)), (600000, D(-1000))), D("0.003"))
    assert float(wide.depth_b()) == pytest.approx(float(m.cp_depth_usd(D(2000))), rel=1e-9)
    # MOD/USDXLR's liquidity thins out inside 1% of its price: one range carried on says $13.3K, it trades $8.5K
    mod = _pool("MOD/USDXLR")
    assert float(m.cp_depth_usd(mod.liquidity * mod.sqrt_price)) == pytest.approx(13269, rel=1e-3)
    assert float(mod.depth_b()) == pytest.approx(8465, rel=1e-3)


@pytest.mark.parametrize("pool_id", list(POOLS))
def test_a_pool_read_back_from_pools_json_is_the_same_pool(pool_id):
    p = POOLS[pool_id]
    back = m.cl_from_json(json.loads(json.dumps(m.cl_to_json(p, "A", "B"))))
    assert (back.ranges, back.fee, back.extra_fee, back.extra_in_a) == (p.ranges, p.fee, p.extra_fee, p.extra_in_a)
    ra, rb = m.cl_reserves(p)  # the site's two reserves carry its price and its depth
    assert float(rb / ra) == pytest.approx(float(p.mid), rel=1e-12)
    assert float(m.cp_depth_usd(rb)) == pytest.approx(float(p.depth_b()), rel=1e-9)
    o = m.cl_to_json(p, "A", "B") | {"usd": float(p.holdings[0] * p.mid + p.holdings[1])}
    assert sc.cl_depth_1pct(o) == pytest.approx(float(p.depth_b()), rel=1e-6)
    assert sc.cl_depth_1pct(o, 2.0) == pytest.approx(2 * float(p.depth_b()), rel=1e-6)


class _Api:
    """The recorded API; ``moved`` makes the first list of pools disagree with the quotes for one pool."""

    def __init__(self, moved: str = "", always: bool = False):
        self.moved, self.always, self.lists = moved, always, 0

    async def _get(self, path, params=None):
        if path == "/v7/pools":
            self.lists += 1
            wrong = self.always or self.lists == 1
            return [r | {"liquidity": "1.0"} if wrong and self.moved and r["ammId"].startswith(f"TC {self.moved} ") else r
                    for r in LIVE["pools"]]
        a, b = path.split("/")[-2:]
        return next(q["seed"] for i, q in LIVE["quotes"].items()
                    if (ROWS[i]["instrument1"]["id"], ROWS[i]["instrument2"]["id"]) == (a.replace("%2F", "/"), b))


def test_a_pool_caught_between_two_states_is_asked_again_and_left_out_when_it_stays_so():
    got, failed = asyncio.run(TradecraftV7(_Api("SOLx/cXAU")).pools())
    assert len(got) == 8 and failed == []
    got, failed = asyncio.run(TradecraftV7(_Api("SOLx/cXAU", always=True)).pools())
    assert len(got) == 7 and [i.split(" #")[0] for i in failed] == ["TC SOLx/cXAU"]


def test_the_operator_fee_reads_under_either_spelling():
    i = next(i for i, r in ROWS.items() if (r["operatorFeeSource"] or {}).get("tag") == "OperatorFeeSingleInstrument" and i in POOLS)
    source = ROWS[i]["operatorFeeSource"]
    documented = {"tag": source["tag"], "value": source["Value"]}
    assert parse_pool(ROWS[i] | {"operatorFeeSource": documented}, POOLS[i].ticks) == POOLS[i]


def test_a_fee_shape_never_seen_is_refused_not_guessed():
    i = next(iter(POOLS))
    ticks = POOLS[i].ticks
    for change in ({"operatorFeeSource": {"tag": "OperatorFeeOther"}}, {"orderFee": "1.0"},
                   {"orderFee": {"instrument1Amount": "0.1", "instrument2Amount": "0"}}):  # the documented shape
        with pytest.raises((VenueRequestError, ArithmeticError)):
            parse_pool(ROWS[i] | change, ticks)


# --- through a whole collector tick ------------------------------------------------------------------

def _wide(a: Instrument, b: Instrument, price: str, liq: str, name: str) -> ConcentratedPool:
    return ConcentratedPool(f"TC {name} #1 CL7", a, b, D(price).sqrt(), D(liq), ((-600000, D(liq)), (600000, -D(liq))), D("0.003"))


CNTN = Instrument("agent::1", "CNTN")
# by the venue's id: its own 24h figures, one of them of a pool that holds nothing any more
V7_VOLS = {"TC CNTN/USDCx #1 CL7": {"1d": D("2500.5")}, "TC cETH/USDM1 #1 CL7": {"1d": D(0)},
           "TC CC/CBTC #1 CL7": {"1d": D(4000)}, "TC CC/GONE #9 CL7": {"1d": D(7)}}


@pytest.fixture
def v7_tick(tmp_path, monkeypatch):
    import collect
    pools = [_wide(CNTN, INST["USDCx"], "1.28", "50000", "CNTN/USDCx"),
             # cETH at $1,500 against USDM1, and CBTC against CC beside Cantex's own CC/CBTC pool
             _wide(INST["cETH"], INST["USDM1"], "1500", "900", "cETH/USDM1"),
             _wide(CC_I, INST["CBTC"], "0.0000014", "2000", "CC/CBTC")]
    real = collect.Collector.tick

    async def tick(self):
        self.tradecraft = _Venue(pool_states=[], pools=[], v7_pools=(pools, ["TC HANDL/MOD #7 CL7"]), v7_volumes_usd=V7_VOLS)
        self.slow["tc_volume"], self.sources["tc_volume"] = {"TC HANDL/MOD LP": 1000.0}, int(time.time())
        return await real(self)
    monkeypatch.setattr(collect.Collector, "tick", tick)
    return _tick(tmp_path, monkeypatch)


def test_a_token_only_a_v7_pool_trades_is_listed_at_its_price(v7_tick):
    row = next(t for t in v7_tick["tokens"]["tokens"] if t["key"] == "CNTN")
    assert row["symbol"] == "CNTN" and row["price_usd"] == pytest.approx(1.28, rel=1e-6)
    (pool,) = row["other_pools"]
    assert (pool["pair"], pool["version"], pool["volume_24h_usd"]) == ("CNTN/USDCx V7", "V7", 2500.5)
    assert row["depth_1pct_usd"] == pytest.approx(float(m.cp_depth_usd(D(50000) * D("1.28").sqrt())), rel=1e-4)
    assert row["traded_24h"] is True and row["volume_24h_usd"] == 2500.5


def test_v7_pools_reach_routes_prices_and_tables_under_their_own_name(v7_tick):
    cl = {o["pair"]: o for o in v7_tick["pools"]["cl_pools"]}
    assert set(cl) == {"CNTN/USDCX V7", "CETH/USDM1 V7", "CC/CBTC V7"}
    assert not any("V7" in str(o) for o in v7_tick["pools"]["other_pools"])  # old readers price every row there
    lp = {x["pair"]: x for x in v7_tick["lp"]["other_pools"]}
    assert lp["CC/CBTC V7"]["version"] == "V7" and lp["CC/CBTC V7"]["depth_1pct_usd"] > 0
    pair = next(p for p in v7_tick["execution"]["pairs"] if p["key"] == "CBTC")
    assert any((r["out"].get("tradecraft") or 0) > 0 for r in pair["rows"])
    hops = m.venue_hops(v7_tick["pools"])["tradecraft"]
    assert {(h.a, h.b) for h in hops} == {("CNTN", "USDCX"), ("CETH", "USDM1"), ("CC", "CBTC")}


def test_a_pool_that_would_not_read_is_named(v7_tick):
    assert "tradecraft_v7:TC HANDL/MOD" in v7_tick["summary"]["sections_failed"]


def test_the_venues_volume_is_v4_and_v7_together(v7_tick):
    row = next(x for x in v7_tick["venues"]["venues"] if x["id"] == "tradecraft")
    assert row["volume_24h_usd"] == pytest.approx(1000 + 2500.5 + 4000 + 7) and "volume_scope" not in row
    lp = {x["pair"]: x["volume_24h_usd"] for x in v7_tick["lp"]["other_pools"] if x.get("version")}
    assert lp == {"CNTN/USDCx V7": 2500.5, "cETH/USDM1 V7": 0.0, "CC/CBTC V7": 4000.0}
    cbtc = next(t for t in v7_tick["tokens"]["tokens"] if t["key"] == "CBTC")
    assert next(x for x in cbtc["other_pools"] if x["pair"] == "CC/CBTC V7")["volume_24h_usd"] == 4000.0


def _collector(tmp_path):
    import collect
    c = collect.Collector(tmp_path)
    asyncio.run(c.http.aclose())
    return c


def test_with_v7_unread_the_total_is_v4s_and_says_so(tmp_path):
    c, now = _collector(tmp_path), int(time.time())
    c.slow.update(tc_volume={"TC CC/X LP": 100.0}, tc_v7_volume={"TC A/B #1 CL7": 50.0})
    c.sources.update(tc_volume=now, tc_v7_volume=now)

    def row():
        return next(v for v in c._venues(1e6, None, [], now)["venues"] if v["id"] == "tradecraft")
    assert row()["volume_24h_usd"] == 150.0 and "volume_scope" not in row()
    c.sources["tc_v7_volume"] = now - 2 * 3600
    assert row()["volume_24h_usd"] == 100.0 and row()["volume_scope"] == "V4 pools only"
    c.sources.update(tc_volume=now - 2 * 3600, tc_v7_volume=now)  # V7's alone would read as the venue's
    assert row()["volume_24h_usd"] is None and "volume_scope" not in row()


def test_a_failed_or_partial_v7_read_never_passes_for_a_fresh_one(tmp_path):
    c = _collector(tmp_path)
    c.tc_v7 = [_wide(CNTN, INST["USDCx"], "1.28", "50000", "CNTN/USDCx"), _wide(CC_I, INST["CBTC"], "1", "2", "CC/CBTC")]
    c.tradecraft = _Venue(v7_volumes_usd={"TC CNTN/USDCx #1 CL7": {"1d": D(5)}, "TC CC/CBTC #1 CL7": {"1d": None}})
    asyncio.run(c._tc_v7_volume())
    assert c.slow["tc_v7_volume"] == {"TC CNTN/USDCx #1 CL7": 5.0} and "tc_v7_volume" not in c.sources
    c.tradecraft = _Venue(v7_volumes_usd={"TC CNTN/USDCx #1 CL7": {"1d": D(6)}, "TC CC/CBTC #1 CL7": {"1d": D(0)}})
    asyncio.run(c._tc_v7_volume())
    assert c.sources.pop("tc_v7_volume") >= time.time() - 5
    c.vol_seen["tc7"].clear()  # a pool Tradecraft cannot value is an answer: unknown itself, the others stand
    c.tradecraft = _Venue(v7_volumes_usd={"TC CNTN/USDCx #1 CL7": {"1d": D(6)}, "TC CC/CBTC #1 CL7": {}})
    asyncio.run(c._tc_v7_volume())
    assert c.sources.pop("tc_v7_volume") >= time.time() - 5 and c.slow["tc_v7_volume"] == {"TC CNTN/USDCx #1 CL7": 6.0}

    class Down:
        async def v7_volumes_usd(self):
            raise VenueRequestError("503")
    c.tradecraft = Down()
    asyncio.run(c._tc_v7_volume())
    assert "tc_v7_volume" not in c.sources and c.slow["tc_v7_volume"]["TC CNTN/USDCx #1 CL7"] == 6.0


def test_the_venues_answer_reads_as_dollars_and_no_number_is_none():
    class Api:
        def __init__(self, raw):
            self.raw = raw

        async def _get(self, path, params=None):
            assert path == "/v7/volume"
            return self.raw
    live = json.loads((Path(__file__).parent / "data" / "tradecraft_v7_volume_2026_12_26.json").read_text())
    got = asyncio.run(TradecraftV7(Api(live)).volumes_usd())
    assert len(got) == 26 and set(got) == set(ROWS)
    assert float(sum(v["1d"] for v in got.values())) == pytest.approx(71685.68, abs=0.01)
    odd = asyncio.run(TradecraftV7(Api([{"ammId": "x", "volumeUsd": {"1d": None, "2d": -1, "3d": "n/a", "7d": "2.5"}}])).volumes_usd())
    assert odd == {"x": {"1d": None, "2d": None, "3d": None, "7d": D("2.5")}}
    unrated = asyncio.run(TradecraftV7(Api([{"ammId": "x", "volumeUsd": None}, {"ammId": "y", "volumeUsd": {"1d": 3}}])).volumes_usd())
    assert unrated == {"x": {}, "y": {"1d": D(3)}}
    for bad in ({"error": "x"}, [{"ammId": "x"}], ["x"], [{"ammId": "x", "volumeUsd": 5}]):
        with pytest.raises(VenueRequestError):
            asyncio.run(TradecraftV7(Api(bad)).volumes_usd())


DAY = 1798243200  # 26 Dec 2026, 00:00 UTC


def test_a_day_takes_its_v7_volume_once_from_the_reading_after_midnight():
    hours = [[DAY + h * 3600, 10.0] for h in range(24)]
    state: dict = {}

    def v4_read():
        days = vh.with_v7(state, vh.hourly_to_days([hours]))
        vh.set_daily(state, "tradecraft", "tradecraft", days, DAY + 86400 + 600)
        vh.set_market_days(state, "tradecraft", "tradecraft", vh.pool_days([hours], ["CC/X"], days), DAY + 86400 + 600)
    v4_read()
    assert not vh.record_v7_day(state, DAY + 86400 + 7200, {"A/B V7": 5.0})  # too late to stand for the day
    assert vh.record_v7_day(state, DAY + 86400 + 900, {"A/B V7": 5.5, "C/D V7": 0.0})
    assert not vh.record_v7_day(state, DAY + 86400 + 1200, {"A/B V7": 9.0})
    for _ in range(2):  # the V4 history is read again every hour for a week
        assert state["daily"]["tradecraft"]["points"] == [[DAY, 245.5]]
        assert state["market_days"]["tradecraft"]["days"][str(DAY)] == {"CC/X": 240.0, "A/B V7": 5.5}
        v4_read()
    late: dict = {}  # the V7 reading first, the V4 hours after it
    assert vh.record_v7_day(late, DAY + 86400 + 60, {"A/B V7": 5.5})
    assert list(vh.with_v7(late, vh.hourly_to_days([hours]))) == [[DAY, 245.5]]


def test_the_self_check_recomputes_a_tick_with_v7_pools(v7_tick):
    for check in (sc.check_recompute,):
        assert [f for f in check(v7_tick).findings if "tradecraft" in str(f).lower()] == []


def test_a_big_pool_prices_the_token_whose_own_pools_hold_nothing(tmp_path, monkeypatch):
    """26 Dec 2026: SOLx has two V7 pools, against USDXLR ($43K, says $60.5, Coinbase $60.1) and against cXAU ($254K),
    whose own pools hold $32 and read $4,707 with gold at $3,614. Weighed by the pool alone SOLx came out at $75.7."""
    import collect
    c = collect.Collector.__new__(collect.Collector)
    c.other_pools, c.cc_at, c.cc_usd_last = [], {}, D("0.09")
    solx, xlr, xau = Instrument("s", "SOLx"), Instrument("x", "USDXLR"), Instrument("g", "cXAU")
    for p, a, b in ((_wide(solx, xlr, "60", "27000", "SOLx/USDXLR"), "SOLx", "USDXLR"),
                    (_wide(solx, xau, "0.01666", "9000", "SOLx/cXAU"), "SOLx", "cXAU")):
        c._other("tradecraft", a, b, *m.cl_reserves(p), None, fee=p.fee, cl=p)
    direct = {"USDXLR": [(D(1), D(700))], "CXAU": [(D(4707), D("0.16"))]}
    monkeypatch.setattr(collect.Collector, "_direct_quotes", lambda self, sym, *a: list(direct.get(sym, [])))
    out = c._with_other_pools({"USDXLR": D(1), "CXAU": D(4707)}, {}, D("0.09"), {})
    assert float(out["SOLX"]) == pytest.approx(60, rel=0.001)
    assert float(out["CXAU"]) == pytest.approx(60 / 0.01666, rel=0.001)
    assert float(out["USDXLR"]) == pytest.approx(1, rel=0.001)  # not told its own price back through SOLx


def test_the_self_check_recomputes_the_venues_depth_with_its_v7_pools(v7_tick):
    usd = {t["key"]: t["price_usd"] for t in v7_tick["tokens"]["tokens"]} | {"CC": v7_tick["pools"]["cc_usd"]}
    rows = [x for x in v7_tick["lp"]["other_pools"] if x.get("version")]
    lp = {"other_pools": [x | {"depth_1pct_usd": None} for x in rows]}  # so nothing falls back on our own figure
    depth = sc._venue_depths({"cl_pools": v7_tick["pools"]["cl_pools"]}, lp, None, usd)[0]["tradecraft"]
    assert len(rows) == 3 and depth == pytest.approx(sum(x["depth_1pct_usd"] for x in rows), rel=1e-4)


def test_v7_failing_leaves_the_v4_pools(tmp_path, monkeypatch):
    import collect
    real = collect.Collector.tick

    async def down():
        raise ConnectionError("503")

    async def tick(self):
        self.tradecraft = _Venue(pool_states=[], pools=[], v7_pools=lambda: down())
        return await real(self)
    monkeypatch.setattr(collect.Collector, "tick", tick)
    got = _tick(tmp_path, monkeypatch)
    assert "tradecraft_v7" in got["summary"]["sections_failed"] and got["tokens"]["tokens"]
    assert next(x for x in got["venues"]["venues"] if x["id"] == "tradecraft")["status"] == "priced"


def test_a_card_reads_the_v7_pool_not_its_v4_namesake():
    p = _pool("MOD/USDXLR")
    cl = {"venue": "tradecraft", "pair": "MOD/USDXLR V7", **m.cl_to_json(p, "MOD", "USDXLR"), "usd": 9656.0}
    v4 = {"venue": "tradecraft", "a": "MOD", "b": "USDXLR", "ra": "50000", "rb": "60000", "formula": "tradecraft", "fee": "0.003"}
    lp = {"other_pools": [{"venue": "tradecraft", "pair": "MOD/USDXLR", "tvl_usd": 110000.0},
                          {"venue": "tradecraft", "pair": "MOD/USDXLR V7", "version": "V7", "tvl_usd": 9656.0,
                           "depth_1pct_usd": 8464.8}]}
    big, v7 = vo.venue_pools({"pools": {"other_pools": [v4], "cl_pools": [cl]}, "lp": lp}, {"MOD": 1.0, "USDXLR": 1.0}, 0.09)["tradecraft"]
    assert big["res"][0][0] == 50000 and v7["res"][0][0] == pytest.approx(4828, rel=1e-3)
    assert v7["depth1"] == 8464.8 and (v7["a"], v7["b"]) == ("MOD", "USDXLR")
    assert v7["cost_sell_bps"] == pytest.approx(33.7, abs=5) and v7["line"].startswith("1 MOD = 1")


def test_the_archive_keeps_the_v7_pools():
    doc = {"t": 1, "cc_usd": 0.09, "pools": {}, "cl_pools": [{"pair": "A/B V7"}]}
    assert market_archive.reading(doc, [], {})["cl_pools"] == [{"pair": "A/B V7"}]


def test_a_v7_trade_off_the_venues_quote_is_named_without_a_dollar_size():
    row = {"venue": "tradecraft_v7", "trade": "CC->RIZE V7", "size_usd": None, "share": 0.01, "amount_in": 176.43, "ours": 1.0,
           "venue_quote": 2.0, "gap_bp": -5000.0, "ok": False}
    doc = quotecheck.summarise([row], {}, {}, 1)
    assert doc["venues"]["tradecraft_v7"]["status"] == "gap"
    assert "CC-&gt;RIZE V7 176.43" in quotecheck._failure("tradecraft_v7", doc["venues"]["tradecraft_v7"], [row])


def test_a_price_claim_waits_for_both_of_tradecrafts_checks():
    def named(v7):
        v = {"tradecraft": {"status": "ok"}, "cantex": {"status": "ok"}} | ({"tradecraft_v7": {"status": v7}} if v7 else {})
        return channel.checked_venues({"t": 1000, "venues": v}, 1000)
    assert "tradecraft" in named("ok") and "tradecraft_v7" not in named("ok") and "tradecraft" in named(None)
    assert named("gap") == set()
