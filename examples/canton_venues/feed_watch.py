"""Whether an order-book venue's feed still moves.

Rocky's public API went on answering after 28 December 2026 07:20 UTC with the same books in every reply, each
stamped with the time of the read, so the ten-minute stamp check (``collect.BOOK_MAX_AGE_S``) passed them.
For 33 hours a price nobody was quoting won best-execution rows, weighed in four tokens' prices and made
spreads that were not there. A book's own stamp is the venue's word; whether its levels ever change is ours.

``note`` takes every usable book read this tick; ``since`` answers from when a venue's books have all stood
still, once that is over ``STILL_S``. One quiet book says nothing (Kora's trUSD/USDCx stood 85 minutes, Temple's
USDC/USDCx two days): only all of a venue's books together do, two at the least. Over 20 Nov - 28 Dec 2026 the
longest any venue's books all stood was 25 minutes (Rocky, 17 Dec); no other venue reached 15. The books go on
being read while they stand, so the first level that moves brings the venue back in the same tick.
"""

from __future__ import annotations

import zlib

STILL_S = 3600
QUIET_S = 900  # one book unchanged this long and over ``OFF`` from the other venues' price: left out (30 Dec 2026)
OFF = 0.01
LEVELS = 10  # a side, of each book
MIN_BOOKS = 2
# venues found standing before this check existed, from our own archive of every reading: the reading at which
# a book of theirs last changed
KNOWN = {"rocky": 1798442400}  # 28 Dec 2026 07:20 UTC


def _signature(book) -> int:
    side = lambda levels: ",".join(f"{float(x.price):.10g}:{float(x.size):.10g}" for x in levels[:LEVELS])  # noqa: E731
    return zlib.crc32(f"{side(book.bids)}|{side(book.asks)}".encode())


class FeedWatch:
    """``state``: {venue: {"moved": unix time, "books": {market: signature}}}, kept on disk by the collector so
    that a restart does not start a standing venue's hour again. ``at``: when each book last changed."""

    def __init__(self, state: dict | None) -> None:
        self.state: dict[str, dict] = state or {v: {"moved": t, "books": {}} for v, t in KNOWN.items()}

    def note(self, venue: str, symbol: str, book, now: float) -> None:
        held = self.state.setdefault(venue, {"moved": int(now), "books": {}})
        new, old = _signature(book), held["books"].get(symbol)
        if old is not None:
            held["compared"] = True
            if old != new:
                held["moved"] = int(now)
        if old != new:
            held.setdefault("at", {})[symbol] = int(now)
        held["books"][symbol] = new

    def quiet(self, venue: str, symbol: str, now: float) -> float:
        """How long this one book has read the same, 0 when we do not know."""
        at = (self.state.get(venue) or {}).get("at", {}).get(symbol)
        return now - at if at else 0

    def since(self, venue: str, now: float) -> int | None:
        """The time from which every book of ``venue`` has stood still, or None while it moves, and until
        one of its books has been read twice: a single reading shows nothing standing."""
        held = self.state.get(venue)
        if held is None or not held.get("compared") or len(held["books"]) < MIN_BOOKS or now - held["moved"] <= STILL_S:
            return None
        return held["moved"]
