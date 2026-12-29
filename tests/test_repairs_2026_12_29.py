"""What Rocky's standing books (28 Dec 2026 07:20 UTC on) had put into our records, taken out once and said."""

from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "examples" / "canton_venues"))

import channel  # noqa: E402
import repairs  # noqa: E402
import spread_study  # noqa: E402
import venue_history  # noqa: E402

A, B = repairs.STILL["rocky"]
NOW = B + 600


def test_the_window_is_the_time_the_books_stood():
    assert not repairs.standing("rocky", A - 1) and repairs.standing("rocky", A) and not repairs.standing("rocky", B)
    assert not repairs.standing("temple", A) and not repairs.standing(None, A)


def test_prices_and_premiums_of_the_window_are_redone_once():
    h = {"t": [A - 300, A, A + 300, B], "usd": {"CBTC": [100.0, 102.0, 103.0, 100.0], "CC": [1.0, 1.0, 1.0, 1.0]},
         "premium": {"CBTC": [0.0, 0.02, 0.03, 0.0]}}
    data = {"t": [A], "usd": {"CBTC": [101.0]}}
    assert repairs.prices(h, NOW, data) and not repairs.prices(h, NOW, data)
    assert h["usd"]["CBTC"] == [100.0, 101.0, None, 100.0]  # no other book read: blank, not the old price
    assert h["premium"]["CBTC"][:2] == [0.0, pytest.approx(0.01)] and h["premium"]["CBTC"][2] is None
    assert h["usd"]["CC"] == [1.0] * 4
    (said,) = h["corrections"]
    assert said["keys"] == ["CBTC"] and "without Rocky" in said["text"]
    assert not repairs.prices({"t": [], "usd": {}, "premium": {}}, NOW, data)


def _desk():
    fill = {"side": "buy", "edge_bps": 5.0, "extra_usd": 1.0}
    trip = {"token": "CBTC", "net_usd": 10.0}
    return {"router": {"n": 9, "extra_usd": 50.0, "by_venue": {"rocky": 3, "temple": 6},
                       "fills": [{**fill, "venue": "rocky", "other": "temple", "t": A + 600},
                                 {**fill, "venue": "temple", "other": "kora", "t": A + 900}]},
            "arb": {"since": 7, "pnl_usd": 100.0, "open": [],
                    "trades": [{**trip, "buy_on": "rocky", "sell_on": "temple", "t": A + 600},
                               {**trip, "buy_on": "kora", "sell_on": "temple", "t": A + 900}]},
            "pnl": [[A - 300, 40.0, 60.0], [A + 300, 45.0, 80.0], [A + 900, 50.0, 100.0]]}


def test_the_paper_desk_loses_what_it_booked_on_a_standing_price():
    d, data = _desk(), {"desk": {"since": 7, "until": A + 300, "orders": [[A, "rocky", 2.0]], "trips": [[A, 20.0]]}}
    other = copy.deepcopy(d) | {"arb": {**d["arb"], "since": 8}}
    assert not repairs.desk(other, NOW, data) and "corrections" not in other  # not our record
    assert repairs.desk(d, NOW, data) and not repairs.desk(d, NOW, data)
    r, a = d["router"], d["arb"]
    assert (r["n"], r["extra_usd"], r["by_venue"], len(r["fills"]), r["window"]) == (7, 47.0, {"rocky": 1, "temple": 6}, 1, 1)
    assert a["pnl_usd"] == 70.0 and [x["buy_on"] for x in a["trades"]] == ["kora"]
    assert d["pnl"] == [[A - 300, 40.0, 60.0], [A + 300, 43.0, 60.0], [A + 900, 47.0, 70.0]]  # never a jump
    assert "2 trips ($30) and 2 router orders ($3)" in d["corrections"][0]["text"]
    assert not repairs.desk({"router": {}, "arb": {}, "pnl": []}, NOW, data)


def test_the_data_behind_the_correction_is_whole():
    import json
    d = json.loads(repairs.DATA.read_text())
    assert len(d["t"]) == 398 and all(repairs.any_standing(t) for t in d["t"][1:])
    assert set(d["usd"]) == {"CBTC", "EXAU", "CHYPE", "BETH"} and {len(v) for v in d["usd"].values()} == {398}


def test_spread_alerts_through_the_standing_venue_leave_the_feed():
    feed = [{"t": A + 5, "kind": "route", "key": "a", "text": "CBTC: buy on Rocky, sell on Temple, $27,808 nets $53.10."},
            {"t": A + 5, "kind": "route", "key": "b", "text": "CBTC: buy on Cantex, sell on Temple, $126 nets $0.73."},
            {"t": A - 5, "kind": "route", "key": "c", "text": "CBTC: buy on Rocky, sell on Temple, $100 nets $0.60."}]
    s = {"feed": feed}
    assert repairs.alerts(s, NOW) and not repairs.alerts(s, NOW)
    assert [x["key"] for x in s["feed"]] == ["b", "c"] and s["corrections"][0]["withdrawn"] == 1


def test_a_past_reading_names_the_books_it_leaves_out():
    r = {"t": A + 5, "books": {"CBTC": {"CBTC-USDCX": {"venue": "rocky"}, "CBTC/USDCx": {"venue": "temple"}},
                               "MOD": {"MOD-USDM1": {"venue": "rocky"}}}}
    got = repairs.reading(r)
    assert got["books"] == {"CBTC": {"CBTC/USDCx": {"venue": "temple"}}} and len(r["books"]) == 2
    assert [x["venue"] for x in got["not_read"]] == ["rocky"] and "had not changed since" in got["not_read"][0]["text"]
    assert repairs.reading({**r, "t": B})["books"] == r["books"] and repairs.reading(None) is None


def test_no_hour_run_or_zero_of_the_window_is_used():
    assert spread_study.prune([{"v": 5, "start": A + 60, "top": []}, {"v": 5, "start": B, "top": []}]) == [
        {"v": 5, "start": B, "top": []}]
    h = {"hourly": {"t": [A, B], "venues": {"rocky": {"spot_volume": [0.0, 0.0]}}}}
    assert venue_history.drop_misread(h) == 1 and h["hourly"]["venues"]["rocky"]["spot_volume"] == [None, 0.0]
    t0 = max(A, channel.EXEC_SINCE)
    row = [channel.EXEC_PAIR, "sell", 1000, "rocky", 1.0, "rocky", 1.0]
    hours = [{"t": t0 + i * 3600, "rows": [row], "venues": {channel.EXEC_PAIR: ["rocky", "temple"]},
              "read": ["rocky", "temple"], "network_fee": {}} for i in range(30)]
    assert channel.execution_stats(hours) is None  # every one of them compared a standing price
