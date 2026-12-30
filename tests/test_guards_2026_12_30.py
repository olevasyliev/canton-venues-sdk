"""What a venue answers is held against what it answered before (guards.py). The review of 29 Dec 2026 changed one
venue's answer at a time and the site took each one in silence; every case here is one of its rows, on made-up
figures."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import feed_watch  # noqa: E402
import gaps  # noqa: E402
import guards as g  # noqa: E402
import watchdog  # noqa: E402
import xfigures  # noqa: E402

D = Decimal
T0 = int(datetime(2026, 12, 30, 12, 0, tzinfo=UTC).timestamp())
ROW = {"id": "kora", "name": "Kora", "kind": "Spot order book", "status": "priced", "volume_24h_usd": 9e6}


def _run(steps, state: dict | None = None, every: int = 300) -> list[list[dict]]:
    """``steps``: one function of the guards per tick; what each tick found."""
    x, out = g.Guards(state), []
    for i, step in enumerate(steps):
        x.begin(T0 + i * every)
        step(x)
        out.append(x.end())
    return out


def _said(found: list[dict], row: dict = ROW, now: int = T0 + 600) -> list[dict]:
    return [x for x in gaps.build([row], now, since={}, stale={}, odd=found)]


# --- volume ---

def test_a_volume_in_other_units_is_doubted_and_said_beside_the_figure():
    a, b, c = _run([lambda x: x.volume("kora", 9e6), lambda x: x.volume("kora", 9e8), lambda x: x.volume("kora", 9.01e8)])
    assert not a and [(x["kind"], x["was"], x["now"]) for x in b] == [("volume", 9e6, 9e8)]
    assert c[0]["since"] == b[0]["since"] == T0 + 300  # it stays doubted
    e, = _said(c)
    assert e["missing"] == "volume_odd" and e["doubt"] and e["affects"] == ["volume"]
    assert gaps.line([e], "Not in the figures:") == ("Shown but not confirmed: Kora's 24h volume, which jumped from $9.0M to "
                                                     "$901.0M in one reading at 12:05 UTC.")
    assert gaps.outside_total([e]) == []  # it is counted: the total leaves nothing out
    assert gaps.hides([e], "kora", "volume", T0 + 600)  # and no "largest venue" is claimed on it


def test_a_volume_that_moves_by_trading_is_not_doubted():
    """Temple's day fell from $14M to $4M over 7 Dec 2026: over hours, as a rolling 24 hours does."""
    steps = [lambda x, v=14e6 * 0.9 ** i: x.volume("temple", v) for i in range(14)]
    assert not any(_run(steps, every=3600))
    assert not any(_run([lambda x: x.volume("ekiden", 9_000), lambda x: x.volume("ekiden", 40_000)]))  # one trade
    back = _run([lambda x: x.volume("kora", 9e6), lambda x: x.volume("kora", 9e8), lambda x: x.volume("kora", 9.1e6)])
    assert back[1] and not back[2]
    day = _run([lambda x: x.volume("kora", 9e6), *[lambda x: x.volume("kora", 9e8)] * 25], every=3600)
    assert day[24] and not day[25]  # after a day the rolling figure is all new
    assert not any(_run([lambda x: x.volume("kora", 9e6), lambda x: x.volume("kora", 1e6)], every=4 * 3600))  # it was out


# --- fees ---

@pytest.mark.parametrize("first, then", [("0.0005", "0.05"), ("0.00025", "0.025"), ("0.003", "0.00003")])
def test_a_fee_in_other_units_is_not_used(first, then):
    got = []
    _, found = _run([lambda x: got.append(x.fee("edel", "SPYe", "SPYe/USDCx", D(first))),
                     lambda x: got.append(x.fee("edel", "SPYe", "SPYe/USDCx", D(then)))])
    assert got == [D(first), D(first)] and found[0]["kind"] == "fee" and "out" not in found[0]
    e, = _said(found, {**ROW, "id": "edel", "name": "Edel"})
    assert e["doubt"] and "its last good fee is used here" in e["text"]


def test_a_real_fee_change_is_taken_and_a_first_fee_that_cannot_be_leaves_the_pool_out():
    got = []
    out = _run([lambda x: got.append(x.fee("v", "p", "CC/A", D("0.003"))), lambda x: got.append(x.fee("v", "p", "CC/A", D("0.0005"))),
                lambda x: got.append(x.fee("v", "p", "CC/A", D(0))), lambda x: got.append(x.fee("v", "q", "CC/B", D("0.3")))])
    assert got == [D("0.003"), D("0.0005"), D(0), None] and not any(out[:3]) and out[3][0]["out"] == ["CC/B"]
    assert "left out, with no good fee read before" in _said(out[3], {**ROW, "id": "v"})[0]["text"]


# --- reserves ---

POOLS = {f"p{i}": (f"CC/T{i}", 100_000 * (i + 1), 50 * (i + 1), f"T{i}") for i in range(5)}


def _reserves(change, elsewhere=lambda t: None, then=None):
    got = []
    steps = [lambda x: got.append(x.reserves("cantex", POOLS, 0.1, elsewhere)),
             lambda x: got.append(x.reserves("cantex", {i: change(i, p) for i, p in POOLS.items()}, 0.1, elsewhere))]
    return got, _run(steps + (then or []))


def test_reserves_in_other_units_leave_the_venue_out():
    got, found = _reserves(lambda i, p: (p[0], p[1] * 1000, p[2] * 1000, p[3]))
    assert got == [(True, set()), (False, set())] and found[1][0]["times"] == pytest.approx(1000)
    e, = _said(found[1], {"id": "cantex", "name": "Cantex", "kind": "Spot AMM", "status": "down", "volume_24h_usd": None})
    assert e["missing"] == "all" and "all moved about 1,000 times up at once" in e["text"]


def test_one_provider_adding_a_lot_is_no_change_of_units():
    got, found = _reserves(lambda i, p: (p[0], p[1] * 10, p[2] * 10, p[3]) if i == "p0" else p)
    assert got[1] == (True, set()) and not found[1]


def test_a_pool_whose_price_jumped_alone_is_left_out_until_the_token_agrees():
    side = lambda i, p: (p[0], p[1], p[2] * 100, p[3]) if i == "p1" else p  # noqa: E731  (a decimals change)
    got, found = _reserves(side, elsewhere=lambda t: 200.0)  # the rest of the market says $200, the pool $2
    assert got[1] == (True, {"p1"}) and found[1][0]["names"] == ["CC/T1"]
    assert "no other market of the token agrees" in _said(found[1], {**ROW, "id": "cantex", "name": "Cantex"})[0]["text"]
    got, found = _reserves(side, elsewhere=lambda t: 2.0)  # the token did fall, everywhere
    assert got[1] == (True, set()) and not found[1]


# --- lists and books ---

def test_a_list_cut_by_a_page_limit_is_said_for_the_day():
    full, cut = {str(i): f"CC/T{i}" for i in range(37)}, {str(i): f"CC/T{i}" for i in range(18)}
    a, b, c = _run([lambda x: x.listed("cantex", full), lambda x: x.listed("cantex", cut), lambda x: x.listed("cantex", full)])
    assert not a and not c and (b[0]["gone"], b[0]["of"]) == (19, 37)
    e, = _said(b, {**ROW, "id": "cantex", "name": "Cantex", "kind": "Spot AMM"})
    assert e["short"] == "19 pools Cantex no longer lists"
    one = {k: v for k, v in full.items() if k != "3"}
    assert not any(_run([lambda x: x.listed("cantex", full), lambda x: x.listed("cantex", one)]))  # one delisted: ordinary
    after = _run([lambda x: x.listed("cantex", full), *[lambda x: x.listed("cantex", cut)] * 25], every=3600)
    assert after[23] and not after[25]


def test_two_lists_of_one_venue_are_told_as_one():
    v7 = {f"v{i}": f"A/B{i} V7" for i in range(4)}
    out = _run([lambda x: (x.listed("tradecraft", v7, "v7"), x.listed("tradecraft", {"a": "CC/X", "b": "CC/Y", "c": "CC/Z"})),
                lambda x: (x.listed("tradecraft", {}, "v7"), x.listed("tradecraft", {"a": "CC/X"}))])
    assert len(out[1]) == 1 and out[1][0]["gone"] == 6


def test_books_cut_to_a_few_levels_are_said_to_read_low():
    whole, cut = {"a": 50, "b": 40, "c": 60}, {"a": 5, "b": 5, "c": 5}
    a, b = _run([lambda x: x.levels("temple", whole), lambda x: x.levels("temple", cut)])
    assert not a and (b[0]["now"], b[0]["was"]) == (5, 50)
    e, = _said(b, {**ROW, "id": "temple", "name": "Temple"})
    assert "about 5 price levels instead of about 50" in e["text"]
    assert not any(_run([lambda x: x.levels("t", whole), lambda x: x.levels("t", {**whole, "a": 5})]))  # one thin book


def test_how_long_one_book_has_stood():
    class Lv:
        def __init__(self, p, s):
            self.price, self.size = p, s

    class Book:
        def __init__(self, p):
            self.bids, self.asks = [Lv(p, 1)], [Lv(p + 1, 1)]
    w = feed_watch.FeedWatch({})
    for t, a, b in ((0, 10, 5), (300, 10, 6), (1200, 10, 7)):
        w.note("temple", "A", Book(a), T0 + t)
        w.note("temple", "B", Book(b), T0 + t)
    assert w.quiet("temple", "A", T0 + 1200) == 1200 and w.quiet("temple", "B", T0 + 1200) == 0
    assert w.quiet("temple", "never", T0) == 0


# --- who hears it ---

def test_the_owner_hears_it_after_three_readings_with_something_to_do():
    found = _run([lambda x: x.volume("kora", 9e6), lambda x: x.volume("kora", 9e8)])[1]
    summary = {"t": T0 + 600, "status": "ok", "odd": found}
    assert not watchdog._troubles(summary, T0 + 600, False)
    line = watchdog._troubles(summary, T0 + 300 + 601, False)["odd:kora:volume"][1]
    assert "jumped from $9,000,000 to $900,000,000 in one reading" in line
    text, _ = watchdog.check({**summary, "t": T0 + 901}, {}, datetime.fromtimestamp(T0 + 902, UTC))
    assert text and text.endswith(watchdog.ACT)


def test_a_market_that_trades_unread_on_any_book_venue_is_told():
    out = watchdog._troubles({"unread_markets": {"kora": {"eXAU-USDK": 5.9e6}}}, T0, False)
    assert out["unread:kora:eXAU-USDK"][1].startswith("Kora's eXAU-USDK traded $5,900,000 in 24h")


def test_every_kind_has_words_for_the_site_and_for_the_owner():
    facts = {"volume": {"was": 1e6, "now": 9e6}, "fee": {"names": ["A/B"], "stated": 0.3, "held": 0.003},
             "pool": {"names": ["CC/A"]}, "list": {"names": ["CC/A", "CC/B"], "gone": 2, "of": 5},
             "levels": {"now": 5, "was": 50}, "funding": {"names": ["BTC-USD"], "stated": 0.3}}
    assert set(facts) == set(gaps.SAID)
    for kind, x in facts.items():
        e = next(e for e in _said([{"venue": "kora", "kind": kind, "since": T0, **x}]) if e["missing"] == gaps.SAID[kind])
        assert e["text"].startswith("Kora: ") and e["short"] and "—" not in e["text"]
        assert "cannot be so" not in watchdog._odd_line({"venue": "kora", "kind": kind, "since": T0, **x})
        xfigures._left({"not_read": [e]}, "A")


def test_a_gap_in_a_cc_pool_bears_on_its_token_not_on_cc():
    e = {"missing": "list", "affects": ["prices"], "markets": ["CC/cSOL", "CC/eXAU V7"], "venue": "tradecraft"}
    assert gaps.touching([e], "CSOL") and gaps.touching([e], "EXAU") and not gaps.touching([e], "CBTC")


# --- through the collector: two ticks on one state folder ---

def _two(tmp_path, monkeypatch, second: dict) -> dict:
    from test_accuracy_batch1 import _state, _tick
    more = [_state("cETH", "100000", "4")]
    _tick(tmp_path, monkeypatch, states=more)
    base = [_state("USDCx", "30000", "3540"), _state("CBTC", "1000000", "1.4"), _state("eXAG", "200000", "418"),
            _state("USDM1", "500000", "59000"), _state("TRKXRWA", "300000", "330"), *more]
    return _tick(tmp_path, monkeypatch, cantex={k: f(base) if callable(f) else f for k, f in second.items()})


def _entry(out: dict, missing: str) -> dict:
    got = [x for x in out["summary"]["not_read"] if (x["venue"], x["missing"]) == ("cantex", missing)]
    assert len(got) == 1, out["summary"]["not_read"]
    for name in ("venues", "tokens"):
        assert got[0] in out[name]["not_read"]
    return got[0]


def test_the_collector_keeps_the_last_good_fee(tmp_path, monkeypatch):
    import dataclasses
    out = _two(tmp_path, monkeypatch, {"pool_states": lambda ps: [dataclasses.replace(p, fee=D("0.3")) for p in ps]})
    assert {p["fee"] for p in out["lp"]["pools"] if p["venue"] == "cantex"} == {0.003}
    assert _entry(out, "fees")["doubt"] and out["summary"]["odd"][0]["kind"] == "fee"


def test_the_collector_leaves_out_a_venue_whose_reserves_changed_units(tmp_path, monkeypatch):
    import dataclasses
    with pytest.raises(RuntimeError, match="no CC/USDCx pool on any venue"):  # Cantex has this world's only pools
        _two(tmp_path, monkeypatch, {"pool_states": lambda ps: [
            dataclasses.replace(p, reserve_a=p.reserve_a * 1000, reserve_b=p.reserve_b * 1000) for p in ps]})


def test_the_collector_shows_a_volume_that_jumped_and_keeps_it_out_of_the_record(tmp_path, monkeypatch):
    out = _two(tmp_path, monkeypatch, {"volume": {"fees_cc": "10", "lp_fees_cc": "9", "volume_cc": "100000000", "swap_count": "100"}})
    row = next(v for v in out["venues"]["venues"] if v["id"] == "cantex")
    assert row["volume_24h_usd"] > 1e7 and _entry(out, "volume_odd")["doubt"]


def test_a_book_with_one_side_empty_is_not_told_to_the_owner_as_a_market_we_do_not_read(tmp_path, monkeypatch):
    """Edel's NEOPRIME/USDCx, 30 Dec 2026: read every tick, and nobody sells."""
    import dataclasses

    from test_accuracy_batch1 import _tick
    from test_kora_trusd_2026_12_29 import VOLUME, _books, _kora
    books = _books()
    books["CBTC-trUSD"] = dataclasses.replace(books["CBTC-trUSD"], asks=())
    out = _tick(tmp_path, monkeypatch, optional={"kora": _kora(books, VOLUME)})
    assert "unread_markets" not in out["summary"]
    assert any(x["venue"] == "kora" and "CBTC-trUSD" in x.get("markets", ()) for x in out["summary"]["not_read"])  # the site says it
