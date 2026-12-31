"""31 Dec 2026, review cases b3b, f1 and f2: a perps market's funding rate is held against its own last reading, so a rate
written as a percent (100 times over, still under 4% an hour) is shown as unknown; and a fee that changed inside what a fee
can be is taken as before, but the owner hears of it."""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import gaps  # noqa: E402
import guards  # noqa: E402
import venue_overview as vo  # noqa: E402
import watchdog  # noqa: E402

D = Decimal
T0 = 1798718100
TICK = 300
# Ekiden V2 at the recording of 31 Dec 2026, an hour
V2 = {"V2 BTC-USDCx": 1.25e-05, "V2 ETH-USDCx": 1.25e-05, "V2 HYPE-USDCx": 1.25e-05, "V2 CC-USDCx": -1.37e-06}
times = lambda rates, n: {k: v * n for k, v in rates.items()}  # noqa: E731


def _ticks(g: guards.Guards, *readings, start=T0, step=TICK, venue="ekiden", part="V2") -> list[set]:
    out = []
    for i, rates in enumerate(readings):
        g.begin(start + i * step)
        out.append(g.funding(venue, rates, part))
        g.end()
    return out


# --- funding ---

def test_a_rate_written_as_a_percent_is_unknown_until_it_is_back():
    g = guards.Guards({})
    got = _ticks(g, V2, times(V2, 100), times(V2, 100), V2)
    assert got == [set(), set(V2), set(V2), set()]  # CC's, 0.0137% an hour, with the other three


def test_it_does_not_become_the_usual_rate_by_standing():
    g = guards.Guards({})
    assert _ticks(g, V2, *[times(V2, 100)] * 60, step=3600)[-1] == set(V2)  # two and a half days


def test_one_market_alone_is_held_past_any_rate_seen_and_taken_under_it():
    g = guards.Guards({})
    one = lambda x: {**V2, "V2 HYPE-USDCx": x}  # noqa: E731
    # -0.0013% to -0.027% in ten minutes is Ekiden's own HYPE of 31 Dec 2026
    assert _ticks(g, one(-1.344e-05), one(-2.732e-04)) == [set(), set()]
    assert _ticks(g, one(1.25e-05), one(1.25e-03), one(2.7e-04), start=T0 + 900) == [set(), {"V2 HYPE-USDCx"}, set()]


def test_rates_that_cross_zero_or_leave_it_are_taken():
    g = guards.Guards({})
    zero = dict.fromkeys(V2, 0.0)
    assert _ticks(g, zero, V2, times(V2, -1), zero, V2) == [set()] * 5


def test_ekidens_own_two_days_hold_nothing():
    """The steps of its public funding history, 29 to 31 Dec 2026: HYPE's one and CC's four of ten times or more."""
    g = guards.Guards({})
    for was, now in ((-1.344e-05, -2.732e-04), (1.25e-05, -1.948e-04), (1.25e-05, -1.456e-04)):
        for coin in ("V2 HYPE-USDCx", "V2 CC-USDCx"):
            assert _ticks(g, {**V2, coin: was}, {**V2, coin: now}, {**V2, coin: was}) == [set()] * 3


def test_a_whole_venue_down_a_hundred_times_is_unknown_and_its_return_is_not_a_step():
    g = guards.Guards({})
    assert _ticks(g, V2, times(V2, 0.01), V2) == [set(), set(V2), set()]


def test_usual_rates_that_all_moved_at_once_are_taken_after_a_day():
    g = guards.Guards({})
    high, low = dict.fromkeys(V2, 2e-04), dict.fromkeys(V2, 1.25e-05)  # both are rates we have seen there
    got = _ticks(g, high, *[low] * 26, step=3600)
    assert got[1] == set(V2) and got[23] == set(V2) and got[24] == set() and got[-1] == set()


def test_over_four_percent_an_hour_is_unknown_with_nothing_before_it():
    g = guards.Guards({})
    assert _ticks(g, {"BTC-USD": 0.05}, {"BTC-USD": 1e-05}, {"BTC-USD": 0.05}) == [{"BTC-USD"}, set(), {"BTC-USD"}]


def test_a_market_not_read_for_a_day_starts_anew():
    g = guards.Guards({})
    _ticks(g, {"BTC-USD": 1e-05})
    assert _ticks(g, {"BTC-USD": 2e-03}, start=T0 + guards.DAY) == [set()]


def test_the_words_say_what_it_states_and_what_it_said_before():
    g = guards.Guards({})
    _ticks(g, V2)
    g.begin(T0 + TICK)
    g.funding("ekiden", {"V1 BTC-USDCx": 0.0}, "V1")
    g.funding("ekiden", times(V2, 100), "V2")
    x, = g.end()
    line = watchdog._odd_line(x)
    assert "went from 0.00125% to 0.125% an hour on V2 " in line and "4%" not in line and "\u2014" not in line
    e, = [e for e in gaps.build([{"id": "ekiden", "name": "Ekiden", "kind": "Perpetuals", "status": "priced", "volume_24h_usd": 1.0}],
                                T0 + 600, since={}, stale={}, odd=[x]) if e["missing"] == "funding"]
    assert "states for V2 BTC/USDCx and 3 more is far from the last one before it (0.125% an hour, 0.00125% before)" in e["text"]
    assert "which we could not confirm, so they are shown as unknown." in e["text"] and "over 4%" not in e["text"]
    assert e["markets"] == ["BTC-USDCx", "CC-USDCx", "ETH-USDCx", "HYPE-USDCx"]  # so the token pages find it


def test_the_page_says_not_confirmed_of_a_rate_that_is_published():
    row = {"funding_rate": None, "funding_rate_1h": None}
    assert "not published" in vo._funding_text(row)
    held = vo._funding_text({**row, "funding_reported_1h": 0.00125})
    assert "not confirmed" in held and "not published" not in held


# --- fees ---

def _fees(g: guards.Guards, t: int, fees: dict, venue="cantex", stated=True) -> list[dict]:
    g.begin(t)
    for k, x in fees.items():
        assert g.fee(venue, k, k, D(x), stated) == D(x)  # taken at once
    g.end()
    return g.fee_changes()


@pytest.mark.parametrize(("venue", "was", "now"), [("kora", "0.00025", "0.0025"), ("cantex", "0.0005", "0.009"), ("cantex", "0.003", "0")])
def test_a_changed_fee_is_taken_and_told_once(venue, was, now):
    g = guards.Guards({})
    assert _fees(g, T0, {"CC/CBTC": was}, venue) == []
    assert _fees(g, T0 + 300, {"CC/CBTC": now}, venue) == []  # not before it has stood
    changed = _fees(g, T0 + 900, {"CC/CBTC": now}, venue)
    assert changed == [{"venue": venue, "name": "CC/CBTC", "was": float(was), "now": float(now), "t": T0 + 300}]
    out, told = watchdog.fees({"fee_changes": changed}, {}, T0 + 901)
    assert len(out) == 1 and f"{gaps.rate_words(float(was))} is now {gaps.rate_words(float(now))} on 1 market: CC/CBTC." in out[0]
    assert "What to do: check the fee on" in out[0] and "\u2014" not in out[0]
    assert watchdog.fees({"fee_changes": changed}, told, T0 + 1200) == ([], told)
    assert _fees(g, T0 + 300 + guards.ENDED_S, {"CC/CBTC": now}, venue) == []


def test_a_slip_that_is_over_is_not_told():
    g = guards.Guards({})
    for t, x in ((0, "0.0005"), (300, "0.009"), (600, "0.0005")):
        _fees(g, T0 + t, {"CC/CBTC": x})
    assert _fees(g, T0 + 3000, {"CC/CBTC": "0.0005"}) == []


def test_the_same_fee_written_otherwise_and_our_own_stand_in_are_no_change():
    g = guards.Guards({})
    _fees(g, T0, {"CC/CBTC": "0.0005"})
    assert _fees(g, T0 + 900, {"CC/CBTC": "0.00050"}) == []
    _fees(g, T0 + 1200, {"CC/CBTC": "0.00025"}, stated=False)
    assert _fees(g, T0 + 2400, {"CC/CBTC": "0.00025"}, stated=False) == []
    _fees(g, T0 + 2700, {"CC/CBTC": "0.0005"})  # the venue's own again: nor is that a change
    assert _fees(g, T0 + 3600, {"CC/CBTC": "0.0005"}) == []


def test_a_venue_that_changed_every_fee_is_one_message():
    g = guards.Guards({})
    pools = [f"CC/T{i}" for i in range(9)]
    _fees(g, T0, dict.fromkeys(pools, "0.0005"))
    _fees(g, T0 + 300, dict.fromkeys(pools, "0.0015"))
    summary = {"t": T0 + 900, "status": "ok", "fee_changes": _fees(g, T0 + 900, dict.fromkeys(pools, "0.0015"))}
    text, state = watchdog.check(summary, {}, datetime.fromtimestamp(T0 + 901, UTC))
    assert text.count("changed its trading fee") == 1 and "0.05% is now 0.15% on 9 markets: " in text and "and 3 more" in text
    assert watchdog.check(summary, state, datetime.fromtimestamp(T0 + 1201, UTC))[0] is None


# --- through the collector ---

def test_the_collector_says_a_changed_fee_and_uses_it(tmp_path, monkeypatch):
    import dataclasses

    from test_guards_2026_12_30 import _two
    monkeypatch.setattr(guards, "FEE_SETTLES_S", 0)
    out = _two(tmp_path, monkeypatch, {"pool_states": lambda ps: [dataclasses.replace(p, fee=D("0.009")) for p in ps]})
    assert {p["fee"] for p in out["lp"]["pools"] if p["venue"] == "cantex"} == {0.009}
    assert {(x["venue"], x["was"], x["now"]) for x in out["summary"]["fee_changes"]} == {("cantex", 0.003, 0.009)}
    assert "odd" not in out["summary"] or not [x for x in out["summary"]["odd"] if x["kind"] == "fee"]


def test_the_collector_shows_a_rate_a_hundred_times_over_as_not_confirmed(tmp_path, monkeypatch):
    import dataclasses
    from types import SimpleNamespace

    from test_accuracy_batch1 import _tick
    from test_ekiden_versions_2026_12_30 import V2 as TICKERS
    from test_ekiden_versions_2026_12_30 import _rows, _side, _versions
    tick = None
    for rate in ("0.000002", "0.0002"):  # each ten minutes, as Ekiden states it
        sides = [_side(*(dataclasses.replace(t, funding_rate=D(rate)) for t in TICKERS)), _side()]
        for x in sides:
            x.reads["markets"] = [SimpleNamespace(symbol=t.symbol, funding_interval_minutes=10) for t in TICKERS]
        before, tick = tick, _tick(tmp_path, monkeypatch, optional={"ekiden": _versions(sides[1], sides[0])})
    assert {x["funding_rate_1h"] for x in _rows(before)} == {1.2e-05} and not any("funding_reported_1h" in x for x in _rows(before))
    assert [(x["funding_rate"], x["funding_rate_1h"], x["funding_reported_1h"]) for x in _rows(tick)] == [(None, None, 0.0012)] * 2
    said, = [x for x in tick["summary"]["not_read"] if x["missing"] == "funding"]
    assert "(0.12% an hour, 0.0012% before)" in said["text"]
