"""Temple's order books by two routes: the one our account key opens, and the public one beside it.

The review of 30 Dec 2026 cut the keyed books to five levels, multiplied their prices by ten, stopped them, renamed
their fields: Temple is over half of Canton's spot volume, and each time the site either showed the wrong book or lost
Temple's prices altogether. Temple gives the same books without a key (``TempleAdapter.public_order_book`` says what
was measured of that route), and what goes wrong on one route alone shows against the other. While ``ON``:

- every book is read by both routes at the same moment. Where they cannot both be right (``judge``) both are read once
  more two seconds later, and only a difference that is still there is a fault of a route: Temple's makers pull and
  put back their largest orders within about a second. Then the public book is the market's this tick, and that is
  said beside the figures and to the owner (``said``; gaps.py and watchdog.py have the words);
- when the keyed route refuses (HTTP 429, a renamed field, no key), the public book stands in at once, said the same way;
- a book that holds under half of its last hour's usual depth is read once more two seconds later through the public
  route, and that second reading is the one published. Low both times is real. In our archive of 17 to 30 Dec 2026 a
  book was that thin at under 2% of its five-minute readings, CHYPE's at 6 to 10%, and in one tick of eleven at least one was;
- the public route failing costs nothing but the comparison: the keyed book is published as before, and Temple's row and
  page say of that reading what was held against the public route, all of it, some or nothing (``how``, ``checked``). An
  hour in which that route gives no book at all is told to the owner, once, and so is its end (``unchecked``);
- so does a failure of our own here, an exception while a book is read, judged or read again: that book is published as
  the keyed route gave it, the log says which one and why, and after ten minutes the owner (``end``; not the site, whose
  figures are what they were before there were two routes).

It does not help when Temple itself is wrong, on both routes at once: a frozen engine, a renamed token.

What it costs a tick (the 11 live books on the stand of 31 Dec 2026, whose answers come at once): about 2 seconds more than
the keyed route alone, the pace between public requests (``PACE_S``); under a second to 2 more when one book is thin; 4
more while every book is thin or wrong. The whole stays inside collect.TEMPLE_READ_S (45).

On since 31 Dec 2026. With ``ON = False`` none of this is asked, kept or said, and the keyed books are published as they
come. To see whether the two routes agree, from the deployed code, with TEMPLE_API_KEY in the environment::

    python temple_routes.py [rounds]

It reads every live book by both routes within the same second, a market a second (the collector goes on beside it),
prints counts, dollars and best prices per market and one line of verdict, and writes nothing. On the server, as root::

    systemd-run --quiet --pipe --wait -p User=canton-venues -p EnvironmentFile=/opt/canton-venues/.env \\
      -p WorkingDirectory=/opt/canton-venues/current/examples/canton_venues /opt/canton-venues/.venv/bin/python temple_routes.py 3
"""

from __future__ import annotations

import asyncio
import html
import re
import statistics
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from typing import NamedTuple

import feed_watch
import httpx
import model as m

from cantonvenues.core.venue import VenueRequestError
from cantonvenues.venues.temple import TempleAdapter

# The one switch. On after the check above ran twice on the server on 31 Dec 2026: of 121 readings of the 11 live books 99
# were equal level for level, 20 changed while they were read, and two had one level more at the top of the keyed book for an
# instant, which no rule below acts on. The two routes count their requests apart (10 a second stated for the key, 20 without)
ON = True

SHORT = 0.6       # a side with under this share of the other route's levels, and ``FEW`` or more fewer, is cut. Over 17 to 30
FEW = 5           # Dec 2026 a book came under that share of its own last hour's levels in 42 of 34,827 readings of our archive
PRICE = 0.01      # two mids this far apart, read within a fraction of a second, are not one book
SIZE = 2.0        # nor are dollars within 1% of the price this many times apart, twice in a row
THIN = 0.5        # of the usual depth: the median of the last hour's readings, ``MIN_READINGS`` at least
MIN_READINGS = 6
HOUR_S = 3600
STILL_S = 200     # a book the same for this long was the same at an earlier tick
AGAIN_S = 2.0     # from a market's first reading to its second
AGAIN_LIMIT_S = 12.0  # all of a tick's second readings; past it the first ones stand
KEYED_GET_S = 8.0
PUBLIC_GET_S = 4.0
PACE_S = 0.2      # between two public requests: a quarter of the 20 a second the route states
WAIT_S = 2.0      # before a route that said "too many requests" is asked again
GIVE_UP = 2       # refusals in a row after which a route is not asked again this tick
CLOSED = "Symbol not supported"  # the keyed route's word for a market it lists and has closed; the public one sends an empty book

PUBLIC_URL = "https://api.templedigitalgroup.com/api/exchange/orderbook?ticker_id=CC_USDC"


class Listed(NamedTuple):
    symbol: str


class Unread(VenueRequestError):
    """Neither route gave the book."""


def _near(book) -> float:
    """What a book holds within 1% of its price, both sides, in its quote token."""
    return float(m.book_depth_usd(book.bids, book.asks, book.mid_price, Decimal(1)))


def _times(a: float, b: float) -> float:
    return 1.0 if a == b else float("inf") if min(a, b) <= 0 else max(a, b) / min(a, b)


def _reason(exc: Exception) -> str:
    """Why a route gave no book, in words fit for the public files: no path, no body."""
    if isinstance(exc, TimeoutError | httpx.TimeoutException):
        return "no answer in time"
    if got := re.search(r"HTTP \d{3}", str(exc)):
        return got[0]
    return "no answer" if isinstance(exc.__cause__, httpx.HTTPError) else "an answer we cannot read"


class Routes:
    """One tick's reading of Temple. ``state`` is kept on disk by the collector (temple_routes.json): each market's last
    hour of published depth, its last price, and since when each route has given the same book; and since when, and for
    how many ticks, the public route has given no book at all (``unchecked``)."""

    def __init__(self, temple, state: dict, max_age_s: float) -> None:
        self.temple, self.state, self.max_age_s = temple, state if isinstance(state, dict) else {}, max_age_s
        if not isinstance(self.state.get("books"), dict):
            self.state["books"] = {}
        self.held: dict[str, dict] = self.state["books"]
        self.now = int(time.time())
        self.off: dict[str, dict] = {}   # market -> why the public book stands in for the keyed one
        self.notes: list[str] = []       # what the log should say: the public route's own faults, second readings
        self.fails: dict[str, Exception] = {}  # market -> what went wrong in here, not on either route
        self.published = 0
        self.compared = 0  # of those, the keyed books that a usable public one was held against
        self.asked = self.given = 0  # how often the public route was asked for a book, and gave a usable one
        self.public_error = None  # its last refusal
        self.keyed_error = None if temple.has_key else "no account key"
        self.keyed_said = self.keyed_error  # the last refusal in Temple's own words, for the owner when no route is left
        self._refused = self._failed = 0
        self._next_public = 0.0
        self._first: dict[str, tuple] = {}  # market -> (when read, keyed, public, ``judge``'s word)
        self._again_s = 0.0

    # --- the two routes ---

    async def tickers(self) -> list:
        """Temple's list of markets by the keyed route, else by the public one."""
        if self.keyed_error is None:
            try:
                if got := await asyncio.wait_for(self.temple.tickers(), KEYED_GET_S):
                    return got
                self.keyed_error = "an empty list of markets"
            except Exception as exc:  # noqa: BLE001
                self.keyed_error, self.keyed_said = _reason(exc), f"{type(exc).__name__}: {exc}"[:80]
        return [Listed(s) for s in await asyncio.wait_for(self.temple.listed_volumes(), 2 * PUBLIC_GET_S)]

    async def _keyed(self, symbol: str) -> tuple[object | None, str | None]:
        """(the keyed book, or None and why). Asked twice, as before; not again this tick once ``GIVE_UP`` books in a row failed."""
        if self.keyed_error is not None:
            return None, self.keyed_error
        why = None
        for attempt in range(2):
            try:
                book = await asyncio.wait_for(self.temple.order_book(symbol, 0), KEYED_GET_S)
                self._refused = 0
                return book, None
            except Exception as exc:  # noqa: BLE001
                if CLOSED in str(exc):
                    return None, CLOSED
                why, self.keyed_said = _reason(exc), f"{type(exc).__name__}: {exc}"[:80]
                if "in time" in why:  # a route that hangs is not waited for twice: the tick has collect.TEMPLE_READ_S
                    break
                if not attempt and "429" in why:
                    await asyncio.sleep(WAIT_S)
        self._refused += 1
        if self._refused >= GIVE_UP:
            self.keyed_error = why
        return None, why

    async def _public(self, symbol: str, needed: bool = False):
        """The public book, or None. ``needed``: there is no keyed one, so a route that failed is tried once more."""
        if self._failed >= (2 * GIVE_UP if needed else GIVE_UP):
            return None
        if needed and self._failed >= GIVE_UP:
            await asyncio.sleep(WAIT_S)
        wait, self._next_public = self._next_public - time.monotonic(), max(self._next_public, time.monotonic()) + PACE_S
        if wait > 0:
            await asyncio.sleep(wait)
        self.asked += 1
        try:
            book = await asyncio.wait_for(self.temple.public_order_book(symbol), PUBLIC_GET_S)
            self._failed = 0
        except Exception as exc:  # noqa: BLE001
            why = self.public_error = _reason(exc)
            self._failed += GIVE_UP if "429" in why else 1  # refused for asking too often: at once no more
            self.notes.append(f"public book {symbol}: {why}")
            return None
        self.given += self._usable(book)
        return book

    # --- one market ---

    async def book(self, symbol: str):
        """The market's book as first read, for the collector's own checks; None when it is closed. Raises when neither
        route gives one. ``again`` then gives the book to publish."""
        asked = asyncio.ensure_future(self._keyed(symbol))
        try:
            return await self._look(symbol, asked)
        except Unread:
            raise
        except Exception as exc:  # noqa: BLE001
            self._failed_on(symbol, exc)
        try:
            keyed, why = await asked
        except Exception:  # noqa: BLE001  - the fault is in the keyed half itself
            return await self._alone(symbol)
        if keyed is None and why != CLOSED:
            raise Unread(why)
        return keyed

    async def again(self, symbol: str, book):
        """The book to publish: ``book`` as first read, or the second reading where the first two did not agree or the
        book was thin. Called once for each book the collector takes."""
        self.published += 1
        if symbol in self.fails:
            return book
        try:
            return await self._look_again(symbol, book)
        except Exception as exc:  # noqa: BLE001
            self._failed_on(symbol, exc)
        _, keyed, _, off = self._first[symbol]
        if off is not None and off[1] in ("refused", "unusable"):  # no keyed book to go back to: the public one stands, and it is said
            self.off[symbol] = {"why": off[1], **({"error": off[2]} if off[2] else {})}
            return book
        self.off.pop(symbol, None)
        return keyed

    def _failed_on(self, symbol: str, exc: Exception) -> None:
        self.fails[symbol] = exc
        self.held.pop(symbol, None)  # what we kept of it may be the cause: its hour starts anew

    async def _alone(self, symbol: str):
        """The keyed book as the collector reads it without a second route (collect.py ``_temple_read``)."""
        for attempt in range(2):
            try:
                return await self.temple.order_book(symbol, 0)
            except Exception as exc:  # noqa: BLE001
                if CLOSED in str(exc):
                    return None
                if attempt:
                    raise
                if "429" in str(exc):
                    await asyncio.sleep(WAIT_S)

    async def _look(self, symbol: str, asked):
        (keyed, why), public = await asyncio.gather(asked, self._public(symbol, self.keyed_error is not None))
        if keyed is None and public is None and why != CLOSED:
            public = await self._public(symbol, needed=True)
        if keyed is None:
            if public is None:
                if why == CLOSED:
                    return None
                raise Unread(f"{self.keyed_said}, and no public book either")
            if not public.bids and not public.asks:
                return None  # closed on this route is an empty book; one that traded is still named (collect._temple_unread)
            self._first[symbol] = (time.monotonic(), None, public, ("keyed", "refused", why))
            return public
        off = self.judge(symbol, keyed, public)
        self._first[symbol] = (time.monotonic(), keyed, public, off)
        return public if off and off[0] == "keyed" else keyed

    def _usable(self, book) -> bool:
        return (book is not None and book.mid_price is not None and book.best_bid.price < book.best_ask.price
                and time.time() - book.timestamp.timestamp() <= self.max_age_s)

    def _usual(self, symbol: str) -> float | None:
        """The median of what this market held at the last hour's readings, None with too few of them."""
        last = [x for t, x in (self.held.get(symbol) or {}).get("near", ()) if self.now - t <= HOUR_S]
        return statistics.median(last) if len(last) >= MIN_READINGS else None

    def _since(self, symbol: str, route: str, book) -> int:
        """Since when this route has given this very book."""
        was = (self.held.get(symbol) or {}).get(route)
        return was[1] if was and was[0] == feed_watch._signature(book) else self.now

    def judge(self, symbol: str, keyed, public) -> tuple[str, str, str | None] | None:
        """Two books of one market read at the same moment: (the route that is off, how, None), or None when both can be
        right, or when the public one is no book to hold anything against."""
        if not self._usable(public):
            return None
        if not self._usable(keyed):
            return "keyed", "unusable", None
        for route, a, b in (("keyed", keyed, public), ("public", public, keyed)):
            if any(len(y) - len(x) >= FEW and len(x) < SHORT * len(y) for x, y in ((a.bids, b.bids), (a.asks, b.asks))):
                return route, "short", None
        if feed_watch._signature(keyed) != feed_watch._signature(public):
            k, p = self._since(symbol, "keyed", keyed), self._since(symbol, "public", public)
            if k != p and self.now - min(k, p) >= STILL_S:  # one route's book stopped, and the other's has changed since
                return "keyed" if k < p else "public", "still", None
        # which of two prices, or of two sizes, is wrong: the one further from what this market read before. With
        # nothing read before it is the keyed one, since the other is the one a reader can check
        further = lambda a, b, was: "public" if was and _times(b, was) > _times(a, was) else "keyed"  # noqa: E731
        a, b = float(keyed.mid_price), float(public.mid_price)
        if abs(a / b - 1) > PRICE:
            t, was = (self.held.get(symbol) or {}).get("mid") or (0, None)
            return further(a, b, was if self.now - t <= HOUR_S else None), "price", None
        a, b = _near(keyed), _near(public)
        if _times(a, b) > SIZE:
            return further(a, b, self._usual(symbol)), "size", None
        return None

    async def _look_again(self, symbol: str, book):
        at, keyed, public, off = self._first[symbol]
        against = self._usable(public)
        usual = self._usual(symbol)
        thin = usual is not None and _near(book) < THIN * usual
        doubt = off is not None and off[1] != "refused"
        if (doubt or thin) and self._again_s < AGAIN_LIMIT_S:
            began = time.monotonic()
            await asyncio.sleep(max(0.0, at + AGAIN_S - began))
            if doubt:
                (keyed2, _), public2 = await asyncio.gather(self._keyed(symbol), self._public(symbol, needed=True))
            else:
                keyed2, public2 = None, await self._public(symbol, needed=keyed is None)
            self._again_s += time.monotonic() - began
            against = against or self._usable(public2)
            if doubt:
                keyed, public = keyed2 or keyed, public2 or public
                if keyed2 is not None and public2 is not None:
                    off = self.judge(symbol, keyed, public)
                    self.notes.append(f"{symbol}: " + (f"the {off[0]} route is off twice ({off[1]})" if off else "the two routes agree again"))
                if off is None or off[0] == "keyed":  # both right: the later of two readings
                    book = public if self._usable(public) else book
                else:
                    book = keyed if self._usable(keyed) else book
            elif self._usable(public2) and not ((x := self.judge(symbol, book, public2)) and x[0] == "public" and x[1] in ("short", "price")):
                self.notes.append(f"{symbol}: {_near(book) / usual:.0%} of its usual depth, {_near(public2) / usual:.0%} two seconds later")
                book, public = public2, public2
        if off is not None and off[0] == "keyed":
            self.off[symbol] = {"why": off[1], **({"error": off[2]} if off[2] else {}),
                                **({"now": max(len(keyed.bids), len(keyed.asks)), "was": max(len(public.bids), len(public.asks))}
                                   if off[1] == "short" else {})}
        elif off is not None:
            self.notes.append(f"{symbol}: the public route is off ({off[1]}), the keyed book stands")
        self._keep(symbol, book, keyed, public)
        self.compared += against and symbol not in self.off
        return book

    def _keep(self, symbol: str, book, keyed, public) -> None:
        held = self.held.setdefault(symbol, {})
        for route, x in (("keyed", keyed), ("public", public)):
            if x is not None:
                held[route] = [feed_watch._signature(x), self._since(symbol, route, x)]
        held["near"] = [[t, x] for t, x in held.get("near", ()) if self.now - t <= HOUR_S] + [[self.now, round(_near(book), 2)]]
        held["mid"] = [self.now, float(book.mid_price)]

    def said(self, guards) -> None:
        """What was read by the public route in the keyed one's place, as one of this tick's findings (guards.py)."""
        if not self.off:
            return
        why = Counter(x["why"] for x in self.off.values()).most_common(1)[0][0]
        mine = [x for x in self.off.values() if x["why"] == why]
        facts = {"error": mine[0]["error"]} if mine[0].get("error") else {}
        if why == "short":
            facts = {k: round(statistics.median(x[k] for x in mine)) for k in ("now", "was")}
        guards._say("temple", "route", names=sorted(self.off), why=why, whole=len(self.off) == self.published, **facts)

    def unchecked(self, guards) -> None:
        """The public route gave no usable book for an hour, at every tick of it: our key's books are then held against
        nothing, as before 31 Dec 2026, and a wrong one would show. A finding for the owner (watchdog.py). A failure of our
        own is none of the route's (``compare``), and neither starts this count nor ends it."""
        was = self.state.pop("unchecked", None)
        since, n = was if isinstance(was, list) and [type(x) for x in was] == [int, int] else (self.now, 0)
        if self.given:
            n = 0
        elif self.asked and not self.fails:
            n += 1
        if n:
            self.state["unchecked"] = [since, n]
        # an hour, and not one that the collector itself stood still for; with no book of ours published there is nothing to hold
        if self.published and self.now - since >= HOUR_S and n > MIN_READINGS:
            guards._say("temple", "unchecked", since=since, **({"error": self.public_error} if self.public_error else {}))

    def end(self, guards, log, write) -> None:
        """The tick's last words: its findings (guards.py), the log's lines, and ``write(state)``. What failed in here is a
        finding of its own, ``compare``. The owner is told of that one and of ``unchecked``, and the site says nothing of
        either (gaps.SAID does not hold them): its figures are what our key gives, as before there were two routes."""
        try:
            self.said(guards)
            self.unchecked(guards)
            for note in self.notes:
                log.info("temple by two routes: %s", note)
            write(self.state)
        except Exception as exc:  # noqa: BLE001
            self.fails["its record"] = exc
        if self.fails:
            log.warning("temple by two routes: the comparison itself failed on %s",
                        "; ".join(f"{s} ({type(x).__name__}: {x})"[:200] for s, x in sorted(self.fails.items())))
            guards._say("temple", "compare", names=sorted(self.fails), error=", ".join(sorted({type(x).__name__ for x in self.fails.values()})))


# === what Temple's page says of it ============================================

PUBLIC = "its public route"
HELD = f"held against {PUBLIC}"


def how(two: Routes | None) -> str:
    """How its books were read this tick, for its row's note. "Held against" only of what was: with the public route down, or
    the comparison failing on every book, the note is the one of a switch that is off (31 Dec 2026)."""
    if two is not None and two.off and len(two.off) == two.published:
        return PUBLIC
    if two is None or not two.compared:
        return "account key"
    return f"account key, {'' if two.compared + len(two.off) >= two.published else 'some '}{HELD}"


def checked(name: str, own_gaps: list[dict] | None, note: str) -> str:
    """Temple's page on who can check its books, as HTML (README 4.8 of the 30 Dec 2026 review: it said nobody without a
    key could, and its public route answers anyone). ``note``: its row's of the same tick (``how``), so that the page and
    the row say one thing of what was held against that route."""
    link = lambda s: f'<a href="{PUBLIC_URL}">{s}</a>'  # noqa: E731
    now = next((x for x in own_gaps or [] if x["missing"] == "route"), None)
    every, some = HELD in note, f"some {HELD}" in note
    again = (" A book that shows under half of its usual depth is read again two seconds later, and the second reading is the "
             "one shown.")
    whole = PUBLIC in note and HELD not in note  # though one of them is left out for its price, and not among ``markets``
    if now is not None and now.get("markets") and not whole:
        return (f"Books are read with our {name} account key, but for {html.escape(', '.join(now['markets']))}, read right now from {name}&#x27;s "
                f"{link('public route')}. That route needs no key and holds every book here, so anyone can check them.{again if every and not some else ''}")
    if now is not None:
        return f"Books are read right now from {name}&#x27;s {link('public route')}, which needs no key, so anyone can check them.{again}"
    if some:
        return (f"Books are read with our {name} account key, and some of them were held at this reading against the same books {name} "
                f"gives {link('without one')}, so anyone can check them.")
    if every:
        return (f"Books are read with our {name} account key and held at this reading against the same books {name} gives "
                f"{link('without one')}, so anyone can check them.{again}")
    return f"Books are read with our {name} account key. {name} also gives its books {link('without one')}, so anyone can check them."


def tokens_note(name: str) -> str:
    """The same for the token table on that page."""
    return (f" Prices, depth and spread here are from {name}'s order books, which anyone can read without a key." if ON else
            f" Prices, depth and spread here are from {name}'s order book via our account key. Its books can be read without one too.")


# === the check of the two routes, run by hand =================================

def _levels(book) -> dict[tuple, Decimal]:
    return {(s, lv.price): lv.size for s, side in (("b", book.bids), ("a", book.asks)) for lv in side}


def _same(a, b) -> bool:
    """Level for level: a size is one number on both routes, sent as text on one and as a JSON number on the other."""
    x, y = _levels(a), _levels(b)
    return x.keys() == y.keys() and all(abs(x[k] - y[k]) <= abs(y[k]) * Decimal("1e-9") for k in x)


def _share(a, b) -> float:
    """The share of ``a``'s levels ``b`` holds at the same price and size."""
    x, y = _levels(a), _levels(b)
    return sum(k in y and abs(x[k] - y[k]) <= abs(y[k]) * Decimal("1e-9") for k in x) / len(x) if x else 1.0


def _best(b) -> str:
    return f"{b.best_bid.price.normalize():f} / {b.best_ask.price.normalize():f}" if b.mid_price is not None else "a side empty"


def _apart(keyed, public) -> tuple[int, str]:
    """How far two books are from one another: the most levels a side of one that the other has not at that price and size,
    and the same in words."""
    x, y = _levels(keyed), _levels(public)
    only = lambda a, b, side: sum(k[0] == side and not (k in b and abs(v - b[k]) <= abs(b[k]) * Decimal("1e-9")) for k, v in a.items())  # noqa: E731
    n = {(name, side): only(a, b, side) for name, a, b in (("keyed", x, y), ("public", y, x)) for side in "ba"}
    return max(n.values()), (f"levels in the keyed book alone: {n['keyed', 'b']} bids, {n['keyed', 'a']} asks; in the public one alone: "
                             f"{n['public', 'b']} bids, {n['public', 'a']} asks; best prices {_best(keyed)} against {_best(public)}")


def verdict(rows: list[dict]) -> tuple[bool, str]:
    """``rows``: one per reading of a market. ``same``: the keyed book equals the public one read just before or just after it.
    ``off``: how the two differ by the rules the collector acts on (``Routes.judge``), and that alone makes them two books.
    ``moved``: those two public ones differ, so the book changed meanwhile, with the ``share`` of its levels found in them.
    What is left differs from a book that stood still, by ``apart`` levels a side, which the collector does not act on: on
    31 Dec 2026 two readings of 121 had one level at the top that neither public one 0.2 s away held. ``error``: not read."""
    bad = [x for x in rows if x.get("error")]
    read = [x for x in rows if not x.get("error")]
    same = [x for x in read if x["same"]]
    off = [x for x in read if x.get("off")]
    moved = [x for x in read if not x["same"] and not x.get("off") and x["moved"]]
    apart = [x for x in read if not x["same"] and not x.get("off") and not x["moved"]]
    names = lambda xs: ", ".join(sorted({x["symbol"] for x in xs}))  # noqa: E731
    leave = "The switch is on: the collector takes the book its rules trust, and says so." if ON else "Leave the switch off."
    if not read:
        return False, f"NOT SETTLED: no book was read by both routes. {'Run it again.' if ON else leave}"
    if off:
        how = ", ".join(f"{x['symbol']} {x['off']}" for x in off[:6])
        return False, f"NOT THE SAME: the collector would act on {len(off)} of {len(read)} readings ({how}). {leave}"
    if bad:
        return False, (f"NOT SETTLED: {len(bad)} of {len(rows)} readings failed on one route ({', '.join(sorted({x['error'] for x in bad}))}), "
                       "the collector would act on none of the others. Run it again.")
    if len(same) * 2 < len(read):
        return False, (f"NOT SETTLED: only {len(same)} of {len(read)} readings are equal level for level, the others changed while they "
                       "were read or are a little apart. Run it again with more rounds.")
    said = [f"{len(same)} of {len(read)} readings are equal level for level"]
    if moved:
        said.append(f"{len(moved)} changed while they were read and share {min(x['share'] for x in moved):.0%} of their levels or more")
    if apart:
        n = max(x["apart"] for x in apart)
        always = {x["symbol"] for x in apart} - {x["symbol"] for x in read if x not in apart}  # not once without it: no instant
        said.append(f"{len(apart)} {'is' if len(apart) == 1 else 'are'} {'' if n == 1 else 'up to '}{n} level{'' if n == 1 else 's'} a side apart "
                    + (f"({names(apart)}; {', '.join(sorted(always))} at every reading)" if always else f"for an instant ({names(apart)})")
                    + ", which the collector does not act on")
    return True, f"THE SAME BOOKS: {', '.join(said)}. The switch {'is on' if ON else 'can be turned on'}."


async def compare(temple, rounds: int = 3, pace_s: float = 1.0, out=print) -> tuple[bool, str]:
    """Every live book read public, keyed, public within a second, ``rounds`` times: counts and aggregates only, and the
    ``verdict``. A book that stands still on one route alone (``STILL_S``) does not show in a run this short."""
    routes = Routes(temple, {}, 600)  # the collector's own rules, with nothing read before (its BOOK_MAX_AGE_S)
    listed = await temple.listed_volumes()
    price = {s: float(p) for s, (_, p) in listed.items() if p}
    usd = lambda q: 1.0 if q.upper() in ("USDC", "USDCX") else price.get(f"{q}/USDC") or price.get(f"{q}/USDCx")  # noqa: E731
    live = [s for s, (v, _) in listed.items() if v]
    keyed_list = {t.symbol for t in await temple.tickers()}
    out(f"Markets: {len(keyed_list)} on the keyed list, {len(listed)} on the public one; {len(live)} traded in the last 24 hours"
        + (f"; on one list only: {', '.join(sorted(keyed_list ^ set(listed)))}" if keyed_list ^ set(listed) else "") + ".")
    out(f"{'round market':<18}{'levels, bids/asks':>24}{'dollars within 1%, bids/asks':>40}{'best bid / best ask':>40}  level for level")
    rows, sizes = [], Counter()
    for n in range(1, rounds + 1):
        for s in live:
            began = time.monotonic()
            row = {"symbol": s}
            rows.append(row)
            try:
                before = await temple.public_order_book(s)
                raw = await temple.keyed_answer(s, 0)
                after = await temple.public_order_book(s)
                keyed = temple.keyed_book(raw, s)
                took = time.monotonic() - began
                pub = before if _same(keyed, before) or _share(keyed, before) > _share(keyed, after) else after
                if routes._usable(keyed) and not routes._usable(pub):
                    row["error"] = "no usable public book"
                    raise ValueError(row["error"])
                off = None if _same(keyed, pub) else routes.judge(s, keyed, before) and routes.judge(s, keyed, after)
                if off:  # the collector acts on what is still there at a second look
                    await asyncio.sleep(AGAIN_S)
                    off = routes.judge(s, *await asyncio.gather(temple.order_book(s, 0), temple.public_order_book(s)))
            except Exception as exc:  # noqa: BLE001
                row.setdefault("error", _reason(exc))
                out(f"{n} {s:<16} not read: {row['error']}")
                await asyncio.sleep(WAIT_S)
                continue
            far, what = _apart(keyed, pub)
            row.update(same=_same(keyed, pub), moved=not _same(before, after), share=_share(keyed, pub), apart=far,
                       off=f"{off[1]} on the {off[0]} route" if off else None)
            for lv in (*raw["orderbook"]["bids"], *(raw["orderbook"].get("asks") or ())):  # which of its two sizes the public one is
                q, a = lv.get("quantity"), lv.get("available_quantity")
                if a is not None and q != a:
                    there = _levels(pub).get(("b", Decimal(str(lv["price"])))) or _levels(pub).get(("a", Decimal(str(lv["price"]))))
                    near = lambda x: there is not None and abs(float(there) - float(x)) <= abs(float(x)) * 1e-9  # noqa: E731
                    sizes["quantity" if near(q) else "available_quantity" if near(a) else "neither"] += 1
            k = usd(s.partition("/")[2])

            def side(b, i, k=k) -> str:
                if b.mid_price is None or k is None:
                    return "?"
                part = (b.bids, ()) if i == 0 else ((), b.asks)
                return f"{float(m.book_depth_usd(*part, b.mid_price, Decimal(1))) * k:,.0f}"
            word = ("equal" if row["same"] else f"DIFFERENT, {row['off']}" if off else f"{row['share']:.0%} of levels, changed meanwhile"
                    if row["moved"] else "apart, see below")
            for name, b, end in (("keyed", keyed, ""), ("public", pub, f"  {word} ({took:.1f} s)")):
                out(f"{(f'{n} {s}' if name == 'keyed' else ''):<18}{name:>8}{f'{len(b.bids)}/{len(b.asks)}':>16}"
                    f"{side(b, 0) + ' / ' + side(b, 1):>40}{_best(b):>40}{end}")
            if "below" in word:
                out(f"{'':<18}{'apart':>8}  {what}")
            await asyncio.sleep(max(0.0, pace_s - (time.monotonic() - began)))
    if sizes:
        out("Levels whose two keyed sizes differ, by the one the public route gives: "
            + ", ".join(f"{k} {v}" for k, v in sizes.most_common()) + ".")
    else:
        out("Every keyed level states the same quantity and available quantity.")
    return verdict(rows)


async def main(rounds: int) -> int:
    limits: dict[str, tuple[str, int]] = {}

    async def seen(resp) -> None:  # what each route states of its limit: whether the two count against one shows here
        route = "public" if "/api/exchange/" in resp.request.url.path else "keyed"
        if (left := resp.headers.get("x-ratelimit-remaining")) is not None:
            most = resp.headers.get("x-ratelimit-limit") or "an unstated number of"
            limits[route] = most, min(int(left), limits.get(route, (most, int(left)))[1])
    async with httpx.AsyncClient(timeout=15.0, headers={"User-Agent": "canton-venues/1"}, event_hooks={"response": [seen]}) as cl:
        temple = TempleAdapter(client=cl)
        if not temple.has_key:
            print("TEMPLE_API_KEY is not in the environment.")
            return 2
        print(f"Temple's books by both routes, {datetime.now(UTC):%d %b %Y %H:%M:%S} UTC, {rounds} rounds. The switch is {'on' if ON else 'off'}.")
        ok, line = await compare(temple, rounds)
    for route, (most, left) in sorted(limits.items()):
        print(f"Rate limit, {route} route: {most} requests a second stated, {left} left at the fewest.")
    print(f"VERDICT: {line}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 3)))
