"""Temple's order books by two routes: our account key's and the public one beside it (review of 30 Dec 2026, step 4).

The keyed books cut to five levels, ten times over in price, standing still or refused left the site with the wrong
Temple, or with none; the same books are given without a key. All figures here are made up."""

from __future__ import annotations

import inspect
import json
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import collect  # noqa: E402
import gaps  # noqa: E402
import guards  # noqa: E402
import temple_routes as tr  # noqa: E402
import watchdog as wd  # noqa: E402
import xfigures  # noqa: E402
from cantonvenues import TempleAdapter  # noqa: E402
from cantonvenues.core.models import BookLevel  # noqa: E402
from cantonvenues.core.venue import VenueRequestError  # noqa: E402
from test_accuracy_batch1 import TEMPLE_CC_MID, _book, _tick, _Venue  # noqa: E402

D = Decimal
CC, CBTC, SBC = "CC/USDC", "CBTC/USDC", "SBC/USDC"


# --- one tick's reading, book by book ---------------------------------------------------------------------------

def _cut(book, n):
    return replace(book, bids=book.bids[:n], asks=book.asks[:n])


def _by(book, price=1, size=1):
    side = lambda levels: tuple(BookLevel(lv.price * D(str(price)), lv.size * D(str(size))) for lv in levels)  # noqa: E731
    return replace(book, bids=side(book.bids), asks=side(book.asks))


class Two:
    """Temple by two routes. ``keyed`` and ``public`` answer (symbol, how many times it was asked before) with a book, or raise."""

    has_key = True

    def __init__(self, keyed=None, public=None, books=None):
        self.books = books or {CC: _book(CC, "0.2", "1000", "0.0001")}
        self.answers = {"keyed": keyed or (lambda b, n: b), "public": public or (lambda b, n: b)}
        self.asked: list[tuple[str, str]] = []

    def _give(self, route, symbol):
        n = self.asked.count((route, symbol))
        self.asked.append((route, symbol))
        got = self.answers[route](replace(self.books[symbol], timestamp=datetime.now(UTC)), n)
        if isinstance(got, Exception):
            raise got
        return got

    async def order_book(self, symbol, depth):
        return self._give("keyed", symbol)

    async def public_order_book(self, symbol):
        return self._give("public", symbol)

    async def tickers(self):
        return [SimpleNamespace(symbol=s) for s in self.books]

    async def listed_volumes(self):
        return {s: (D(1000), D(1)) for s in self.books}


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    for k in ("AGAIN_S", "PACE_S", "WAIT_S"):
        monkeypatch.setattr(tr, k, 0.0)


async def _read(temple, state=None, symbol=CC):
    two = tr.Routes(temple, {} if state is None else state, 600)
    first = await two.book(symbol)
    return two, (await two.again(symbol, first) if first is not None else None)


def _hour(near: float, mid: float = 0.2, now: int | None = None) -> dict:
    """The state of a market read every five minutes for the last hour."""
    now = now or int(time.time())
    return {"books": {CC: {"near": [[now - 300 * k, near] for k in range(11, 0, -1)], "mid": [now - 300, mid]}}}


NEAR = tr._near(_book(CC, "0.2", "1000", "0.0001"))


async def test_two_equal_books_are_one_reading_and_nothing_is_said():
    temple = Two()
    two, book = await _read(temple)
    assert len(book.bids) == 60 and not two.off and not two.notes
    assert sorted(temple.asked) == [("keyed", CC), ("public", CC)]


@pytest.mark.parametrize(("keyed", "why"), [
    (lambda b, n: _cut(b, 5), "short"),
    (lambda b, n: _cut(b, 24), "short"),  # 40% of its levels
    (lambda b, n: _by(b, price=10), "price"),
    (lambda b, n: _by(b, size=D("0.4")), "size"),
    (lambda b, n: _by(b, size=1000), "size"),
    (lambda b, n: replace(b, asks=()), "unusable"),
    (lambda b, n: replace(b, timestamp=b.timestamp - timedelta(hours=1)), "unusable"),
])
async def test_a_keyed_book_that_differs_twice_gives_way_to_the_public_one(keyed, why):
    temple = Two(keyed)
    two, book = await _read(temple, _hour(NEAR))
    assert (len(book.bids), float(book.mid_price), tr._near(book)) == (60, pytest.approx(0.2), pytest.approx(NEAR))
    assert two.off[CC]["why"] == why
    assert temple.asked.count(("keyed", CC)) == 2  # it was looked at twice before it was called wrong
    if why == "short":
        assert two.off[CC]["was"] == 60 and two.off[CC]["now"] in (5, 24)


async def test_a_difference_of_one_instant_is_no_fault():
    # Temple's makers pull and put back their largest orders within about a second
    two, book = await _read(Two(lambda b, n: _cut(b, 5) if n == 0 else b), _hour(NEAR))
    assert len(book.bids) == 60 and not two.off


@pytest.mark.parametrize("public", [lambda b, n: _cut(b, 5), lambda b, n: _by(b, price=10), lambda b, n: _by(b, size=D("0.1")),
                                    lambda b, n: replace(b, bids=()), lambda b, n: VenueRequestError("HTTP 429: slow down"),
                                    lambda b, n: VenueRequestError("unexpected"), lambda b, n: TimeoutError()])
async def test_a_wrong_or_silent_public_route_never_costs_the_keyed_book(public):
    two, book = await _read(Two(public=public), _hour(NEAR))
    assert (len(book.bids), float(book.mid_price), tr._near(book)) == (60, pytest.approx(0.2), pytest.approx(NEAR))
    assert not two.off


@pytest.mark.parametrize(("refusal", "error"), [
    (VenueRequestError("HTTP 429: rate limit exceeded"), "HTTP 429"), (VenueRequestError("unexpected orderbook response: {'x': 1}"), "an answer we cannot read"),
    (TimeoutError(), "no answer in time")])
async def test_a_refused_keyed_book_is_read_by_the_public_route_at_once(refusal, error):
    temple = Two(lambda b, n: refusal)
    two, book = await _read(temple)
    assert len(book.bids) == 60 and two.off[CC] == {"why": "refused", "error": error}
    assert temple.asked.count(("public", CC)) == 1


async def test_a_refused_route_is_not_asked_for_every_book():
    books = {f"T{i}/USDC": _book(f"T{i}/USDC", "2", "100", "0.001") for i in range(9)}
    temple = Two(lambda b, n: VenueRequestError("HTTP 429"), books=books)
    two = tr.Routes(temple, {}, 600)
    for s in books:
        assert await two.again(s, await two.book(s))
    assert sum(r == "keyed" for r, _ in temple.asked) == 2 * tr.GIVE_UP and len(two.off) == 9


async def test_neither_route_raises_and_a_closed_market_does_not():
    down = lambda b, n: VenueRequestError("HTTP 502")  # noqa: E731
    with pytest.raises(VenueRequestError, match="HTTP 502, and no public book either"):
        await tr.Routes(Two(down, down), {}, 600).book(CC)
    closed = lambda b, n: VenueRequestError("HTTP 404: Symbol not supported")  # noqa: E731
    empty = lambda b, n: replace(b, bids=(), asks=())  # noqa: E731
    for public in (empty, down):
        assert await tr.Routes(Two(closed, public), {}, 600).book(CC) is None


async def test_the_list_of_markets_comes_from_the_public_route_when_the_key_is_refused():
    temple = Two()

    async def no(*_):
        raise VenueRequestError("HTTP 401: API_KEY_AUTH_FAILED")
    temple.tickers = no
    two = tr.Routes(temple, {}, 600)
    assert [t.symbol for t in await two.tickers()] == [CC]
    assert await two.book(CC) and ("keyed", CC) not in temple.asked and two._first[CC][3] == ("keyed", "refused", "HTTP 401")


async def test_a_book_that_stopped_on_one_route_alone_is_seen_at_the_next_tick(monkeypatch):
    state, now = {}, int(time.time())
    for k, wrong in (("keyed", True), ("public", False)):
        state.clear()
        for tick in range(3):
            stands = lambda b, n: b  # noqa: E731
            moves = lambda b, n, tick=tick: _by(b, size=1 + D(tick) / 1000)  # noqa: E731
            two = tr.Routes(Two(**{"keyed": moves, "public": moves, k: stands}), state, 600)
            two.now = now + 300 * tick
            book = await two.again(CC, await two.book(CC))
            assert bool(two.off) == (wrong and tick > 0), (k, tick)
            if tick:
                assert book.bids[0].size == 1000 * (1 + D(tick) / 1000)  # the one that moves is published


async def test_a_thin_book_is_read_once_more_and_the_second_reading_is_published():
    thin = lambda b, n: _by(b, size=D("0.1")) if n == 0 else b  # noqa: E731
    temple = Two(thin, thin)
    two, book = await _read(temple, _hour(NEAR))
    assert tr._near(book) == pytest.approx(NEAR) and not two.off
    assert temple.asked == [("keyed", CC), ("public", CC), ("public", CC)] and "10% of its usual depth, 100%" in two.notes[0]


async def test_a_book_thin_both_times_is_real_and_thin_without_an_hour_behind_it_is_not_asked_again():
    low = lambda b, n: _by(b, size=D("0.1"))  # noqa: E731
    two, book = await _read(Two(low, low), _hour(NEAR))
    assert tr._near(book) == pytest.approx(NEAR / 10) and not two.off
    temple = Two(low, low)
    await _read(temple)
    assert len(temple.asked) == 2


async def test_the_second_readings_of_a_tick_have_a_limit(monkeypatch):
    monkeypatch.setattr(tr, "AGAIN_LIMIT_S", 0.0)
    temple = Two(lambda b, n: _cut(b, 5))
    two, book = await _read(temple)
    assert len(temple.asked) == 2 and two.off and len(book.bids) == 60  # judged by the first look alone


# --- the collector, the words and the owner ---------------------------------------------------------------------

def _temple(keyed=None, public=None, **more):
    books = {CC: _book(CC, TEMPLE_CC_MID, "50000", "0.00001"), CBTC: _book(CBTC, "83700", "0.5", "1"), SBC: _book(SBC, "0.999", "90000", "0.0001"),
             "USDC/USDCx": _book("USDC/USDCx", "1", "5000", "0.0001")}
    two = Two(keyed, public, books)
    volume = {CC: "4000000", CBTC: "1000000", SBC: "50000"}
    v = _Venue(tickers=[SimpleNamespace(symbol=s) for s in books], order_book=lambda s, *_: two._give("keyed", s),
               public_order_book=lambda s: two._give("public", s), listed_volumes={s: (D(x), None) for s, x in volume.items()},
               settled_volume={"markets": [{"symbol": s, "quote_volume": x} for s, x in volume.items()],
                               "total_volume_usd": str(sum(map(float, volume.values())))}, **more)
    v.two = two
    return v


def _row(out):
    return next(x for x in out["venues"]["venues"] if x["id"] == "temple")


def _said(out):
    return [x for x in out["summary"]["not_read"] if x["venue"] == "temple"]


def test_switched_off_the_public_books_are_never_asked_for(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "ON", False)
    temple = _temple(lambda b, n: _cut(b, 5))
    out = _tick(tmp_path, monkeypatch, optional={"temple": temple})
    assert temple.two.asked and all(route == "keyed" for route, _ in temple.two.asked)
    assert not list(tmp_path.rglob("temple_routes.json"))
    assert "Order books from Temple's API (account key); settled" in _row(out)["note"] and not _said(out)


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(tr, "ON", True)


def test_switched_on_with_two_equal_routes_the_figures_are_the_same(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "ON", False)
    off = _tick(tmp_path / "off", monkeypatch, optional={"temple": _temple()})
    monkeypatch.setattr(tr, "ON", True)
    out = _tick(tmp_path / "on", monkeypatch, optional={"temple": _temple()})
    assert out["summary"]["cc_depth_1pct_usd"] == off["summary"]["cc_depth_1pct_usd"] and out["summary"]["cc_usd"] == off["summary"]["cc_usd"]
    assert out["pools"]["books"] == off["pools"]["books"] and not _said(out)
    assert "(account key, held against its public route)" in _row(out)["note"]


@pytest.mark.parametrize(("keyed", "says"), [
    (lambda b, n: _cut(b, 5), "the order books we read with our account key come with about 5 price levels instead of 60"),
    (lambda b, n: VenueRequestError("HTTP 429: too many"), "the order books we read with our account key cannot be read")])
def test_the_site_keeps_temples_books_and_says_where_they_come_from(tmp_path, monkeypatch, on, keyed, says):
    good = _tick(tmp_path / "good", monkeypatch, optional={"temple": _temple()})
    out = _tick(tmp_path / "bad", monkeypatch, optional={"temple": _temple(keyed)})
    assert out["summary"]["cc_depth_1pct_usd"] == good["summary"]["cc_depth_1pct_usd"] and out["summary"]["temple_priced"] is True
    (x,) = _said(out)
    assert x["missing"] == "route" and x["affects"] == ["prices"] and says in x["text"] and not x.get("markets")
    assert "read from its public route here, which needs no key. No figure here leaves them out." in x["text"]
    assert "(its public route)" in _row(out)["note"] and _row(out)["status"] == "priced"
    assert gaps.line([x], "Not in these figures:").startswith("Read by another route: Temple's order books (its public route since ")
    assert xfigures._left({"not_read": [x]}, "CBTC") == "" and not gaps.hides([x], "kora", "prices", int(time.time()))  # it is all there


def test_one_market_by_the_other_route_is_said_of_that_market(tmp_path, monkeypatch, on):
    out = _tick(tmp_path, monkeypatch, optional={"temple": _temple(lambda b, n: _by(b, price=10) if b.symbol == CBTC else b)})
    (x,) = _said(out)
    assert x["markets"] == [CBTC] and "the CBTC/USDC order book we read with our account key shows another price than its public one, so it is read" in x["text"]
    token = next(t for t in out["tokens"]["tokens"] if t["key"] == "CBTC")
    assert token["venues"]["temple"]["price_usd"] == pytest.approx(83700, rel=1e-3)
    assert "held against its public route" in _row(out)["note"]


def test_with_no_key_at_all_the_public_route_prices_temple(tmp_path, monkeypatch, on):
    temple = _temple()
    temple.has_key = False
    out = _tick(tmp_path, monkeypatch, optional={"temple": temple})
    assert out["summary"]["temple_priced"] is True and all(route == "public" for route, _ in temple.two.asked)
    assert _said(out)[0]["missing"] == "route"


def test_both_routes_down_is_temple_not_read_as_before(tmp_path, monkeypatch, on):
    no = lambda b, n: VenueRequestError("HTTP 502")  # noqa: E731
    out = _tick(tmp_path, monkeypatch, optional={"temple": _temple(no, no)})
    assert not out["summary"].get("temple_priced") and "route" not in {x["missing"] for x in _said(out)}
    assert any(x["missing"] == "books" for x in _said(out))


def _finding(since, **more):
    return {"venue": "temple", "kind": "route", "since": since, "names": [CC, CBTC], "whole": True, "why": "short", "now": 5, "was": 60, **more}


# --- a failure of our own in the comparison costs no book ---

def _breaks(monkeypatch, method: str, symbol: str = CC):
    """``Routes.method`` raises whenever it is called for ``symbol``."""
    real = getattr(tr.Routes, method)

    def raises(self, x, *more, **kw):
        if getattr(x, "symbol", x) == symbol:
            raise KeyError("a shape nobody saw")
        return real(self, x, *more, **kw)

    async def raises_awaited(self, x, *more, **kw):
        got = raises(self, x, *more, **kw)
        return await got
    monkeypatch.setattr(tr.Routes, method, raises_awaited if inspect.iscoroutinefunction(real) else raises)


def _figures(out, key="CC", symbol=CC):
    """What the files say of one Temple book and of what is computed from it alone."""
    books = {v: b for v, b in out["pools"]["books"].get(key, {}).items() if b["symbol"] == symbol}
    return json.dumps([books, out["summary"]["cc_usd"], out["summary"]["cc_depth_by_venue"], [p for p in out["execution"]["pairs"] if p["key"].startswith(key)]])


@pytest.mark.parametrize("method", ["_keyed", "_public", "_look", "_usable", "judge", "_since", "_usual", "_look_again", "_keep"])
def test_a_book_the_comparison_fails_on_is_published_as_with_the_switch_off(tmp_path, monkeypatch, caplog, method):
    keyed = lambda b, n: _by(b, size=D("0.7")) if b.symbol == CC else _cut(b, 5) if b.symbol == CBTC else b  # noqa: E731
    monkeypatch.setattr(tr, "ON", False)
    off = _tick(tmp_path / "off", monkeypatch, optional={"temple": _temple(keyed)})
    monkeypatch.setattr(tr, "ON", True)
    _breaks(monkeypatch, method)
    temple = _temple(keyed)
    caplog.clear()
    out = _tick(tmp_path / "on", monkeypatch, optional={"temple": temple})
    assert _figures(out) == _figures(off) and CC in _figures(out)
    assert out["summary"]["temple_priced"] is True and not out["summary"].get("temple_error")
    # the others are compared as usual: CBTC's keyed book is cut and gives way, and the site says so of it alone
    assert [x["markets"] for x in _said(out)] == [[CBTC]] and temple.two.asked.count(("public", CBTC)) == 2
    (state,) = (tmp_path / "on").rglob("temple_routes.json")
    assert set(json.loads(state.read_text())["books"]) == {CBTC, SBC, "USDC/USDCx"}
    # the log has it once, the owner's list too, the site's words do not
    (line,) = [r.getMessage() for r in caplog.records if "the comparison itself failed" in r.getMessage()]
    assert "CC/USDC (KeyError: 'a shape nobody saw')" in line
    (x,) = [x for x in out["summary"]["odd"] if x["kind"] == "compare"]
    assert x["names"] == [CC] and x["error"] == "KeyError" and not any(CC in e["text"] for e in out["summary"]["not_read"])


def test_a_comparison_that_fails_on_every_book_leaves_the_switched_off_figures(tmp_path, monkeypatch):
    keyed = lambda b, n: _by(b, size=D("0.7"))  # noqa: E731
    monkeypatch.setattr(tr, "ON", False)
    off = _tick(tmp_path / "off", monkeypatch, optional={"temple": _temple(keyed)})
    monkeypatch.setattr(tr, "ON", True)
    monkeypatch.setattr(tr.Routes, "judge", lambda *_: 1 / 0)
    out = _tick(tmp_path / "on", monkeypatch, optional={"temple": _temple(keyed)})
    assert out["pools"]["books"] == off["pools"]["books"] and out["execution"]["pairs"] == off["execution"]["pairs"] and not _said(out)


async def test_with_no_keyed_book_to_go_back_to_the_public_one_stands_and_is_said(monkeypatch):
    _breaks(monkeypatch, "_look_again")
    two, book = await _read(Two(lambda b, n: VenueRequestError("HTTP 429")))
    assert len(book.bids) == 60 and two.off == {CC: {"why": "refused", "error": "HTTP 429"}} and two.fails
    two, book = await _read(Two(lambda b, n: replace(b, bids=())))
    assert len(book.bids) == 60 and two.off == {CC: {"why": "unusable"}}


async def test_a_closed_or_refused_keyed_book_is_that_whatever_fails_here(monkeypatch):
    _breaks(monkeypatch, "_public")
    closed = Two(lambda b, n: VenueRequestError("HTTP 404: Symbol not supported"))
    assert await tr.Routes(closed, {}, 600).book(CC) is None
    with pytest.raises(VenueRequestError, match="HTTP 502"):
        await tr.Routes(Two(lambda b, n: VenueRequestError("HTTP 502")), {}, 600).book(CC)


async def test_what_was_kept_in_another_shape_costs_nothing_and_is_gone_a_tick_later():
    for state in ([], {"books": []}, {"books": {CC: {"near": 5, "keyed": [1, 2]}}}, {"books": {CC: []}}):
        two, book = await _read(Two(), state)
        assert len(book.bids) == 60
        two, book = await _read(Two(), two.state)
        assert len(book.bids) == 60 and not two.fails and set(two.held[CC]) == {"keyed", "public", "near", "mid"}


def test_a_record_that_cannot_be_written_costs_no_book(tmp_path, monkeypatch, on):
    write = collect.write_json

    def full(path, data):
        if path.name == "temple_routes.json":
            raise OSError("No space left on device")
        write(path, data)
    monkeypatch.setattr(collect, "write_json", full)
    out = _tick(tmp_path, monkeypatch, optional={"temple": _temple()})
    assert out["summary"]["temple_priced"] is True and [x["names"] for x in out["summary"]["odd"]] == [["its record"]]


def test_the_owner_hears_that_the_comparison_itself_fails():
    now = 1798700000
    x = {"venue": "temple", "kind": "compare", "since": now - 300, "names": [CC], "error": "KeyError"}
    s = {"t": now, "odd": [x], "sources": {}}
    assert not wd._troubles(s, now, False)
    got = wd._troubles({**s, "odd": [{**x, "since": now - 900}]}, now, False)
    assert set(got) == {"route:temple:compare"}
    text = got["route:temple:compare"][1]
    assert "the comparison itself fails (CC/USDC: KeyError)" in text and "as our account key gives them, so nothing is missing" in text
    both = wd._troubles({**s, "odd": [{**x, "since": now - 900}, _finding(now - 900)]}, now, False)
    assert set(both) == {"route:temple", "route:temple:compare"}
    said, _ = wd._check_site({**s, "status": "ok", "odd": [{**x, "since": now - 900}]}, {}, datetime.fromtimestamp(now, UTC))
    assert said.startswith("<b>cantonvenues.com cannot compare its two routes to order books</b>") and "Nothing for you to do" in said


NONE = lambda b, n: VenueRequestError("HTTP 503: nothing here")  # noqa: E731
T0 = 1798700000


async def _ticks(*public, state=None, keyed=None):
    """A tick every five minutes with ``public`` as each one's public route (None: Temple was not read at all). For each: what
    the owner was sent, and the findings. The collector's own file and the watchdog's are carried from one to the next."""
    state, g, told, out = {} if state is None else state, guards.Guards({}), {}, []
    for k, answer in enumerate(public):
        now = T0 + 300 * k
        g.begin(now)
        if answer is not None:
            two = tr.Routes(Two(keyed, answer), json.loads(json.dumps(state)), 600)
            two.now = now
            try:
                await two.again(CC, await two.book(CC))
            except VenueRequestError:
                pass
            two.end(g, collect.log, state.update)
            state = two.state
        found = g.end()
        summary = {"t": now, "status": "ok", "odd": found, "sources": {"temple_book": now}, "temple_priced": answer is not None and bool(two.published)}
        text, told = wd.check(summary, told, datetime.fromtimestamp(now + 5, UTC))
        out.append((text, found))
    return out, state


async def test_an_hour_without_the_public_route_is_told_once_and_so_is_its_end():
    good = lambda b, n: b  # noqa: E731
    out, state = await _ticks(good, *[NONE] * 40, *[good] * 4)
    sent = [(k, text) for k, (text, _) in enumerate(out) if text]
    assert [k for k, _ in sent] == [13, 42]  # an hour after the first tick without it; the second tick with it again
    gone, back = (text for _, text in sent)
    since = wd._when(T0 + 300)
    assert gone.startswith("<b>cantonvenues.com cannot compare its two routes to order books</b>\n")
    assert (f"Temple, since {since}: its public route has given no order book we can use (HTTP 503). The site shows the books as our account key "
            "gives them, so nothing is missing, and they are not being held against anything.") in gone and gone.endswith(wd.NO_ACT)
    assert back.startswith("<b>cantonvenues.com is whole again</b>\n") and f"since {since} is fine again" in back and back.count("\n") == 1
    assert "unchecked" not in state
    (x,) = out[20][1]  # the site says nothing of it: its figures are our key's, as before
    assert x["kind"] == "unchecked" and "unchecked" not in gaps.SAID and "unchecked" not in guards.OUT
    row = {"id": "temple", "name": "Temple", "kind": "Spot order book", "status": "priced", "volume_24h_usd": 9e6}
    assert not gaps.build([row], T0 + 6000, since={}, stale={}, odd=[x])


async def test_one_public_book_within_the_hour_starts_it_anew():
    good = lambda b, n: b  # noqa: E731
    out, _ = await _ticks(*[NONE] * 12, good, *[NONE] * 12)
    assert not any(text or found for text, found in out)
    late = lambda b, n: replace(b, timestamp=b.timestamp - timedelta(hours=1))  # noqa: E731  - it answers, with books an hour old
    out, _ = await _ticks(*[late] * 14)
    assert [k for k, (text, _) in enumerate(out) if text] == [12] and "no order book we can use. The site" in out[12][0]


async def test_an_hour_the_collector_stood_still_for_is_not_an_hour_without_the_route():
    out, state = await _ticks(NONE, state={"unchecked": [T0 - 7200, 1]})
    assert not out[0][1] and state["unchecked"] == [T0 - 7200, 2]
    for odd in (5, [1], ["a", 2], {"since": 1}):
        out, state = await _ticks(NONE, state={"unchecked": odd})
        assert state["unchecked"] == [T0, 1] and not out[0][1]


async def test_the_route_is_not_called_back_while_temple_is_not_read_at_all():
    """Told that the public route is gone, then our key's fails too: ten minutes later the owner would have read "is fine again"."""
    out, _ = await _ticks(*[NONE] * 14, *[None] * 5, *[NONE] * 3)
    assert [k for k, (text, _) in enumerate(out) if text] == [12]
    # nothing published by either route: Temple is not read, which is told as that, and not that its books are shown
    out, _ = await _ticks(*[NONE] * 14, keyed=NONE)
    assert not any(found for _, found in out)


async def test_a_failure_of_our_own_is_not_the_routes(monkeypatch):
    monkeypatch.setattr(tr.Routes, "_usable", lambda *_: 1 / 0)
    out, state = await _ticks(*[lambda b, n: b] * 14)
    assert "unchecked" not in state and all([x["kind"] for x in found] == ["compare"] for _, found in out)


def test_the_owner_hears_once_that_nothing_is_missing_and_there_is_nothing_to_do():
    now = 1798700000
    s = {"t": now, "odd": [_finding(now - 300)], "sources": {}}
    assert not wd._troubles(s, now, False)  # two readings: not yet
    got = wd._troubles({**s, "odd": [_finding(now - 900)]}, now, False)
    assert set(got) == {"route:temple"}
    text = got["route:temple"][1]
    assert "the order books we read with our account key come with about 5 price levels instead of 60" in text
    assert "The site reads the same books from Temple's public route instead, so no price or depth is missing" in text
    refused = wd._route_line(_finding(now - 900, why="refused", error="HTTP 429", now=None, was=None))
    assert "cannot be read (HTTP 429). The site" in refused


def test_every_reason_reads_as_a_sentence_for_all_books_two_and_one():
    for why in gaps.ROUTE:
        for names, whole in (([CC, CBTC], True), ([CC, CBTC], False), ([CC], False)):
            text = gaps.route_words(_finding(1, why=why, names=names, whole=whole))
            assert "{" not in text and "None" not in text
            assert (" order books " in text) == (len(names) == 2)


def test_a_route_finding_reaches_the_reader_through_the_guards():
    g = guards.Guards({})
    g.begin(1798700000)
    two = SimpleNamespace(off={CC: {"why": "price"}, CBTC: {"why": "price"}, SBC: {"why": "size"}}, published=4)
    tr.Routes.said(two, g)
    (x,) = g.end()
    assert x["kind"] == "route" and x["why"] == "price" and x["names"] == [CBTC, CC, SBC] and not x["whole"]


# --- what the page says -----------------------------------------------------------------------------------------

KEY, HELD = "account key", "held against its public route"


@pytest.mark.parametrize(("keyed", "public", "breaks", "row", "page"), [
    (None, None, None, f"({KEY}, {HELD})", "account key and held at this reading against the same books Temple gives "),
    (None, lambda b, n: VenueRequestError("HTTP 503"), None, f"({KEY})", "account key. Temple also gives its books "),
    (None, lambda b, n: replace(b, timestamp=b.timestamp - timedelta(hours=1)), None, f"({KEY})", "account key. Temple also gives its books "),
    (None, None, (CC, CBTC, SBC, "USDC/USDCx"), f"({KEY})", "account key. Temple also gives its books "),
    (None, lambda b, n: VenueRequestError("HTTP 503") if b.symbol == CBTC else b, None, f"({KEY}, some {HELD})", "account key, and some of them were held at this "),
    (None, None, (CC,), f"({KEY}, some {HELD})", "account key, and some of them were held at this "),
    (lambda b, n: _cut(b, 5) if b.symbol == CBTC else b, None, None, f"({KEY}, {HELD})", "account key, but for CBTC/USDC, read right now "),
    (lambda b, n: _cut(b, 5), None, None, "(its public route)", "Books are read right now from Temple&#x27;s ")])
def test_the_row_and_the_page_say_held_against_only_of_what_was(tmp_path, monkeypatch, on, keyed, public, breaks, row, page):
    judge = tr.Routes.judge
    monkeypatch.setattr(tr.Routes, "judge", lambda self, symbol, *more: 1 / 0 if symbol in (breaks or ()) else judge(self, symbol, *more))
    out = _tick(tmp_path, monkeypatch, optional={"temple": _temple(keyed, public)})
    note = _row(out)["note"]
    text = tr.checked("Temple", _said(out), note)
    assert note.startswith(f"Order books from Temple's API {row}; settled volume") and page in text
    assert out["summary"]["temple_priced"] is True and ("held" in text) == (HELD in note and "but for" not in text)
    # the second reading of a thin book is the public route's: said only while that one answers for every book
    assert ("the second reading is the one shown" in text) == (row in (f"({KEY}, {HELD})", "(its public route)"))


def test_with_no_book_by_our_key_the_page_says_so_though_one_is_left_out_for_its_price(tmp_path, monkeypatch, on):
    _tick(tmp_path, monkeypatch, optional={"temple": _temple()})
    out = _tick(tmp_path, monkeypatch, optional={"temple": _temple(lambda b, n: VenueRequestError("HTTP 429"), lambda b, n: _by(b, price=10) if b.symbol == CBTC else b)})
    assert {x["missing"]: x["markets"] for x in _said(out)} == {"books_odd": [CBTC], "route": [CC, SBC, "USDC/USDCx"]}
    text = tr.checked("Temple", _said(out), _row(out)["note"])
    assert "(its public route)" in _row(out)["note"] and text.startswith("Books are read right now from Temple") and "our" not in text


async def test_a_thin_book_held_against_a_second_public_reading_alone_was_held():
    low = lambda b, n: _by(b, size=D("0.3"))  # noqa: E731
    two, _ = await _read(Two(low, lambda b, n: b if n else TimeoutError()), _hour(NEAR))
    assert two.compared == 1 and tr.how(two) == f"{KEY}, {HELD}"


def test_the_page_never_says_the_books_cannot_be_checked(monkeypatch):
    off = tr.checked("Temple", [], "Order books from Temple's API (account key); settled volume per market.")
    assert off == tr.checked("Temple", None, "") and off.startswith("Books are read with our Temple account key. Temple also gives its books ")
    texts = [off, *(tr.checked("Temple", said, f"({KEY}, {some}{HELD})") for some in ("", "some ")
                    for said in ([], [{"missing": "route"}], [{"missing": "route", "markets": [CBTC]}]))]
    for text in texts:
        assert "cannot" not in text and tr.PUBLIC_URL in text and "anyone can check them" in text


# --- the check of the two routes, run by hand on the server ----------------------------------------------------

class Raw(Two):
    """Both routes with the keyed answer as Temple sends it."""

    async def keyed_answer(self, symbol, depth):
        b = self._give("keyed", symbol)
        side = lambda levels: [{"price": float(x.price), "quantity": float(x.size), "available_quantity": float(x.size)} for x in levels]  # noqa: E731
        return {"orderbook": {"symbol": symbol, "timestamp": b.timestamp.isoformat(), "bids": side(b.bids), "asks": side(b.asks)}}

    keyed_book = staticmethod(TempleAdapter.keyed_book)


BOOKS = {CC: _book(CC, "0.2", "1234.5", "0.0001"), "cSOL/SBC": _book("cSOL/SBC", "60", "3.25", "0.01"), SBC: _book(SBC, "1", "4321", "0.0001")}


async def test_the_check_says_the_routes_are_the_same_and_prints_no_book():
    lines: list[str] = []
    ok, line = await tr.compare(Raw(books=BOOKS), rounds=2, pace_s=0, out=lines.append)
    assert ok and line == "THE SAME BOOKS: 6 of 6 readings are equal level for level. The switch is on."
    text = "\n".join(lines)
    assert "60/60" in text and "0.1999 / 0.2001" in text  # counts and best prices
    assert "1234.5" not in text and "0.1998" not in text  # no size, no level behind the best
    assert "Every keyed level states the same quantity and available quantity" in text


@pytest.mark.parametrize(("keyed", "how"), [
    (lambda b, n: _cut(b, 5), "short"), (lambda b, n: _by(b, size=D("0.4")), "size"), (lambda b, n: _by(b, price=D("1.02")), "price"),
    (lambda b, n: replace(b, asks=()), "unusable")])
async def test_the_check_calls_different_what_the_collector_would_act_on(keyed, how):
    lines: list[str] = []
    one = lambda b, n: keyed(b, n) if b.symbol == SBC else b  # noqa: E731
    ok, line = await tr.compare(Raw(one, books=BOOKS), rounds=2, pace_s=0, out=lines.append)
    assert not ok and line == (f"NOT THE SAME: the collector would act on 2 of 6 readings (SBC/USDC {how} on the keyed route, "
                               f"SBC/USDC {how} on the keyed route). The switch is on: the collector takes the book its rules trust, "
                               "and says so.")
    assert sum(f"DIFFERENT, {how} on the keyed route" in x for x in lines) == 2


def test_the_verdict_says_what_to_do_with_a_switch_that_is_off(monkeypatch):
    monkeypatch.setattr(tr, "ON", False)
    row = {"symbol": CC, "same": True, "moved": False, "share": 1.0, "apart": 0, "off": None}
    assert tr.verdict([row]) == (True, "THE SAME BOOKS: 1 of 1 readings are equal level for level. The switch can be turned on.")
    ok, line = tr.verdict([row, {**row, "same": False, "off": "short on the keyed route"}])
    assert not ok and line.endswith("(CC/USDC short on the keyed route). Leave the switch off.")


def _one_more(book, price):
    """The book with a bid of its own at the top, as two of 121 readings on the server had on 31 Dec 2026."""
    return replace(book, bids=(BookLevel(D(price), D(1)), *book.bids))


async def test_the_check_counts_a_level_apart_for_an_instant_and_still_calls_them_the_same_books():
    lines: list[str] = []
    top = lambda b, n: _one_more(b, "59.995") if b.symbol == "cSOL/SBC" and n == 1 else b  # noqa: E731
    ok, line = await tr.compare(Raw(top, books=BOOKS), rounds=2, pace_s=0, out=lines.append)
    assert ok and line == ("THE SAME BOOKS: 5 of 6 readings are equal level for level, 1 is 1 level a side apart for an instant (cSOL/SBC), "
                           "which the collector does not act on. The switch is on.")
    (said,) = [x for x in lines if x.strip().startswith("apart")]
    assert said.strip() == ("apart  levels in the keyed book alone: 1 bids, 0 asks; in the public one alone: 0 bids, 0 asks; "
                            "best prices 59.995 / 60.01 against 59.99 / 60.01")
    always = lambda b, n: _one_more(b, "59.995") if b.symbol == "cSOL/SBC" else b  # noqa: E731
    ok, line = await tr.compare(Raw(always, books=BOOKS), rounds=2, pace_s=0, out=lambda *_: None)
    assert ok and "2 are 1 level a side apart (cSOL/SBC; cSOL/SBC at every reading), which" in line


async def test_the_check_looks_twice_as_the_collector_does_before_it_calls_a_book_different():
    blink = lambda b, n: _cut(b, 5) if b.symbol == CC and n == 0 else b  # noqa: E731
    ok, line = await tr.compare(Raw(blink, books=BOOKS), rounds=2, pace_s=0, out=lambda *_: None)
    assert ok and "1 is up to 55 levels a side apart for an instant (CC/USDC)" in line


async def test_the_check_does_not_pass_books_that_are_a_little_apart_throughout():
    ok, line = await tr.compare(Raw(lambda b, n: _by(b, size=D("0.9")), books=BOOKS), rounds=1, pace_s=0, out=lambda *_: None)
    assert not ok and line.startswith("NOT SETTLED: only 0 of 3 readings are equal")


async def test_the_check_says_when_a_book_changed_while_it_was_read():
    turn = {"n": 0}

    def moving(b, n):
        turn["n"] += b.symbol == CC
        return _one_more(b, "0.19995") if b.symbol == CC and turn["n"] >= 2 else b  # an order placed after the first public reading
    lines: list[str] = []
    ok, line = await tr.compare(Raw(lambda b, n: _cut(b, 59) if b.symbol == CC else b, moving, books=BOOKS), rounds=1, pace_s=0, out=lines.append)
    assert ok and "2 of 3 readings are equal level for level, 1 changed while they were read and share 100% of their levels or more" in line
    assert any("100% of levels, changed meanwhile" in x for x in lines)


async def test_the_check_does_not_settle_without_a_public_book():
    empty = lambda b, n: replace(b, bids=(), asks=()) if b.symbol == CC else b  # noqa: E731
    ok, line = await tr.compare(Raw(public=empty, books=BOOKS), rounds=1, pace_s=0, out=lambda *_: None)
    assert not ok and "1 of 3 readings failed on one route (no usable public book)" in line


async def test_the_check_does_not_settle_on_failed_or_moving_books():
    ok, line = await tr.compare(Raw(lambda b, n: VenueRequestError("HTTP 429"), books=BOOKS), rounds=1, pace_s=0, out=lambda *_: None)
    assert not ok and "no book was read by both routes" in line
    one = lambda b, n: VenueRequestError("HTTP 502") if b.symbol == CC else b  # noqa: E731
    ok, line = await tr.compare(Raw(one, books=BOOKS), rounds=1, pace_s=0, out=lambda *_: None)
    assert not ok and "1 of 3 readings failed on one route (HTTP 502)" in line
    turn = {"n": 0}

    def moving(b, n):  # one level of 120 changes between any two readings
        turn["n"] += 1
        return replace(b, bids=(replace(b.bids[0], size=b.bids[0].size + turn["n"]), *b.bids[1:]))
    ok, line = await tr.compare(Raw(moving, moving, books=BOOKS), rounds=1, pace_s=0, out=lambda *_: None)
    assert not ok and "only 0 of 3 readings are equal" in line


async def test_the_check_without_a_key_says_so(monkeypatch, capsys):
    monkeypatch.delenv("TEMPLE_API_KEY", raising=False)
    assert await tr.main(1) == 2
    assert "TEMPLE_API_KEY is not in the environment" in capsys.readouterr().out


def test_the_kept_state_is_small_and_holds_no_book(tmp_path, monkeypatch, on):
    _tick(tmp_path, monkeypatch, optional={"temple": _temple()})
    (path,) = tmp_path.rglob("temple_routes.json")
    held = json.loads(path.read_text())["books"]
    assert set(held) == {CC, CBTC, SBC, "USDC/USDCx"}
    assert all(set(x) == {"keyed", "public", "near", "mid"} for x in held.values()) and path.stat().st_size < 1500
    assert collect.temple_routes is tr
