"""A wrong price, a wrong pool and a name that left a list (guards.py, 31 Dec 2026). The review of 30 Dec found that
each still reached the site with nothing said; every case here is one of its rows, on made-up figures. Each rule has
to fire on the fault, stay silent on the ordinary thing that looks like it, and end when the fault does."""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import gaps  # noqa: E402
import guards as g  # noqa: E402
import listings  # noqa: E402
import model as m  # noqa: E402
import selfcheck as sc  # noqa: E402
import temple_routes  # noqa: E402
import watchdog  # noqa: E402
from test_accuracy_batch1 import _book, _state, _tick, _Venue  # noqa: E402
from test_kora_trusd_2026_12_29 import _books, _kora  # noqa: E402
from test_temple_every_quote_2026_12_30 import _temple  # noqa: E402
from test_temple_public_book_2026_12_31 import _temple as _two_routes  # noqa: E402

D = Decimal
T0 = int(datetime(2026, 12, 31, 12, 0, tzinfo=UTC).timestamp())
ROWS = {v: {"id": v, "name": n, "kind": k, "status": "priced", "volume_24h_usd": 9e6} for v, n, k in (
    ("temple", "Temple", "Spot order book"), ("kora", "Kora", "Spot order book"), ("cantex", "Cantex", "Spot AMM"))}


def _run(steps, every: int = 300) -> list[list[dict]]:
    x, out = g.Guards(None), []
    for i, step in enumerate(steps):
        x.begin(T0 + i * every)
        step(x)
        x.state = json.loads(json.dumps(x.state))  # as kept on disk between two ticks
        out.append(x.end())
    return out


def _text(found: list[dict]) -> str:
    return " ".join(e["text"] for e in gaps.build(list(ROWS.values()), T0 + 900, since={}, stale={}, odd=found))


# --- 3. one book's price ---

def _prices(*ticks, beside: dict | None = None):
    """``ticks``: {(venue, market): (price, dollars)} of the token A each; what each left out, and the findings."""
    got = []
    steps = [lambda x, t=t: got.append(x.prices([(v, s, "A", p, d) for (v, s), (p, d) in t.items()], beside or {})) for t in ticks]
    return got, _run(steps)


TEMPLE, KORA = ("temple", "A/USDC"), ("kora", "A-trUSD")
CALM = {TEMPLE: (100.0, 900_000), KORA: (100.2, 60_000)}


def test_a_price_ten_times_over_leaves_the_book_out_at_once_and_only_that_book():
    wrong = {**CALM, TEMPLE: (1000.0, 900_000)}  # the deepest book of all: depth is no proof (case x1)
    got, found = _prices(CALM, wrong, wrong, CALM)
    assert got == [set(), {TEMPLE}, {TEMPLE}, set()] and not found[3]
    assert found[2][0]["since"] == T0 + 300
    text = _text(found[1])
    assert "the price of its A/USDC book is $1,000, against $100.00 at its last good reading and $100.20 on the other venues" in text
    line = watchdog._odd_line(found[1][0])
    assert "the price of A/USDC is $1,000" in line and "Left out until back in line" in line


def test_a_thinner_book_thirty_percent_up_is_the_one_left_out():
    got, _ = _prices(CALM, {**CALM, KORA: (130.3, 60_000)})  # case x2
    assert got[1] == {KORA}


def test_a_market_that_falls_everywhere_is_no_fault():
    down = {TEMPLE: (70.0, 900_000), KORA: (71.0, 60_000)}
    pools = {"A": {"cantex": (97.0, 3_000, False)}}  # a thin pool nobody has traded in yet
    assert _prices(CALM, down, down, beside=pools)[0] == [set()] * 3


def test_twelve_percent_apart_takes_two_readings_and_blames_the_one_that_moved():
    apart = {**CALM, TEMPLE: (112.0, 900_000)}
    got, _ = _prices(CALM, apart, apart, apart)
    assert got == [set(), set(), {TEMPLE}, {TEMPLE}]
    assert _prices(CALM, apart, CALM, apart)[0] == [set()] * 4  # one reading each time: two books out of step
    # never seen agreeing: the thinner of the two
    assert _prices(apart, apart)[0][1] == {KORA}


def test_thin_pools_alone_do_not_overrule_a_deep_book():
    lone = lambda p: {TEMPLE: (p, 900_000)}  # noqa: E731
    pools = {"A": {"cantex": (100.0, 3_000, False)}}
    assert _prices(*map(lone, (100.0, 112.0, 112.0, 112.0)), beside=pools)[0] == [set()] * 4


def test_a_price_no_other_venue_can_confirm_is_taken_once_it_has_held_for_an_hour():
    lone = lambda p: {TEMPLE: (p, 900_000)}  # noqa: E731
    got, found = _prices(lone(100.0), *[lone(150.0)] * 14)
    assert got[1:13] == [{TEMPLE}] * 12 and got[13:] == [set(), set()]
    assert "back in line or has held for an hour" in _text(found[1])
    assert _prices(lone(100.0), lone(150.0), lone(101.0))[0] == [set(), {TEMPLE}, set()]  # or it is back
    # and one that goes on moving has not held
    assert all(_prices(lone(100.0), *[lone(150.0 * 1.2 ** (i // 6)) for i in range(20)])[0][1:])


def test_a_real_move_of_a_tenth_on_one_venue_is_let_be_when_the_others_follow():
    steps = [{TEMPLE: (100.0 * x, 900_000), KORA: (100.0 * y, 60_000)} for x, y in ((1, 1), (1.15, 1.02), (1.16, 1.12), (1.16, 1.16))]
    assert _prices(*steps)[0] == [set()] * 4


# --- 2. a dollar token as a quote ---

def test_a_dollar_token_far_off_a_dollar_turns_nothing_into_dollars():
    got = []
    ask = lambda usd: lambda x: got.append(x.dollar("temple", "SBC", usd, ["A/SBC"]))  # noqa: E731
    found = _run([ask(0.999), ask(0.95), ask(1.09), ask(9.99), ask(0.85), ask(1.0)])
    assert got == [True, True, True, False, False, True] and [bool(x) for x in found] == [not x for x in got]
    text = _text(found[3])
    assert "SBC, the dollar token A/SBC is quoted in, trades at $9.99 there" in text and "between $0.90 and $1.10" in text
    assert "SBC trades at $9.99 there, which is no dollar" in watchdog._odd_line(found[3][0])


# --- 4. one pool's size ---

POOLS = {f"p{i}": (f"CC/T{i}", 100_000 * (i + 1), 50 * (i + 1), f"T{i}") for i in range(5)}


def _size(x: float, i: str = "p1") -> dict:
    return {k: (n, a * x, b * x, t) if k == i else (n, a, b, t) for k, (n, a, b, t) in POOLS.items()}


def _pools(*ticks, worth=None):
    got = []
    return got, _run([lambda x, t=t: got.append(x.reserves("cantex", t, 0.1, lambda k: None, worth)[1]) for t in ticks])


@pytest.mark.parametrize("times, words", [(1000, "1,000 times up"), (0.001, "1,000 times down"), (10, "10 times up")])
def test_one_pool_in_other_units_is_left_out(times, words):
    got, found = _pools(POOLS, _size(times), _size(times), POOLS)
    assert got == [set(), {"p1"}, {"p1"}, set()] and not found[3]  # out until it is back (cases m1 to m3)
    assert f"the size of CC/T1 changed {words} between two readings" in _text(found[1])
    assert words in watchdog._odd_line(found[1][0]) and "after an hour" in watchdog._odd_line(found[1][0])


def test_a_pool_that_grew_for_good_is_counted_again_after_an_hour():
    got, _ = _pools(POOLS, *[_size(50)] * 14)
    assert got[1:13] == [{"p1"}] * 12 and got[13:] == [set(), set()]
    # one that goes on jumping has not held
    got, _ = _pools(POOLS, *[_size(50 * 10 ** (i // 6)) for i in range(18)])
    assert all(got[1:])


def test_what_a_pool_does_by_itself_is_no_fault():
    traded = {**POOLS, "p1": ("CC/T1", 340_000, 100 / 1.7, "T1")}  # a large swap: the two sides move apart, not the size
    funded = _size(0.0001)  # a pool of a few dollars somebody fills: twelve in December
    assert _pools(POOLS, traded, _size(5), _size(1))[0] == [set()] * 4 and _pools(funded, POOLS)[0] == [set()] * 2


def test_a_pool_without_cc_is_held_the_same_way_when_we_can_price_it():
    two = {"q": ("A/USDX", 1_000, 60_000, None)}
    big = {"q": ("A/USDX", 1_000_000, 60_000_000, None)}
    assert _pools(two, big, worth={"q": 120e6})[0] == [set(), {"q"}]
    assert _pools(two, big, worth={"q": None})[0] == [set(), set()]  # in no dollar figure of ours either
    v7 = _run([lambda x: x.sizes("tradecraft", {"z": ("A/B V7", 40_000.0)}, "v7"), lambda x: x.sizes("tradecraft", {"z": ("A/B V7", 4e7)}, "v7")])
    assert v7[1][0]["names"] == ["A/B V7"]


# --- 5. a list by what the names held ---

def _lists(names: dict[str, tuple[float, float]], *gone: set[str], every: int = 300):
    full = {s: s for s in names}
    steps = [lambda x: (x.listed("temple", full), x.weigh("temple", names))]
    steps += [lambda x, cut=cut: x.listed("temple", {s: s for s in full if s not in cut}) for cut in gone]
    return _run(steps, every)


BOOKS = {"A/USDC": (800_000, 5e6), "A/B": (150_000, 1e5), "C/USDC": (90_000, 9e5), "D/USDC": (30_000, 1e5),
         **{f"X{i}/USDCx": (0.0, 0.0) for i in range(20)}}


def test_one_market_that_held_a_tenth_of_the_venue_is_said_though_it_is_one_of_many():
    a, b, c = _lists(BOOKS, {"A/B"}, set())
    assert not a and not c and b[0]["names"] == ["A/B"] and (b[0]["gone"], b[0]["of"]) == (1, 4)  # by its depth; back, it ends
    assert "1 of the 4 live markets it listed until 12:00 UTC is no longer on its list (A/B), so it is in no figure here" in _text(b)
    assert "1 of its 4 live markets is gone from its list (A/B). It may have renamed it" in watchdog._odd_line(b[0])
    assert _lists(BOOKS, {"C/USDC"})[1]  # by its volume
    assert not _lists(BOOKS, {"D/USDC"})[1]


def test_a_market_renamed_goes_on_being_said_after_its_new_name_has_the_weight():
    """Case T6, and every market moved to another dollar (T2): the collector weighs the list as it stands each tick."""
    now = {**{s: x for s, x in BOOKS.items() if s != "A/B"}, "Z/B": BOOKS["A/B"]}
    steps = [lambda x: (x.listed("temple", {s: s for s in BOOKS}), x.weigh("temple", BOOKS)),
             *[lambda x: (x.listed("temple", {s: s for s in now}), x.weigh("temple", {**now, "A/B": (0.0, 0.0)}))] * 6]
    found = _run(steps)
    assert not found[0] and [(x[0]["names"], x[0]["gone"], x[0]["of"]) for x in found[1:]] == [(["A/B"], 1, 4)] * 6


def test_closed_tickers_that_go_count_for_nothing():
    assert not _lists(BOOKS, {s for s in BOOKS if s.startswith("X")})[1]


def test_a_list_that_has_stood_without_them_for_a_day_is_the_list():
    out = _lists(BOOKS, *[{"A/USDC"}] * 26, every=3600)
    assert out[23] and not out[26]


def test_a_book_not_read_keeps_the_weight_it_had():
    steps = [lambda x: (x.listed("temple", dict.fromkeys(BOOKS, "n")), x.weigh("temple", BOOKS)),
             lambda x: (x.listed("temple", dict.fromkeys(BOOKS, "n")), x.weigh("temple", {"A/USDC": (None, None)})),
             lambda x: x.listed("temple", {s: "n" for s in BOOKS if s != "A/USDC"})]
    assert _run(steps)[2]


# --- 6. a token's depth, and a new name ---

def _depth(*ticks, read=("temple", "cantex"), out=None):
    return _run([lambda x, t=t: x.depths({"A": t} if t is not None else {}, set(read), out or {}) for t in ticks])


def test_a_token_whose_depth_went_is_noted_from_the_third_reading_until_it_is_back():
    whole, left = {"temple": 699_100.0, "cantex": 900.0}, {"cantex": 900.0}
    found = _depth(whole, left, left, left, whole)
    assert [len(x) for x in found] == [0, 0, 0, 1, 0]
    e, = gaps.build([], T0 + 900, since={}, stale={}, odd=found[3])
    assert e["short"] == "A's depth (from $700K to under $1K at 12:05 UTC)" and e["doubt"] and gaps.touching([e], "A")
    assert not gaps.touching([e], "B") and "—" not in e["text"]
    assert "A's depth fell from $700K to under $1K at 31 Dec 12:05 UTC" in watchdog._odd_line(found[3][0])
    assert _depth(whole, None, None, None)[3]  # gone from every list at once
    assert not any(_depth(whole, left, whole, left, whole))  # quotes taken away for one reading, 135 times in the archive


def test_a_depth_that_stays_down_a_day_is_the_depth():
    found = _run([lambda x, t=t: x.depths({"A": {"temple": t}}, {"temple"}, {}) for t in (700_000.0, *[900.0] * 300)])
    assert found[287] and not found[290]


def test_a_venue_not_read_is_no_fall_of_depth():
    whole, left = {"temple": 700_000.0, "cantex": 900.0}, {"cantex": 900.0}
    x, said = g.Guards(None), []
    for i, (now, read, out) in enumerate([(whole, {"temple", "cantex"}, {}), *[(left, {"cantex"}, {})] * 4,
                                          *[(left, {"temple", "cantex"}, {"temple": {"A"}})] * 4, *[(left, {"temple", "cantex"}, {})] * 4]):
        x.begin(T0 + i * 300)
        x.depths({"A": now}, read, out)
        said += x.end()
    assert not said


def test_a_halted_or_empty_book_is_said_once_and_not_again_as_depth_that_fell(tmp_path, monkeypatch):
    kora, seen = _kora(), []
    markets = kora.reads["markets"]
    kora.reads["markets"] = [dataclasses.replace(x, is_trading=x.symbol != "CBTC-trUSD") for x in markets]
    monkeypatch.setattr(g.Guards, "depths", lambda self, tokens, read, out, names=None: seen.append(out))
    said = _tick(tmp_path, monkeypatch, optional={"kora": kora})["summary"]["not_read"]
    assert "halted by Kora" in next(x for x in said if x["venue"] == "kora")["text"]
    assert "CBTC" in seen[0]["kora"] and "CC" not in seen[0]["kora"]


def test_books_cut_short_are_said_of_the_venue_not_of_each_token_on_it():
    """Case T4: Temple's books at five levels a side; every token on it lost its depth, for one reason."""
    x = g.Guards(None)
    for i, n in enumerate((50, 5, 5, 5, 5)):
        x.begin(T0 + i * 300)
        x.levels("temple", dict.fromkeys("abc", n))
        x.depths({"A": {"temple": 700_000.0 if n == 50 else 900.0}}, {"temple"} - x.cut(), {}, {"A": "aA"})
        found = x.end()
    assert [y["kind"] for y in found] == ["levels"]


def test_a_new_name_with_real_depth_is_told_once_and_never_joined_to_an_old_one():
    x = g.Guards(None)
    assert x.new_names({"A": 700_000.0, "B": 5.0}) == {}  # the first run knows what is there
    assert x.new_names({"A": 1.0, "B": 5.0, "C": 99_000.0}) == {}
    assert x.new_names({"C": 101_000.0}) == {"C": 101_000.0} == x.new_names({"C": 101_000.0})  # until it is out
    x.name_told("C")
    assert x.new_names({"C": 101_000.0}) == {}
    text = listings.token_message("C", 706_350, ["Temple"], ["cSOL"], T0)
    assert "a new token, C</b>\n$706.4K within 1% of its price on Temple" in text and "cSOL lost over 90% of its depth" in text
    assert "What to do: look at the venue" in text and "Nothing for you to do" in listings.token_message("C", 2e5, ["Temple"], [], T0)


# --- 7. levels and the dollars near the price ---

def _levels(*ticks):
    return _run([lambda x, n=n, d=d: x.levels("kora", dict.fromkeys("abc", n), dict.fromkeys("abc", d)) for n, d in ticks])


def test_books_sent_at_two_fifths_of_their_levels_are_said():
    found = _levels((50, 9e4), (20, 9e4), (20, 9e4), (50, 9e4))  # case h2: the dollars near the price hold on a deep venue
    assert [len(x) for x in found] == [0, 0, 1, 0] and "about 20 price levels instead of about 50, so" in _text(found[2])
    found = _levels((50, 9e4), (30, 4e4), (30, 4e4))
    assert found[2] and "and 44% of the dollars near their price" in _text(found[2])


def test_books_that_thin_out_for_one_reading_or_in_dollars_alone_are_let_be():
    assert not any(_levels((50, 9e4), (10, 1e4), (50, 9e4), (45, 1e4), (45, 1e4), (32, 8e4), (32, 8e4)))


# --- which pages and trades a note goes to ---

@pytest.mark.parametrize("venue, missing, market, on, off", [
    ("temple", "books_still", "CC/USDC", "CC EXAU", ""),          # CC's own book: every trade may go through it
    ("edel", "markets", "CC/USDCx", "CC EXAU", ""),               # so it was to 31 Dec 2026 on none of them
    ("cantex", "pools_size", "CC/USDCx", "CC EXAU", ""),
    ("cantex", "pools_size", "CC/CBTC", "CBTC", "CC EXAU"),
    ("oneswap", "pools_size", "cSOL/TUSDT", "CSOL TUSDT", "CC USDCX"),
    ("tradecraft", "pools_size", "EDELx/USDCx V7", "EDELX", "USDCX"),
    ("temple", "books_quote", "cSOL/SBC", "CSOL", "SBC EXAU"),
    ("kora", "books_odd", "CBTC-trUSD", "CBTC", "TRUSD EXAU"),
])
def test_a_note_is_beside_what_it_touches(venue, missing, market, on, off):
    e = [{"venue": venue, "name": venue, "missing": missing, "markets": [market], "affects": ["prices"]}]
    assert all(gaps.touching(e, k) for k in on.split()) and not any(gaps.touching(e, k) for k in off.split())


def test_the_home_page_knows_the_same_kinds_and_book_venues():
    page = (Path(gaps.__file__).parent / "site" / "index.html").read_text()
    kinds = page.split("const GAP_BY_MARKET = ")[1].split(";")[0]
    assert json.loads(kinds) == list(gaps.BY_MARKET)
    assert json.dumps(list(gaps.BOOK_VENUES)) + ".includes(x.venue)" in page
    assert set(gaps.BOOK_VENUES) == set(m.BOOK_TAKER_FEE)


@pytest.mark.skipif(not shutil.which("node"), reason="node reads the page's own script")
def test_the_home_page_puts_every_note_where_python_does():
    page = (Path(gaps.__file__).parent / "site" / "index.html").read_text()
    script = page[page.index("const gapsOf = "):page.index("const andList = ")]
    markets = {"temple": ["CC/USDC", "cSOL/SBC", "CBTC/eXAU"], "kora": ["CC-USDCx", "CBTC-trUSD"], "edel": ["CC/USDCx"],
               "cantex": ["CC/CBTC", "CC/USDCx"], "oneswap": ["cSOL/TUSDT", "EDELx/USDCx"], "tradecraft": ["Amulet/RIZE V7", "EDELx/MOD V7"]}
    kinds = [k for k in (*gaps.SAID.values(), "markets", "all", "books", "volume", "pairs") if k != "depth_fell"]
    entries = [{"venue": v, "missing": k, "markets": [x], "affects": ["prices"]} for v, xs in markets.items() for x in xs for k in kinds]
    entries += [{"venue": v, "missing": k, "markets": [], "affects": ["prices"]} for v in markets for k in ("route", "volume_odd", "levels", "all")]
    entries += [{"venue": None, "missing": "depth_fell", "markets": [k], "affects": ["prices"]} for k in ("cSOL", "CC")]
    entries += [{"venue": "supanova", "missing": "coins", "markets": x, "affects": ["prices"]} for x in (["CC", "EDELx"], ["NEOPRIME"])]
    keys = ["CC", "CBTC", "CSOL", "EDELX", "USDCX", "TUSDT", "SBC", "RIZE", "EXAU", "NEOPRIME"]
    out = subprocess.run(["node", "-e", f"const D = {{summary: {{not_read: {json.dumps(entries)}}}}};\n{script}\n"
                          f"const all = D.summary.not_read;\nconsole.log(JSON.stringify({json.dumps(keys)}.map((k) => gapsFor(k, 'prices').map((x) => all.indexOf(x)))));"],
                         capture_output=True, text=True, timeout=60, check=True).stdout
    for k, got in zip(keys, json.loads(out), strict=True):
        assert [entries[i] for i in got] == gaps.touching(entries, k), k


# --- who has to do what ---

def test_the_owner_is_asked_only_for_what_does_not_end_by_itself():
    def told(kind, **x):
        odd = [{"venue": "temple", "kind": kind, "since": T0, **x}]
        return watchdog.check({"t": T0 + 900, "status": "ok", "odd": odd}, {}, datetime.fromtimestamp(T0 + 901, UTC))[0]
    assert told("price", names=["A/USDC"], prices={"A/USDC": [1.0, 10.0, 1.0]}).endswith(watchdog.ACT)
    assert told("quote", names=["A/SBC"], quotes={"SBC": 9.9}).endswith(watchdog.ACT)
    for text in (told("size", names=["CC/A"], times={"CC/A": 50.0}), told("still", names=["A/USDC"], off={"A/USDC": 0.03}),
                 told("depth", token="A", was=7e5, now=0)):
        assert text.endswith(watchdog.NO_ACT)


def test_two_books_out_at_once_are_one_sentence():
    two = {"venue": "temple", "kind": "still", "since": T0, "names": ["A/B", "A/USDC"], "off": {"A/B": 0.03, "A/USDC": 0.03}}
    assert "A/B, A/USDC have not changed while" in watchdog._odd_line(two) and "Left out until they move." in watchdog._odd_line(two)
    pair = {("temple", "A/USDC"): (100.0, 900_000), ("temple", "A/B"): (100.0, 90_000), KORA: (100.2, 60_000)}
    _, found = _prices(pair, {k: (p * 10 if k != KORA else p, d) for k, (p, d) in pair.items()})
    assert "the prices of its A/B and A/USDC books are far from their last ones and from the other venues', so they are" in _text(found[1])
    assert "the prices of A/B, A/USDC are far from" in watchdog._odd_line(found[1][0])


# --- through the collector: ticks on one state folder ---

def _left_out(out: dict, missing: str) -> dict:
    e, = [x for x in out["summary"]["not_read"] if x["missing"] == missing]
    assert e in out["execution"]["not_read"] and e in out["tokens"]["not_read"]
    return e


def _token(out: dict, key: str) -> dict:
    return next(t for t in out["tokens"]["tokens"] if t["key"] == key)


def test_the_collector_leaves_out_a_book_whose_price_jumped(tmp_path, monkeypatch):
    kora = {"kora": _kora()}
    before = _tick(tmp_path, monkeypatch, optional=kora)
    books = {"CC/USDCx": _book("CC/USDCx", "0.1172", "50000", "0.00001"), "CBTC/USDCx": _book("CBTC/USDCx", "837000", "0.5", "10")}
    temple = _Venue(tickers=[SimpleNamespace(symbol=s) for s in books], order_book=lambda s, *_: books[s], settled_volume={
        "markets": [{"symbol": s, "quote_volume": "1000000"} for s in books], "total_volume_usd": "2000000"})
    out = _tick(tmp_path, monkeypatch, optional={**kora, "temple": temple})
    e = _left_out(out, "books_odd")
    assert e["venue"] == "temple" and e["markets"] == ["CBTC/USDCx"] and "$837,000" in e["text"]
    was, now = _token(before, "CBTC"), _token(out, "CBTC")
    assert "temple" in was["venues"] and "temple" not in now["venues"] and now["price_usd"] == pytest.approx(was["price_usd"], rel=5e-3)
    assert not [b for b in out["pools"]["books"]["CBTC"].values() if b["venue"] == "temple"]
    assert "markets" not in {x["missing"] for x in out["summary"]["not_read"] if x["venue"] == "temple"}  # said once, with its reason
    assert "CBTC/USDCx" not in (out["summary"].get("temple_unread") or {})


def test_the_volume_of_a_book_left_out_is_on_no_price_of_ours(tmp_path, monkeypatch):
    """Temple's among them since the self-check counts its unread books too (31 Dec 2026): both have to say one share."""
    _tick(tmp_path, monkeypatch, optional={"temple": _temple()})
    t = _temple(**{"eXAU/USDC": _book("eXAU/USDC", "35500", "5", "5")})
    out = _tick(tmp_path, monkeypatch, optional={"temple": t})
    assert _left_out(out, "books_odd")["markets"] == ["CBTC/eXAU", "eXAU/USDC"]  # and the one quoted in it
    r = sc.Result()
    sc._spot_totals(out["venues"], r, out["pools"])
    assert not r.findings and out["venues"]["spot_priced_share"] < 0.95


def _by(book, price):
    side = lambda levels: tuple(dataclasses.replace(lv, price=lv.price * D(str(price))) for lv in levels)  # noqa: E731
    return dataclasses.replace(book, bids=side(book.bids), asks=side(book.asks))


@pytest.mark.parametrize("keyed, public, said, usd", [
    (10, 1, "route", 83_700),       # our key's book alone is wrong: the public one stands in, and nothing is left out
    (10, 10, "books_odd", None),    # Temple itself is wrong, on both routes
    (15, 10, "books_odd", None)])   # both wrong, and not alike: read by the other route and left out all the same
def test_one_book_wrong_by_one_route_or_by_both_is_said_once(tmp_path, monkeypatch, keyed, public, said, usd):
    monkeypatch.setattr(temple_routes, "ON", True)
    for k in ("AGAIN_S", "PACE_S", "WAIT_S"):
        monkeypatch.setattr(temple_routes, k, 0.0)
    kora = {"kora": _kora()}
    _tick(tmp_path, monkeypatch, optional={**kora, "temple": _two_routes()})
    wrong = lambda f: lambda b, n: _by(b, f) if b.symbol == "CBTC/USDC" else b  # noqa: E731
    out = _tick(tmp_path, monkeypatch, optional={**kora, "temple": _two_routes(wrong(keyed), wrong(public))})
    e = _left_out(out, said)
    assert e["markets"] == ["CBTC/USDC"] and [x["missing"] for x in out["summary"]["not_read"] if x["venue"] == "temple"] == [said]
    assert [x["kind"] for x in out["summary"]["odd"]] == [{"route": "route", "books_odd": "price"}[said]]
    at = _token(out, "CBTC")["venues"].get("temple")
    assert at is None if usd is None else at["price_usd"] == pytest.approx(usd, rel=1e-3)


def test_books_read_by_the_other_route_name_only_those_in_our_figures():
    def step(x):
        x._say("temple", "route", names=["A/USDC", "B/USDC", "C/USDC"], why="refused", whole=True)
        x.still("temple", "A/USDC", T0 - 3000, 0.04)
    found, = _run([step])
    route = next(x for x in found if x["kind"] == "route")
    assert route["names"] == ["B/USDC", "C/USDC"] and not route["whole"]
    assert "the B/USDC and C/USDC order books we read with our account key cannot be read" in _text(found)


def test_every_book_of_a_venue_left_out_is_not_a_venue_whose_books_were_not_read(tmp_path, monkeypatch):
    kora = {"kora": _kora()}
    _tick(tmp_path, monkeypatch, optional={**kora, "temple": _two_routes()})
    wrong = lambda b, n: _by(b, 10)  # noqa: E731  - on both routes: on our key's alone the public one stands in
    out = _tick(tmp_path, monkeypatch, optional={**kora, "temple": _two_routes(wrong, wrong)})
    said = [x for x in out["summary"]["not_read"] if x["venue"] == "temple"]  # USDC at $10 is no dollar either: a reason of its own
    assert {x["missing"] for x in said} == {"books_odd", "books_quote"}
    names = [s for x in said for s in x["markets"]]
    assert len(names) == len(set(names)) and not out["summary"]["temple_priced"]
    owner = watchdog._troubles(out["summary"], out["summary"]["t"] + watchdog.STALE_S + 60, False)
    assert "they answer, and each is left out for its price" in owner["temple_book"][1] and "our key" not in owner["temple_book"][1]
    r = sc.Result()
    sc._gaps_said({k: out[k] for k in ("summary", "venues", "pools", "tokens", "execution")}, out["summary"], r)
    assert not [x for x in r.findings if "temple" in str(x)]


def test_the_collector_leaves_out_a_cc_book_whose_price_jumped(tmp_path, monkeypatch):
    before = _tick(tmp_path, monkeypatch, optional={"kora": _kora()})
    out = _tick(tmp_path, monkeypatch, optional={"kora": _kora({**_books(), "CC-USDCx": _book("CC-USDCx", "1.172", "20000", "0.0001")})})
    e = _left_out(out, "books_odd")
    assert (e["venue"], e["markets"]) == ("kora", ["CC-USDCx"])
    assert out["summary"]["cc_usd"] == pytest.approx(before["summary"]["cc_usd"], rel=5e-3)
    assert "kora" not in out["summary"]["cc_depth_by_venue"]


def test_the_collector_converts_nothing_through_a_dollar_token_that_is_none(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch, optional={"temple": _temple(sbc="9.99")})
    e = _left_out(out, "books_quote")
    assert e["markets"] == ["cSOL/SBC"] and "SBC, the dollar token cSOL/SBC is quoted in, trades at $9.99" in e["text"]
    csol = _token(out, "CSOL")
    assert csol["venues"]["temple"]["market"] == "cSOL/USDC" and "books" not in csol["venues"]["temple"] and csol["price_usd"] == pytest.approx(60, rel=2e-3)
    assert "cSOL/SBC" not in (out["summary"].get("temple_unread") or {})
    off = _tick(tmp_path / "b", monkeypatch, optional={"temple": _temple(sbc="0.95")})  # inside the band: what it trades for
    assert not [x for x in off["summary"]["not_read"] if x["missing"] == "books_quote"]
    assert _token(off, "CSOL")["venues"]["temple"]["books"] == 2


def test_the_collector_converts_nothing_through_a_trusd_that_is_no_dollar(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch, optional={"kora": _kora(_books(trusd="0.80"))})
    e = _left_out(out, "books_quote")
    assert (e["venue"], e["markets"]) == ("kora", ["CBTC-trUSD", "eXAU-trUSD"]) and "trUSD, the dollar token" in e["text"]
    assert "kora" not in _token(out, "CBTC")["venues"] and "kora" in out["summary"]["cc_depth_by_venue"]


def test_the_collector_leaves_out_a_pool_whose_size_jumped(tmp_path, monkeypatch):
    more = [_state("cETH", "100000", "4")]
    _tick(tmp_path, monkeypatch, states=more)
    base = [_state("USDCx", "30000", "3540"), _state("CBTC", "1000000", "1.4"), _state("eXAG", "200000", "418"),
            _state("USDM1", "500000", "59000"), _state("TRKXRWA", "300000", "330"), *more]
    big = [dataclasses.replace(p, reserve_a=p.reserve_a * 1000, reserve_b=p.reserve_b * 1000) if p.pool_id == "pool-CBTC" else p for p in base]
    out = _tick(tmp_path, monkeypatch, cantex={"pool_states": big})
    e = _left_out(out, "pools_size")
    assert e["markets"] == ["CC/CBTC"] and "1,000 times up" in e["text"]
    assert "CC/CBTC" not in {p["pair"] for p in out["lp"]["pools"]} and sum(p["tvl_usd"] for p in out["lp"]["pools"]) < 1e6


def test_a_frozen_cc_book_is_told_by_the_other_venues(tmp_path, monkeypatch):
    """Case k: Temple's CC book stood still with CC 3% dearer everywhere else, and was "best" for 80 minutes."""
    kora = lambda mid: {"kora": _kora({**_books(), "CC-USDCx": _book("CC-USDCx", mid, "20000", "0.00001")})}  # noqa: E731
    first = _tick(tmp_path, monkeypatch, optional=kora("0.1172"))
    path = next(tmp_path.rglob("books_still.json"))
    held = json.loads(path.read_text())
    held["temple"]["at"]["CC/USDCx"] = int(time.time()) - 1200  # as twenty minutes later
    path.write_text(json.dumps(held))
    second = _tick(tmp_path, monkeypatch, optional=kora("0.1208"))  # Kora moves; it is seen from the next reading
    assert "temple" in second["summary"]["cc_depth_by_venue"] and first["summary"]["cc_usd"] == pytest.approx(0.1172, rel=2e-3)
    held = json.loads(path.read_text())
    held["temple"]["at"]["CC/USDCx"] = int(time.time()) - 1500
    path.write_text(json.dumps(held))
    out = _tick(tmp_path, monkeypatch, optional=kora("0.1208"))
    e = _left_out(out, "books_still")
    assert (e["venue"], e["markets"]) == ("temple", ["CC/USDCx"]) and "has not changed since" in e["text"]
    assert "temple" not in out["summary"]["cc_depth_by_venue"] and out["summary"]["cc_usd"] == pytest.approx(0.1208, rel=5e-3)
    assert "CC/USDCx" not in (out["summary"].get("temple_unread") or {})


def test_a_book_whose_dollar_token_has_no_price_keeps_its_weight(tmp_path, monkeypatch):
    """cSOL/SBC is not asked for while SBC's own book is empty: it still holds what it held (their "in SBC" of case d1)."""
    _tick(tmp_path, monkeypatch, optional={"temple": _temple()})
    t = _temple(**{"SBC/USDC": dataclasses.replace(_book("SBC/USDC", "0.999", "1", "0.0001"), bids=())})
    out = _tick(tmp_path, monkeypatch, optional={"temple": t})
    held = json.loads(next(tmp_path.rglob("guards.json")).read_text())["lists"]["temple"]
    assert held["cSOL/SBC"]["d"] > 1000 and not held["SBC/USDC"]["d"]
    assert "in SBC" in str(out["summary"]["not_read"]) or "against SBC" in str(out["summary"]["not_read"])


def test_the_collector_weighs_what_left_a_list(tmp_path, monkeypatch):
    """Case T6: Temple renames cSOL. Two of its markets went, holding most of what it has here."""
    _tick(tmp_path, monkeypatch, optional={"temple": _temple()})
    t = _temple()
    t.reads["tickers"] = [x for x in t.reads["tickers"] if not x.symbol.startswith("cSOL")]
    out = _tick(tmp_path, monkeypatch, optional={"temple": t})
    e = _left_out(out, "list")
    assert e["markets"] == ["cSOL/SBC", "cSOL/USDC"] and "2 of the 7 live markets it listed" in e["text"]
    again = _tick(tmp_path, monkeypatch, optional={"temple": t})
    assert _left_out(again, "list")["markets"] == e["markets"]  # and at the next reading
    t = _temple()
    t.reads["tickers"] = [x for x in t.reads["tickers"] if x.symbol != "CC/USDA"]  # a closed one goes
    quiet = _tick(tmp_path / "b", monkeypatch, optional={"temple": _temple()})
    quiet = _tick(tmp_path / "b", monkeypatch, optional={"temple": t})
    assert "list" not in {x["missing"] for x in quiet["summary"]["not_read"]}
