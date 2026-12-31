"""A 24h volume we cannot confirm is in no figure (31 Dec 2026). Until then a jump of over three times was shown and
counted with a note beside it ("$17.55B" on the home page for Temple's volume 1,000 times over) and the note went after a
day whatever had happened. Now the last confirmed figure is counted for an hour, then none; the venue's second route is
asked at once; and the doubt ends on a condition: that route agrees, the figure comes back, or the owner accepts it.
Every figure here is made up."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import collect  # noqa: E402
import crosscheck  # noqa: E402
import gaps  # noqa: E402
import guards as g  # noqa: E402
import selfcheck  # noqa: E402
import venue_overview as vo  # noqa: E402
import watchdog  # noqa: E402
import weekly  # noqa: E402
from test_accuracy_batch1 import _tick  # noqa: E402
from test_kora_trusd_2026_12_29 import VOLUME, _kora  # noqa: E402

D = Decimal
T0 = int(datetime(2026, 12, 30, 12, 0, tzinfo=UTC).timestamp())
KORA = {"CC-USDCx": 1e6, "eXAU-trUSD": 5e6, "CBTC-trUSD": 3e6}
WEEK = [8e6, 9e6, 7e6, 8.5e6, 9.5e6, 9e6, 8e6]


def _x(m: dict, f: float, *only: str) -> dict:
    return {k: v * f if not only or k in only else v for k, v in m.items()}


class World:
    """One venue read every five minutes; ``theirs`` is what its second route answers (None: nothing)."""

    def __init__(self, venue: str = "kora", second: bool = True, state: dict | None = None, **kw):
        self.x, self.venue, self.second, self.kw, self.t = g.Guards(state), venue, second, kw, T0

    def read(self, markets: dict | None, theirs: dict | None = None, *, usd: float | None = None, wait: int = 300, **kw):
        self.t += wait
        self.x.begin(self.t)
        usd = sum(markets.values()) if usd is None and markets is not None else usd
        self.asked = self.x.volume(self.venue, usd, markets, second=self.second, **{**self.kw, **kw})
        if self.asked is not None:
            self.x.hear(self.venue, None if theirs is None else sum(theirs.values()), theirs, "its own candles")
        self.x.volume_said(self.venue)
        self.counted = self.x.counted(self.venue)
        found = self.x.end()
        return found[0] if found else None

    @property
    def ended(self) -> list[str]:
        return [x["how"] for x in self.x.state["ended"]]


# --- the quiet world ---

def test_a_volume_that_moves_by_trading_raises_nothing_and_asks_nobody():
    w = World(daily=WEEK)
    for i in range(300):  # a day and more, up by a half and down again
        f = 1 + 0.4 * abs((i % 200) - 100) / 100
        assert w.read(_x(KORA, f)) is None and w.asked is None and w.counted is None
    assert not w.ended and "odd" not in w.x.state["volume"]["kora"]


@pytest.mark.parametrize("second", [True, False])
def test_a_small_venue_or_a_small_market_makes_no_noise(second):
    w = World("cardiv", second=second)
    assert w.read({"A": 9_000.0, "B": 0.0}) is None and w.read({"A": 40_000.0, "B": 0.0}) is None  # one trade
    w = World(second=second)
    w.read({**KORA, "D": 1_000.0})
    assert w.read({**KORA, "D": 45_000.0}) is None


def test_a_venue_with_no_second_route_is_doubted_later_since_that_takes_it_out():
    """Ekiden, December 2026: $1K, $96K, $134K, $39K a day, one trade each time."""
    w = World("ekiden", second=False)
    for v in (1_000.0, 96_000.0, 39_000.0, 200_000.0, 60_000.0):
        assert w.read({"BTC": v}, wait=3600) is None
    w = World("oneswap", second=False)
    w.read({"A": 4e5, "B": 3e5})
    assert w.read({"A": 11e5, "B": 9e5}) is None  # 2.9 times
    assert World("kora").read(KORA) is None


# --- what starts a doubt ---

@pytest.mark.parametrize("f", [1000, 2.9, 1.6, 0.34, 0.0])
def test_a_step_is_asked_of_the_second_route_and_counted_in_nothing_until_it_agrees(f):
    w = World()
    w.read(KORA)
    x = w.read(_x(KORA, f), theirs=KORA)
    assert w.asked == set()  # the whole venue
    assert (x["was"], x["now"], x["counted"], x["heard"]) == (9e6, pytest.approx(9e6 * f), 9e6, {"usd": 9e6, "source": "its own candles"})
    assert w.counted["usd"] == 9e6 and w.counted["markets"] == KORA


def test_small_steps_that_add_up_are_held_against_the_last_confirmed_and_the_last_week():
    w = World(second=False, daily=WEEK)
    seen = [w.read(_x(KORA, 1.4 ** i)) for i in range(6)]  # no step over 1.4 times
    assert [bool(x) for x in seen] == [False, False, False, False, True, True]  # 3.8 times a day of last week's
    assert seen[4]["edge"] == max(WEEK) and w.counted["usd"] == pytest.approx(9e6 * 1.4 ** 3)


def test_a_first_reading_and_one_after_a_gap_are_held_against_the_last_week():
    first = World(daily=WEEK)
    x = first.read(_x(KORA, 1000), theirs=KORA)
    assert x["edge"] == 9.5e6 and x["counted"] is None and first.counted["usd"] is None  # nothing confirmed to count
    gap = World(daily=WEEK)
    gap.read(KORA)
    assert gap.read(_x(KORA, 1000), theirs=KORA, wait=4 * 3600)["counted"] is None  # the last one is too old to stand in
    assert World().read(_x(KORA, 1000)) is None  # a venue we have no record of: nothing to hold it against


def test_a_market_is_held_against_its_own_last_days_when_there_is_no_last_reading():
    days = {"market_daily": {k: [v] * 5 for k, v in KORA.items()}, "daily": WEEK}
    w = World(second=False, **days)
    x = w.read(_x(KORA, 9, "CC-USDCx"))
    assert x["names"] == ["CC-USDCx"] and w.counted["missing"] == ["CC-USDCx"] and w.counted["usd"] == 8e6


def test_a_quiet_venue_is_asked_about_only_where_asking_is_free():
    low = _x(KORA, 0.4)
    assert World(daily=WEEK).read(low, theirs=low) is None  # asked and agreed at once: nobody hears of it
    w = World(second=False, daily=WEEK)
    assert w.read(low) is None and w.asked is None


def test_one_market_of_twenty_times_is_caught_inside_a_total_that_moved_little():
    pools = {"A": 2e5, "B": 3e5, "C": 2e5}
    w = World("oneswap", second=False, names={"A": "cSOL/TUSDT"})
    w.read(pools)
    x = w.read(_x(pools, 9, "A"))
    assert x["names"] == ["cSOL/TUSDT"] and (x["was"], x["now"], x["counted"]) == (2e5, 18e5, 2e5)
    assert w.counted["usd"] == 7e5 and w.counted["markets"] == pools and not w.counted["missing"]
    assert w.read({**_x(pools, 9, "A"), "B": 3.1e5}) and w.counted["usd"] == 7.1e5  # the others go on being read


def test_a_doubt_on_most_of_a_venue_is_a_doubt_on_all_of_it():
    w = World()
    w.read(KORA)
    assert "names" not in w.read(_x(KORA, 1.7, "eXAU-trUSD"), theirs=KORA)
    assert w.asked == set()


def test_markets_gone_from_a_list_are_a_fall_and_markets_renamed_are_not():
    w = World("oneswap", second=False)
    pools = {"A": 4e5, "B": 2e5, "C": 1e5}
    w.read(pools)
    x = w.read({"C": 1e5})
    assert x and w.counted["usd"] == 7e5
    w = World()
    w.read(KORA)
    renamed = {k.replace("trUSD", "USDK"): v for k, v in KORA.items()}  # Temple's from USDCx to USDC, 29 Dec 2026
    assert w.read(renamed) is None and w.read(renamed) is None and w.x.state["volume"]["kora"]["m"] == renamed
    w = World()
    w.read(KORA)
    more = {**renamed, "eXAU-USDK": 5e9}
    assert w.read(more, theirs=KORA)["counted"] == 9e6  # but not one a thousand times over under the new name
    w = World("temple")
    w.read(KORA)  # a new quote token we cannot value: the venue's stated total holds, the markets do not
    assert w.read({"CC-USDCx": 1e6}, usd=9e6, part={"markets": ["CBTC-USD1", "eXAU-USD1"]}) is None


def test_a_reading_that_lacks_a_market_is_compared_on_the_markets_that_answered():
    w = World()
    w.read(KORA)
    rest = {k: v for k, v in KORA.items() if k != "eXAU-trUSD"}
    part = {"markets": ["eXAU-trUSD"]}
    assert w.read(rest, part=part) is None  # it reads lower because one did not answer
    assert w.read(KORA) is None  # and higher when that is back
    w.read(rest, part=part)
    x = w.read(_x(rest, 1000), part=part, theirs=KORA)
    assert x["counted"] == 4e6 and w.counted["part"] == part
    w = World("ekiden", second=False)
    w.read({"V1 BTC": 1e5, "V2 BTC": 2e6})
    assert w.read({"V2 BTC": 2e6}, part={"scope": "V2 alone"}) is None
    assert w.read({"V2 BTC": 2e9}, part={"scope": "V2 alone"})["counted"] == 2e6


def test_a_total_stated_on_its_own_route_is_held_apart_from_its_pools():
    """Cantex: the venue states one figure, its tickers the pools'."""
    pools = {"CC/CBTC": 1e6, "CC/eXAU": 5e5}
    w = World("cantex", apart=True)
    w.read(pools, usd=1.5e6)
    assert w.read(pools, usd=1.5e5, theirs=pools)["counted"] == 1.5e6
    w = World("cantex", apart=True)
    w.read(pools, usd=1.5e6)
    x = w.read(_x(pools, 9, "CC/eXAU"), usd=1.5e6)
    assert x["names"] == ["CC/eXAU"] and x["sum"] == 5.5e6 and w.counted["usd"] == 1.5e6 and w.counted["markets"] == pools


# --- what ends it, and what does not ---

def test_a_real_step_is_accepted_at_once_and_nobody_is_told():
    w = World(daily=WEEK)
    w.read(KORA)
    up = _x(KORA, 4)
    assert w.read(up, theirs=_x(KORA, 3.8)) is None and w.counted is None and not w.ended
    assert w.asked == set()
    assert w.read(up) is None and w.asked is None  # and not asked about again
    assert w.read(up, wait=5 * 3600) is None  # nor after a gap: what was confirmed is on the record too


def test_a_real_step_its_second_route_shows_a_tick_later_is_accepted_then():
    w = World()
    w.read(KORA)
    up = _x(KORA, 4)
    assert w.read(up, theirs=KORA) and w.read(up, theirs=up) is None and w.ended == ["second"]


@pytest.mark.parametrize("theirs", [KORA, None])
def test_a_doubt_does_not_end_by_itself(theirs):
    w = World(daily=WEEK)
    w.read(KORA)
    bad = _x(KORA, 1000)
    since, asked = None, 0
    for i in range(40 * 12):  # forty hours
        x = w.read(bad, theirs=theirs)
        asked += w.asked is not None
        since = since or x["since"]
        assert x["since"] == since
        assert w.counted["usd"] == (9e6 if i < 12 else None)  # the last confirmed one for an hour, then none
        assert ("heard" in x) == (theirs is not None) and x["asks"]
    assert asked == 480 and not w.ended and w.x.state["volume"]["kora"]["v"] == 9e6


def test_it_ends_when_the_figure_comes_back_into_line():
    w = World("oneswap", second=False)
    m = {"A": 4e5, "B": 3e5}
    w.read(m)
    assert w.read(_x(m, 5)) and w.asked is None
    assert w.read(_x(m, 2.5))  # under three times, but nearer than that is asked of it now: no flicker at the limit
    assert w.read(_x(m, 1.1)) is None and w.ended == ["back"] and w.counted is None


def test_the_owner_can_accept_the_figure_he_looked_at_and_no_other():
    m = {"A": 4e5, "B": 3e5}
    for reports, ok in ((5, True), (6, True), (500, False)):
        w = World("oneswap", second=False)
        w.read(m)
        w.read(_x(m, 5))
        w.t += 300
        w.x.begin(w.t)
        w.x.volume("oneswap", 7e5 * reports, _x(m, reports))
        assert w.x.accept("oneswap", 35e5) is ok and bool(w.x.counted("oneswap")) is not ok
        assert w.ended == (["hand"] if ok else [])


def test_the_command_that_accepts_a_volume(tmp_path, capsys):
    w = World("oneswap", second=False)
    m = {"A": 4e5, "B": 3e5}
    w.read(m)
    (tmp_path / "guards.json").write_text(json.dumps(w.x.state))
    with pytest.raises(SystemExit, match="No volume of oneswap's is in doubt"):
        g.main(["accept", str(tmp_path), "oneswap"])
    w.read(_x(m, 5))
    (tmp_path / "guards.json").write_text(json.dumps(w.x.state))
    assert g.in_doubt(tmp_path) == {"oneswap"}
    with pytest.raises(SystemExit, match="In doubt: oneswap"):
        g.main(["accept", str(tmp_path), "kora"])
    g.main(["accept", str(tmp_path), "oneswap"])
    assert "oneswap: $3,500,000 in 24 hours will be counted" in capsys.readouterr().out
    assert json.loads((tmp_path / g.ACCEPT_FILE).read_text()) == {"oneswap": 3.5e6}


def test_a_restart_keeps_the_doubt_and_the_state_of_the_day_before_is_read():
    w = World()
    w.read(KORA)
    w.read(_x(KORA, 1000), theirs=KORA)
    again = World(state=json.loads(json.dumps(w.x.state)))
    again.t = w.t
    assert again.read(_x(KORA, 1000), theirs=KORA)["since"] == w.t and again.counted["usd"] == 9e6
    old = World(state={"volume": {"kora": {"v": 9e9, "t": T0, "odd": {"was": 9e6, "since": T0 - 7200}}}})  # to 31 Dec
    x = old.read(_x(KORA, 1000), theirs=KORA)
    assert x["since"] == T0 - 7200 and x["was"] == 9e6 and x["counted"] is None
    assert old.read(KORA) is None and old.ended == ["back"]
    plain = World(state={"volume": {"kora": {"v": 9e6, "t": T0}}})
    assert plain.read(_x(KORA, 1.1)) is None and plain.read(_x(KORA, 100), theirs=KORA)["counted"] == pytest.approx(9.9e6)


def test_a_market_its_second_route_does_not_list_is_not_confirmed_by_the_rest():
    """Temple's cSOL/SBC is read from its tickers, which are its second route."""
    temple = {"CC/USDC": 1e7, "CBTC/USDC": 4e6, "cSOL/SBC": 8e5}
    w = World("temple", alone={"cSOL/SBC"})
    w.read(temple)
    x = w.read(_x(temple, 20, "cSOL/SBC"), theirs=temple)
    assert w.asked is None and x["names"] == ["cSOL/SBC"] and not x["asks"] and w.counted["usd"] == 1.48e7


def test_a_market_with_no_second_route_is_doubted_as_late_as_such_a_venue():
    temple = {"CC/USDC": 1e7, "cSOL/SBC": 4e5}
    w = World("temple", alone={"cSOL/SBC"})
    w.read(temple)
    assert w.read(_x(temple, 2, "cSOL/SBC")) is None and w.asked is None


def test_the_replay_counts_a_jump_once_and_a_quiet_month_as_none():
    t = [T0 + 3600 * i for i in range(200)]
    quiet, jump = [9e6] * 200, [9e6] * 100 + [9e7] * 100
    hist = {"hourly": {"t": t, "venues": {"kora": {"spot_volume": jump}, "oneswap": {"spot_volume": quiet}}}}
    got = g.replay_volumes(hist)
    assert (got["kora spot"]["old"], got["kora spot"]["new"], got["kora spot"]["asks"]) == (1, 1, True)
    assert (got["oneswap spot"]["old"], got["oneswap spot"]["new"], got["oneswap spot"]["asks"]) == (0, 0, False)


# --- the words ---

ROW = {"id": "kora", "name": "Kora", "kind": "Spot order book", "status": "priced", "volume_24h_usd": 9e6}


def _said(x: dict, row: dict) -> dict:
    e, = gaps.build([row], T0 + 3600, since={}, stale={}, odd=[x])
    assert "—" not in e["text"] + e["short"] and "·" not in e["text"] + e["short"] and "read low" not in e["text"]
    return e


def test_the_reader_is_told_what_it_reports_what_is_counted_and_from_when():
    w = World()
    w.read(KORA)
    e = _said(w.read(_x(KORA, 100), theirs=KORA), ROW)
    assert e["text"] == ("Kora: it reports a 24-hour volume of $900.0M. The last we could confirm was $9.0M, at 12:05 UTC. By its own "
                         "candles it is $9.0M. Until it is confirmed, $9.0M, read at 12:05 UTC, is counted instead.")
    assert gaps.line([e], "Not in the figures:") == ("Not confirmed: Kora's 24h volume ($900.0M reported; $9.0M from 12:05 UTC "
                                                     "is counted instead).")
    assert [(x["venue"], x["missing"], x["doubt"]) for x in gaps.outside_total([e]) if x["venue"] == "kora"] == [("kora", "volume_odd", True)]
    assert gaps.hides([e], "kora", "volume", T0 + 600)  # and no "largest venue" is claimed on it
    for _ in range(12):
        x = w.read(_x(KORA, 100))
    e = _said(x, {**ROW, "volume_24h_usd": None})
    assert e["text"].endswith("We asked a second source of its own and had no answer. Until it is confirmed, it is in no volume total "
                              "and no token's volume here.")
    assert gaps.line([e], "Not in the figures:") == "Not in the figures: Kora's 24h volume ($900.0M reported, which we could not confirm)."
    assert not e.get("doubt") and e in [{**x} for x in gaps.outside_total([e])] or "affects" in e


def test_a_market_in_doubt_is_named_and_bears_on_its_own_token():
    w = World("oneswap", second=False)
    m = {"cSOL/TUSDT": 2e5, "CC/CBTC": 5e5}
    w.read(m)
    row = {**ROW, "id": "oneswap", "name": "OneSwap", "kind": "AMM", "volume_24h_usd": 7e5}
    e = _said(w.read(_x(m, 9, "cSOL/TUSDT")), row)
    assert e["text"] == ("OneSwap: it reports a 24-hour volume of $1.8M for cSOL/TUSDT. The last we could confirm was $200K, at 12:05 UTC. "
                         "We have no second source to check it with. Until it is confirmed, $200K, read at 12:05 UTC, is counted for it "
                         "instead.")
    assert gaps.touching([e], "CSOL") and not gaps.touching([e], "EXAU")
    for _ in range(12):
        x = w.read(_x(m, 9, "cSOL/TUSDT"))
    e = _said(x, {**row, "volume_24h_usd": 5e5, "volume_partial": True, "volume_missing_markets": ["cSOL/TUSDT"]})  # once, not twice
    assert e["missing"] == "volume_odd" and "it is in no volume total" in e["text"]
    new = w.read({**m, "NEW/CC": 9e6})
    assert "At " in _said(new, row)["text"] and "it gave none." in _said(new, row)["text"]


def test_pools_gone_from_the_list_are_said_to_be_in_no_figure_but_the_volume_counted_from_before():
    w = World("oneswap", second=False)
    w.read({"CC/CBTC": 5e5, "cSOL/TUSDT": 2e5})
    row = {**ROW, "id": "oneswap", "name": "OneSwap", "kind": "Spot AMM"}
    gone = {"venue": "oneswap", "kind": "list", "names": ["CC/CBTC"], "gone": 5, "of": 9, "since": w.t}
    said = lambda *odd: next(e["text"] for e in gaps.build([row], w.t, since={}, stale={}, odd=list(odd)) if e["missing"] == "list")  # noqa: E731
    assert said(gone).endswith("so they are in no figure here.")
    x = w.read({"cSOL/TUSDT": 2e4})
    assert x["counted"] == 7e5
    assert said(x, gone).endswith("so they are in no figure here but the volume counted from 12:05 UTC.")
    for _ in range(12):
        x = w.read({"cSOL/TUSDT": 2e4})
    assert said(x, gone).endswith("so they are in no figure here.")


def test_the_highest_day_on_record_is_named_when_that_is_what_it_is_held_to():
    x = World(daily=WEEK).read(_x(KORA, 1000), theirs=KORA)
    assert "The highest we have on record from the last seven days is $9.5M." in _said(x, {**ROW, "volume_24h_usd": None})["text"]


def test_a_true_part_beside_a_doubt_is_said_without_a_word_on_which_way_it_errs():
    w = World()
    part = {"markets": ["SBC-USDCx"]}
    w.read(KORA, part=part)
    x = w.read(_x(KORA, 1000), part=part, theirs=KORA)
    got = gaps.build([{**ROW, "volume_partial": True, "volume_missing_markets": ["SBC-USDCx"]}], T0 + 900, since={}, stale={}, odd=[x])
    assert [e["missing"] for e in got] == ["volume_odd", "volume_part"] and not any("read low" in e["text"] for e in got)


# --- the owner ---

def _summary(w: World, x: dict | None) -> dict:
    return {"t": w.t, "status": "ok", **({"odd": [x]} if x else {}), "volume_doubts_ended": w.x.state["ended"]}


def test_the_owner_hears_the_start_once_a_reminder_a_day_and_the_end():
    w, told, state = World(), [], {}
    w.read(KORA)

    def look(x):
        nonlocal state
        text, state = watchdog.check(_summary(w, x), state, datetime.fromtimestamp(w.t + 5, UTC))
        if text:
            told.append((w.t, text))
    for i in range(3 * 288):  # three days
        x = w.read(_x(KORA, 1000), theirs=KORA)
        if i % 2 == 0:
            look(x)
    assert len(told) == 3 and "is in doubt" in told[0][1] and all("still in doubt" in t for _, t in told[1:])
    assert told[1][0] - told[0][0] == pytest.approx(86400, abs=600)
    look(w.read(KORA))
    assert "is settled" in told[-1][1] and "in line with the last figure we confirmed" in told[-1][1]
    look(w.read(KORA))
    assert len(told) == 4 and "doubts" not in state


def test_the_owner_reads_what_happened_what_it_touches_and_what_to_do():
    w = World()
    w.read(KORA)
    for _ in range(4):
        x = w.read(_x(KORA, 1000), theirs=KORA)
    assert watchdog.check(_summary(w, {**x, "since": w.t}), {}, datetime.fromtimestamp(w.t, UTC))[0] is None  # not in the first minutes
    text, _ = watchdog.check(_summary(w, x), {}, datetime.fromtimestamp(w.t, UTC))
    assert text == ("<b>Kora's 24h volume is in doubt</b>, since 30 Dec 12:10 UTC\n"
                    "Kora: it reports a 24-hour volume of $9.0B. The last we could confirm was $9.0M, at 30 Dec 12:05 UTC. By its own candles "
                    "it is $9.0M.\n"
                    "Until it is confirmed, $9.0M, read at 30 Dec 12:05 UTC, is counted instead. That stands for an hour at most; then it is "
                    "out of the volume total and of every figure made of it. The note beside the volume total says so.\n"
                    "Nothing for you to do: the site asks its second source again every five minutes and counts the figure as soon as the "
                    "two agree. I write when it ends, and once a day until then.")
    alone = {**{k: v for k, v in x.items() if k != "heard"}, "venue": "oneswap", "asks": False}
    text, _ = watchdog.check(_summary(w, alone), {}, datetime.fromtimestamp(w.t, UTC))
    assert "look at OneSwap's own site. If the figure there is real, open a Canton session to accept it" in text


def test_each_way_a_doubt_ends_has_its_words_and_one_nobody_heard_of_ends_in_silence():
    end = {"venue": "kora", "since": T0, "t": T0 + 7200, "now": 36e6}
    at = datetime.fromtimestamp(T0 + 7300, UTC)
    for how, words in (("second", "By Kora's own hourly candles it is the same figure, $36.0M, so it is real"),
                       ("back", "The venue reports $36.0M now, in line"), ("hand", "The figure it reports, $36.0M, was accepted by hand")):
        s = {"t": T0 + 7300, "status": "ok", "volume_doubts_ended": [{**end, "how": how, "source": "Kora's own hourly candles"}]}
        text, state = watchdog.check(s, {"doubts": {"kora": {"since": T0, "told": T0 + 700, "seen": T0 + 700}}}, at)
        assert words in text and text.endswith("Nothing for you to do.") and "doubts" not in state
        assert watchdog.check(s, {}, at)[0] is None


def test_a_venue_that_stops_answering_does_not_end_its_doubt():
    told = {"doubts": {"kora": {"since": T0, "told": T0 + 700, "seen": T0 + 700}}}
    text, state = watchdog.check({"t": T0 + 7300, "status": "ok"}, told, datetime.fromtimestamp(T0 + 7300, UTC))
    assert text is None and state["doubts"] == told["doubts"]


# --- the weekly page ---

def test_the_weekly_page_takes_no_day_from_a_route_in_doubt(monkeypatch):
    asked = []
    monkeypatch.setattr(weekly, "own_day", lambda get, slug, t: asked.append(slug) or {"usd": 1.0, "trades": 1})
    now = T0 - T0 % 86400 + 7 * 3600
    cache = weekly.fetch_days({"temple": {"1": {"usd": 5.0, "t": 1}}}, {}, now, doubted={"temple"})
    assert "temple" not in asked and "rocky" in asked and cache["temple"] == {"1": {"usd": 5.0, "t": 1}}
    asked.clear()
    weekly.fetch_days({}, {}, now)
    assert "temple" in asked


# --- through the collector ---

BIG = {k: str(D(v) * 1000) for k, v in VOLUME.items()}


def _candles(volume: dict):
    """Kora's hourly candles, adding up to ``volume``."""
    def get(url, params, timeout):
        assert timeout <= collect.SECOND_GET_S
        if url.endswith("/markets"):
            return {"markets": [{"symbol": s, "quote": s.partition("-")[2]} for s in volume]}
        now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        return {"candles": [{"openTime": now.isoformat(), "o": "1", "h": "1", "l": "1", "c": "1", "v": volume[url.rsplit("/", 1)[1]]}]}
    return get


def _shown(out: dict) -> dict:
    row = next(v for v in out["venues"]["venues"] if v["id"] == "kora")
    return {"kora": row["volume_24h_usd"], "total": out["venues"]["spot_volume_24h_usd"], "cc": out["summary"]["cc_24h"]["volume_usd"],
            "tokens": {t["key"]: t["volume_24h_usd"] for t in out["tokens"]["tokens"]}}


def _page(tmp_path) -> str:
    return (tmp_path / "www" / "venues" / "kora" / "index.html").read_text()


def _strings(x) -> str:
    return json.dumps(x)


def test_the_owner_is_told_the_perps_total_for_a_perps_venue():
    w = World("ekiden", second=False)
    w.read({"V2 BTC-USDCx": 2e6})
    x = w.read({"V2 BTC-USDCx": 2e9})
    lines = " ".join(watchdog._doubt_lines({**x, "venue": "ekiden", "perps": True}))
    assert "The note beside the perps total says so." in lines and "volume total" not in lines
    for _ in range(12):
        x = w.read({"V2 BTC-USDCx": 2e9})
    assert "it is in no perps total here" in " ".join(watchdog._doubt_lines({**x, "venue": "ekiden", "perps": True}))


def test_one_market_in_doubt_reads_not_confirmed_on_its_own_line():
    """After the hour it has no figure: "none in the venue's report" or "not read" would be untrue of it."""
    row = {"volume_doubt": {"markets": ["cSOL/SBC"], "counted_t": None}}
    assert vo._no_volume(row, "cSOL/SBC", "none in Temple's 24h report") == "not confirmed"
    assert vo._no_volume(row, "eXAG/USDC", "none in Temple's 24h report") == "none in Temple's 24h report"
    assert vo._no_volume({"volume_doubt": {"counted_t": None}}, "CC/CBTC", "not read right now") == "not confirmed"
    assert vo._no_volume({}, "CC/CBTC", "not read right now") == "not read right now"


def test_a_perps_venue_with_some_markets_in_doubt_keeps_its_page():
    """A sum over its markets met one with no figure and took the Overview off every venue's page."""
    row = {"id": "ekiden", "name": "Ekiden", "kind": "Perpetuals", "status": "priced", "volume_24h_usd": 7e5}
    ms = [{"venue": "ekiden", "base": b, "quote": "USDCx", "turnover_24h_usd": usd} for b, usd in (("BTC", 7e5), ("XAU", None))]
    ctx = vo.context({"venues": {"venues": [row]}, "perps": {"markets": ms}}, {}, T0)
    assert ctx["perp_vol"] == {"ekiden": 7e5}
    ctx = vo.context({"venues": {"venues": [{**row, "volume_24h_usd": 6e5, "volume_doubt": {"counted_t": T0}}]}, "perps": {"markets": ms}}, {}, T0)
    assert ctx["perp_vol"] == {"ekiden": 6e5}  # what is counted for the venue, as in the total


def test_the_mcp_answer_names_the_doubt_beside_the_total(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    import mcp_server
    before = _tick(tmp_path, monkeypatch, optional={"kora": _kora()})
    out = _tick(tmp_path, monkeypatch, optional={"kora": _kora(volume=BIG)}, second=_candles(VOLUME))
    monkeypatch.setattr(mcp_server, "load", lambda name: out.get(name) or {})
    got = mcp_server.market_overview()
    assert got["spot_volume_24h_usd"] == before["venues"]["spot_volume_24h_usd"] and got["spot_volume_by_venue_24h_usd"]["Kora"] < 1e7
    assert "Not confirmed: Kora's 24h volume ($9.1B reported; $9.1M from" in got["warning"]
    assert any(x.startswith("Kora: it reports a 24-hour volume of $9.1B") for x in got["volume_leaves_out"])


def test_a_figure_in_doubt_is_in_no_total_no_token_no_page_and_no_record(tmp_path, monkeypatch):
    before = _tick(tmp_path, monkeypatch, optional={"kora": _kora()})
    out = _tick(tmp_path, monkeypatch, optional={"kora": _kora(volume=BIG)}, second=_candles(VOLUME))
    assert _shown(out) == _shown(before)
    row = next(v for v in out["venues"]["venues"] if v["id"] == "kora")
    assert row["volume_doubt"]["reported_usd"] == 1000 * row["volume_24h_usd"] and row["volume_doubt"]["counted_t"]
    said = [x for x in out["venues"]["spot_volume_leaves_out"] if x["venue"] == "kora"]
    assert len(said) == 1 and "By Kora's own hourly candles it is $9.1M" in said[0]["text"]
    for name in ("summary", "tokens", "venues"):
        assert said[0]["text"] in _strings([x["text"] for x in out[name]["not_read"]])
    assert out["summary"]["odd"][0]["kind"] == "volume" and "sections_failed" not in out["summary"]
    hourly = out["venue_history"]["hourly"]["venues"]["kora"]["spot_volume"]
    assert max(x for x in hourly if x) < 1e7
    page = _page(tmp_path)
    assert "$9.1B" in page and page.count("$9.1B") == page.count("it reports a 24-hour volume of $9.1B")  # in the note alone
    published = json.loads((tmp_path / "www" / "venues" / "published.json").read_text())
    assert "9080000000" not in _strings(published["venues"]["kora"])
    r = selfcheck.Result()
    selfcheck._gaps_said(out, out["summary"], r)
    assert not [f for f in r.findings if "kora" in f.key]


def test_a_real_step_is_counted_in_the_same_tick_with_nothing_said(tmp_path, monkeypatch):
    before = _tick(tmp_path, monkeypatch, optional={"kora": _kora()})
    four = {k: str(D(v) * 4) for k, v in VOLUME.items()}
    out = _tick(tmp_path, monkeypatch, optional={"kora": _kora(volume=four)}, second=_candles(four))
    assert _shown(out)["kora"] == 4 * _shown(before)["kora"]
    assert "odd" not in out["summary"] and "volume_doubts_ended" not in out["summary"] and "in doubt" not in _strings(out["venues"])
    assert not any("volume_doubt" in v for v in out["venues"]["venues"])


def test_a_second_route_that_fails_fails_no_tick_and_is_asked_again(tmp_path, monkeypatch):
    _tick(tmp_path, monkeypatch, optional={"kora": _kora()})
    asked = []

    def dead(url, *_):
        asked.append(url)
        raise TimeoutError(url)
    for n in (1, 2, 3):
        out = _tick(tmp_path, monkeypatch, optional={"kora": _kora(volume=BIG)}, second=dead)
        assert len(asked) == n and out["summary"]["status"] == "ok" and _shown(out)["kora"] < 1e7
    out = _tick(tmp_path, monkeypatch, optional={"kora": _kora()}, second=dead)
    assert len(asked) == 3 and "odd" not in out["summary"] and out["summary"]["volume_doubts_ended"][0]["how"] == "back"


def test_a_volume_accepted_by_hand_is_counted_at_the_next_tick(tmp_path, monkeypatch):
    _tick(tmp_path, monkeypatch, optional={"kora": _kora()})
    _tick(tmp_path, monkeypatch, optional={"kora": _kora(volume=BIG)})
    state = tmp_path / "www-state"
    assert g.in_doubt(state) == {"kora"}
    g.accept_volume(state, "kora")
    out = _tick(tmp_path, monkeypatch, optional={"kora": _kora(volume=BIG)})
    assert _shown(out)["kora"] > 1e9 and out["summary"]["volume_doubts_ended"][0]["how"] == "hand"
    assert not (state / g.ACCEPT_FILE).exists() and g.in_doubt(state) == set()


def test_cantex_total_in_doubt_leaves_its_pools_as_they_are(tmp_path, monkeypatch):
    vol = {"fees_cc": "10", "lp_fees_cc": "9", "volume_cc": "1000000", "swap_count": "100"}
    before = _tick(tmp_path, monkeypatch)
    out = _tick(tmp_path, monkeypatch, cantex={"volume": {**vol, "volume_cc": "100000000"}})
    row = next(v for v in out["venues"]["venues"] if v["id"] == "cantex")
    was = next(v for v in before["venues"]["venues"] if v["id"] == "cantex")
    assert row["volume_24h_usd"] == pytest.approx(was["volume_24h_usd"]) and row["volume_doubt"]["reported_usd"] > 1e7


def test_a_check_that_breaks_takes_no_tick_with_it(tmp_path, monkeypatch):
    def broken(*_a, **_k):
        raise KeyError("shape")
    monkeypatch.setattr(collect.Collector, "_volume_reads", broken)
    out = _tick(tmp_path, monkeypatch, optional={"kora": _kora()})
    assert out["summary"]["status"] == "ok" and out["summary"]["sections_failed"] == ["volume_check"]


def test_every_second_route_the_cross_check_knows_is_the_one_the_collector_asks():
    assert set(crosscheck.SECOND_ROUTES) == {"temple", "kora", "edel", "cantex", "tradecraft"}
