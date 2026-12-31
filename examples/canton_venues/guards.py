"""Whether what a venue answers can be so: the checks between a venue's answer and our figures.

The review of 29 Dec 2026 changed one venue's answer at a time (a volume 1,000 times over, a fee in other units,
reserves in other units, a pool list cut by a page limit, books cut to five levels) and every one of them went
to the API on the next tick with nothing said. Each check here looks at one kind of answer, against what the same
venue answered before, and gives a fact for ``gaps.build`` to put into words beside the figures; the watchdog tells
the owner. The figures the venue states are never made up for:

- ``volume``: a 24h volume, a venue's or one market's, that moved further within one reading than five minutes of
  trade move a rolling day, or that stands far off the venue's own last seven days in our record. From 31 Dec 2026
  such a figure is in no total, no token's volume and no record of ours: the last confirmed one stands for an hour,
  then the venue (or the market) is out. It ends on a condition and never on a date: a second route of the venue's
  own gives the same figure, the figure comes back, or the owner accepts it (``accept``). See ``Guards.volume``.
- ``fee``: outside 0 to 1%, or ``FEE_STEP`` times the last one. The last good fee stands, and that is said; a pool
  never seen with a good one is left out. Any other change is taken at once, and the owner is told of it
  (``fee_changes``): Kora's 2.5 bp to 25 bp, or a pool's 0.3% to nothing, went into every price in silence (31 Dec 2026).
- ``reserves``: over half of a venue's pools with both sides over ``STEP`` times larger (or smaller) than at the last
  good read: other units, so the venue is left out. One CC pool whose own price moved over ``STEP`` times: that pool is
  left out until its price is back, or the token's other markets agree with it, or for an hour if it has none. One
  pool whose size moved over ``SIZE_STEP`` times (31 Dec 2026): left out until it is back, or has stood for an hour.
- ``prices``: one order book's price over ``PRICE_STEP`` from its own last one while the other venues' did not move,
  or over ``AGREE`` from theirs for two readings: that book is left out until they agree again (31 Dec 2026).
- ``dollar``: a dollar token a book is quoted in, outside ``BAND``: nothing is converted through it, and the books
  quoted in it are left out until it is back inside (31 Dec 2026).
- ``still``: one order book unchanged while the other venues' price left it (the collector's ``_off_market``).
- ``listed``: names gone from a venue's list that held over ``GONE_WORTH`` of its depth or of its volume at the last
  reading, however few (before the first weights: over a fifth of the names, two at least): said until they are back,
  or the list has stood without them for a day.
- ``funding``: a perps market's rate over 4% an hour; ``FUNDING_STEP`` times its last one and past any rate we have seen
  there; or over half of a venue's rates moved that far at one reading, which is a change of units: shown as unknown.
- ``levels``: a venue's books at under half of their usual number of levels, or under two thirds of it with under half
  of the dollars near their price, for two readings: its prices stand, its depth is said to read low.
- ``depth``: a token whose dollars near its price fell by over 90% in one reading, on the venues that were read: said
  on its page and to the owner once it has lasted ``DEPTH_HOLDS_S`` (31 Dec 2026).

``python guards.py <state>/market`` replays the last days of our own archive through the same rules and prints what
they would have said (how the limits were chosen; run it before changing one). ``python guards.py volumes
<venue_history.json> [days]`` does it for the volumes, from our hourly record of each venue's, and ``python guards.py
accept <state> <venue>`` takes a volume in doubt as real: for a venue with no second route, once somebody has looked.
"""

from __future__ import annotations

import dataclasses
import gzip
import json
import logging
import os
import statistics
import sys
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path

import volume_ledger

log = logging.getLogger("cantonvenues.guards")

DAY = 86400
STEP = 3.0
# A 24h volume is doubted past this many times the last confirmed one, or its own last week's highest day. Where the
# venue has a second route (crosscheck.SECOND_ROUTES) a trigger costs one question, so it is asked early: 30 questions
# over the 30 days to 31 Dec 2026 on those five venues together, by our hourly record (``replay_volumes``). Where there
# is none a trigger takes the figure out of the total until it is back or accepted, so the old 3 times stands there.
ASK_STEP = 1.5
BACK = 2.0               # a venue without a second route is back in line within this many times: no flicker at the limit
MIN_USD = 50_000         # a venue of less, or a market that moved by less, is no step but a trade or two;
ALONE_USD = 250_000      # with no second route, of less than this (Ekiden, six times in December, at $60K to $170K a day)
MAX_GAP_S = 3 * 3600     # a last reading older than this is no step's start: the reading is held to our daily record alone
STANDS_S = 3600          # how long the last confirmed volume stands in for one in doubt (as for one not read)
RECORD_DAYS = 7          # the venue's own days a reading is held against
ENDED_S = 2 * DAY        # how long an ended doubt is kept for the watchdog to tell
ACCEPT_FILE = "volume_accept.json"  # in the state directory: what the owner accepted by hand, until the next tick
FEE_MAX = Decimal("0.01")
FEE_STEP = 20
MIN_POOL_USD = 500       # a pool of a few dollars moves its own price three times with one swap
AGREE = 0.10
ALONE_S = 3600
GONE_SHARE = 0.2
FEE_SETTLES_S = 600      # a fee that changed and is back within this was never a change to tell of
FUNDING_MAX_1H = 0.04    # 4% an hour, past any exchange's cap
# A rate written as a percent is 100 times over and still under 4% an hour (0.00125% to 0.125%, review case b3b). Under
# FUNDING_USUAL_1H a single rate is taken whatever it was before: rates cross zero and leave it by any number of times
# (Ekiden's HYPE went from -0.0013% to -0.027% an hour in ten minutes on 31 Dec 2026, and that is real: its own
# history, read 31 Dec 2026, has no more than that for HYPE and CC over ten days, nor has Canborsa's list that day).
FUNDING_STEP = 10
FUNDING_USUAL_1H = 0.0005  # 0.05% an hour
FUNDING_NONE_1H = 1e-6     # under this a rate is near zero, and "times" says nothing
# The limits of 31 Dec 2026, each by ``replay`` over our five-minute archive of 27 Oct to 30 Dec 2026 (18,498 readings)
FRESH_S = 900            # a last reading older than this is not "the reading before"
PRICE_STEP = 0.20        # no book moved 20% in one reading but Kora's CC/USDCx on 14 Dec, on its way back to the others' price
MIN_BESIDE_USD = 1000    # the other venues' price counts with this much near it (at $500 Temple's quiet SBC book, right
                         # all along, would have been out for 1,164 readings against one pool)
BAND = (0.90, 1.10)      # a dollar token books are quoted in: SBC, trUSD and USDC read 0.9968 to 1.0197 on their books
# Trading never moves the root of a pool's two reserves multiplied; a deposit or a withdrawal does. At 3 times 28 real
# ones would have been left out for an hour, Tradecraft's largest pool among them; between 5.3 and 10 times there is
# none, and other units come in tens
SIZE_STEP = 8.0
SIZE_MIN_USD = 1000      # the site's own floor for a pool
GONE_WORTH = 0.10        # Temple's two cSOL books were 12% of its depth and 12% of its volume on 31 Dec 2026
TOKEN_USD = 100_000      # a token's depth worth telling the owner of, new or gone
DEPTH_FALL = 0.10
DEPTH_BACK = 0.20
DEPTH_HOLDS_S = 600      # three readings: of 168 falls four in five were over by then (a maker taking his quotes away)
OUT = ("price", "quote", "still")  # the findings that leave one order book out, by its market's name


def _times(a: float, b: float) -> float:
    """How many times apart two figures are, 1 or more."""
    if a == b:
        return 1.0
    return float("inf") if min(a, b) <= 0 else max(a, b) / min(a, b)


class Guards:
    """``state`` is kept on disk by the collector (guards.json), so a restart compares with the last good reading."""

    def __init__(self, state: dict | None) -> None:
        self.state = state if isinstance(state, dict) else {}
        for k in ("volume", "fee", "funding", "reserves", "lists", "levels", "since", "size", "price", "depth"):
            self.state.setdefault(k, {})
        self.state.setdefault("fee_changes", [])
        self.state.setdefault("ended", [])
        self.found: list[dict] = []
        self._read: dict[str, dict] = {}  # each venue's volume as read this tick
        self.now = 0

    def begin(self, now: int) -> None:
        self.now, self.found, self._before = int(now), [], dict(self.state["since"])
        self._read = {}
        for k in ("ended", "fee_changes"):
            self.state[k] = [x for x in self.state[k] if self.now - x["t"] < ENDED_S]

    def end(self) -> list[dict]:
        """This tick's findings; what was not found again starts anew the next time."""
        self.state["since"] = {f"{x['venue']}:{x['kind']}": x["since"] for x in self.found}
        apart = self.books_out()
        for x in self.found:
            # a book read by the venue's other route (temple_routes.py) and left out all the same is named once, with why it
            # is out: of the others alone it is true that no figure leaves them out
            if x["kind"] == "route" and (out := apart.get(x["venue"], set()) & set(x["names"])):
                x.update(names=[s for s in x["names"] if s not in out], whole=False)
        self.found = [x for x in self.found if x["kind"] != "route" or x["names"]]
        return self.found

    def _say(self, venue: str, kind: str, since: int | None = None, **facts) -> dict:
        key = f"{venue}:{kind}"
        have = next((x for x in self.found if x["venue"] == venue and x["kind"] == kind), None)
        if have is not None:  # a second list of the same venue (Tradecraft's V4 and V7 pools)
            have["names"] = sorted({*have.get("names", ()), *facts.get("names", ())})
            for k in ("of", "gone"):
                if k in facts:
                    have[k] = have.get(k, 0) + facts[k]
            for k, v in facts.items():
                if isinstance(v, dict):  # what is said of each name
                    have[k] = {**have.get(k, {}), **v}
            have["since"] = min(have["since"], int(since or have["since"]))
            return have
        x = {"venue": venue, "kind": kind, "since": int(since or self._before.get(key) or self.now), **facts}
        self.found.append(x)
        return x

    def odd(self, venue: str, kind: str) -> dict | None:
        return next((x for x in self.found if x["venue"] == venue and x["kind"] == kind), None)

    def books_out(self) -> dict[str, set[str]]:
        """By venue, the order books this tick's findings leave out: read, and named with the reason (``OUT``), so they
        are neither books that failed nor books we do not read."""
        out: dict[str, set[str]] = {}
        for x in self.found:
            if x["kind"] in OUT:
                out.setdefault(x["venue"], set()).update(x["names"])
        return out

    # --- a venue's 24h volume ---

    def volume(self, venue: str, usd: float | None, markets: dict[str, float] | None = None, *, at: int | None = None,
               part: dict | None = None, second: bool = False, alone=(), apart: bool = False, daily=(),
               market_daily: dict[str, list[float]] | None = None, names: dict[str, str] | None = None) -> set[str] | None:
        """Hold one reading of a venue's 24h volume against the last confirmed one and against our own record.

        ``markets``: the same by market; ``at``: when it was read; ``part``: what the reading leaves out (``{"markets":
        [...], "scope": "V4 pools only"}``), then only the markets that answered are compared; ``second``: the venue has
        a second route to ask, and ``alone`` the markets it says nothing of; ``apart``: the venue states its total on a
        route of its own, not as the sum of ``markets`` (Cantex); ``daily``: the venue's last days in our record, and
        ``market_daily`` its markets'; ``names``: a market's name where its key is an id.

        Returns None when nothing is in doubt (or nothing can be asked), else what the second route is to be asked
        for: the markets, or an empty set for the whole venue. Then ``hear`` its answer, and ``counted`` is the figure to use."""
        if usd is None:
            return None  # not read: what was in doubt stays so, and the venue is out anyway
        held = self._volume_held(venue)
        now = {"usd": float(usd), "m": {k: float(v) for k, v in (markets or {}).items()}, "t": int(at or self.now),
               "part": part or None, "second": second, "alone": set(alone), "apart": apart, "names": names or {}}
        self._read[venue] = now
        odd = held.get("odd")
        found = self._volume_judge(held, now, [float(x) for x in daily if x and x > 0], market_daily or {})
        if found is None:
            if odd:
                self._volume_ended(venue, "back")
            self._volume_kept(venue)
            return None
        whole, keys, by, edge = found
        if odd is None:
            odd = held["odd"] = {"since": self.now, "new": True}
        was_t = odd.get("was_t") or {}
        odd.update(whole=whole, by=by, edge=edge, keys=sorted(keys),
                   was_t={k: was_t.get(k, held.get("t")) for k in keys})
        self._volume_kept(venue)
        if not second or not whole and keys <= now["alone"]:
            return None
        return set() if whole else set(keys) - now["alone"]

    def _volume_held(self, venue: str) -> dict:
        held = self.state["volume"].setdefault(venue, {})
        odd = held.get("odd")
        if odd and "was" in odd:  # as kept to 31 Dec 2026: the last reading, and beside it the one before the jump
            self.state["volume"][venue] = held = {"v": odd["was"], "t": odd["since"], "odd": {
                "since": odd["since"], "whole": True, "by": "step", "edge": None, "keys": [], "was_t": {}}}
        return held

    def _volume_judge(self, held: dict, now: dict, daily: list[float], market_daily: dict) -> tuple | None:
        """(the whole venue?, the markets, "step" or "record", the day it is held to) when the reading cannot be taken as it is."""
        odd, second = held.get("odd") or {}, now["second"]
        first, least = (ASK_STEP, MIN_USD) if second else (STEP, ALONE_USD)
        # what is in doubt already ends at a closer return than what raised it
        near = lambda by: min(first, BACK) if odd.get("whole") and odd["by"] == by else first  # noqa: E731
        was, wm, m = held.get("v"), held.get("m"), now["m"]
        fresh = was is not None and (bool(odd.get("whole")) or self.now - held["t"] <= MAX_GAP_S)
        doubted = set() if odd.get("whole") else set(odd.get("keys") or ())
        unheard = lambda k, part: bool(part) and ("scope" in part or not {k, now["names"].get(k)}.isdisjoint(part["markets"]))  # noqa: E731
        keys, gone = set(), {}
        for k in {*m, *(wm or {})} if wm is not None else m:
            v, (step, floor) = m.get(k, 0.0), (STEP, ALONE_USD) if k in now["alone"] else (first, least)
            if k in doubted or odd.get("whole") and odd["by"] == "step":
                step = min(step, BACK)
            if wm is not None and (fresh or k in doubted):
                if k not in m and unheard(k, now["part"]) or k not in wm and unheard(k, held.get("part")):
                    continue  # one side did not hear this market
                w = wm.get(k, 0.0)
                if k not in m and w > 0:
                    gone[k] = w  # off the venue's list: looked at together below
                elif abs(v - w) >= floor and _times(v, w) > step:
                    keys.add(k)
            elif days := market_daily.get(k):
                if v - max(days) >= floor and v > step * max(days):
                    keys.add(k)
        silent = sum(w for k, w in (wm or {}).items() if k not in m and k not in gone)
        if gone and not now["apart"] and now["usd"] + silent > was - sum(gone.values()) / 2:
            # the total holds them still: they go by another name or quote token (Temple's from USDCx to USDC, 29 Dec 2026)
            new = {k for k in keys if k not in wm}
            keys -= new if sum(m[k] for k in new) <= first * sum(gone.values()) else set()
        elif sum(gone.values()) >= least or set(gone) & doubted:
            keys |= set(gone)
        if keys and now["apart"] and abs(sum(m.values()) - now["usd"]) <= AGREE * now["usd"]:
            keys = set()  # its markets add up to the total it states on another route: they are real if that is
        before, after = sum((wm or {}).get(k, 0.0) for k in keys), sum(m.get(k, 0.0) for k in keys)
        if keys and not now["apart"] and wm is not None and before > (was or 0) / 2:
            return True, set(), "step", None
        rest = now["usd"] - (0.0 if now["apart"] else after)
        if fresh and (wm is not None or not now["part"] and not held.get("part")):
            a, b = rest, was - (0.0 if now["apart"] else before)
            if now["part"] and wm is not None:
                b -= sum(w for k, w in wm.items() if k not in m and k not in keys and unheard(k, now["part"]))
            if held.get("part"):
                a -= sum(v for k, v in m.items() if k not in wm and k not in keys and unheard(k, held["part"]))
            if max(a, b) >= least and _times(a, b) > near("step"):
                return True, set(), "step", None
        # what traded on each of the last days, and what was confirmed or accepted since
        if record := [*daily[-RECORD_DAYS:], *(v for v, t in held.get("ok") or () if self.now - t < RECORD_DAYS * DAY)]:
            total, top, low = rest + (0.0 if now["apart"] else before), max(record), min(record)
            if total >= least and total > near("record") * top:
                return True, set(), "record", top
            # a venue that grew quiet over days is no fault: asked where asking is free, let be where it is not
            if second and not now["part"] and low >= least and total * near("record") < low:
                return True, set(), "record", low
        return (False, keys, "step", None) if keys else None

    def hear(self, venue: str, usd: float | None, markets: dict[str, float] | None = None, source: str = "") -> None:
        """What the venue's second route gives (``usd`` None: no answer), for the reading in doubt: within ``AGREE`` of
        it the reading is real. ``markets`` holds it by market, or None where it gives the total alone."""
        held, now = self.state["volume"][venue], self._read[venue]
        odd = held.get("odd")
        if not odd or usd is None:
            if odd:
                odd.pop("heard", None)
            return
        odd["heard"] = {"usd": usd, "source": source}
        near = lambda a, b: abs(a - b) <= AGREE * b  # noqa: E731
        if not odd["whole"]:
            left = [k for k in odd["keys"] if k in now["alone"]
                    or not near(now["m"].get(k, 0.0), (markets or {}).get(k, 0.0))]
            odd["heard"]["usd"] = sum((markets or {}).get(k, 0.0) for k in odd["keys"] if k not in now["alone"])
        elif markets is None:
            left = [] if near(now["usd"], usd) else None
        else:
            deaf = {k for k in now["m"] if k in now["alone"] or k not in markets}  # it says nothing of these
            rest = sum(now["m"][k] for k in deaf)
            theirs = sum(v for k, v in markets.items() if k not in now["alone"] and (k in now["m"] or not now["part"]))
            left = None
            if near(now["usd"] - rest, theirs):
                # the rest is held to what it was, or to the size of what was just confirmed
                was = sum((held.get("m") or {}).get(k, 0.0) for k in deaf)
                left = sorted(k for k in deaf if now["m"][k] >= ALONE_USD) if rest >= ALONE_USD and (
                    _times(rest, was) > STEP if held.get("m") else rest > STEP * theirs) else []
        if left is None:
            return
        if left:
            odd.update(whole=False, by="step", edge=None, keys=left,
                       was_t={k: (odd.get("was_t") or {}).get(k, held.get("t")) for k in left})
        else:
            self._volume_ended(venue, "second")
            held["ok"] = [*(held.get("ok") or ()), [now["usd"], self.now]]
        self._volume_kept(venue)

    def _volume_ended(self, venue: str, how: str) -> None:
        """``how``: "second" (a second route gives the same figure), "back" (it is in line again), "hand" (accepted)."""
        held, now = self.state["volume"][venue], self._read[venue]
        odd = held.pop("odd")
        if not odd.get("new"):  # raised and settled within one tick: nobody saw it, nobody is told
            self.state["ended"].append({"venue": venue, "since": odd["since"], "t": self.now, "how": how, "now": now["usd"],
                                        **({"source": odd["heard"]["source"]} if how == "second" and odd.get("heard") else {}),
                                        **({} if odd["whole"] else {"names": self._volume_names(now, odd["keys"])})})

    @staticmethod
    def _volume_names(now: dict, keys) -> list[str]:
        return [now["names"].get(k, k) for k in keys]

    def _volume_kept(self, venue: str) -> None:
        """What the next reading is held against: this one, but for the part of it in doubt."""
        held, now = self.state["volume"][venue], self._read[venue]
        odd = held.get("odd") or {}
        if odd.get("whole"):
            return
        m, usd = dict(now["m"]), now["usd"]
        for k in odd.get("keys") or ():
            was = (held.get("m") or {}).get(k, 0.0)
            usd += 0.0 if now["apart"] else was - m.get(k, 0.0)
            m[k] = was
        held.update(v=usd, t=now["t"], m=m)
        held.pop("part", None)
        if now["part"]:
            held["part"] = now["part"]
        if ok := [x for x in held.get("ok") or () if self.now - x[1] < RECORD_DAYS * DAY]:
            held["ok"] = ok
        else:
            held.pop("ok", None)

    def counted(self, venue: str) -> dict | None:
        """The volume to use for a venue in doubt: ``usd`` (None: none) and ``markets``, from ``t``; ``missing`` the markets
        with none; ``part`` what the figure leaves out besides. None when nothing is in doubt."""
        held, now = self.state["volume"].get(venue) or {}, self._read.get(venue)
        odd = held.get("odd")
        if not odd or now is None:
            return None
        if odd["whole"]:
            stands = held.get("m") is not None and self.now - held["t"] <= STANDS_S
            return {"usd": held["v"] if stands else None, "markets": dict(held["m"]) if stands else {}, "missing": [],
                    "t": held["t"] if stands else None, "part": held.get("part") if stands else None}
        # a market with none before has nothing to stand in for it: it is not counted from the first reading on
        stands = {k: v for k in odd["keys"] if odd["was_t"].get(k) and self.now - odd["was_t"][k] <= STANDS_S
                  and (v := (held.get("m") or {}).get(k, 0.0)) > 0}
        m = {k: v for k, v in now["m"].items() if k not in odd["keys"]} | stands
        usd = now["usd"] if now["apart"] else now["usd"] - sum(now["m"].get(k, 0.0) for k in odd["keys"]) + sum(stands.values())
        return {"usd": usd, "markets": m, "missing": [k for k in odd["keys"] if k not in stands], "part": now["part"],
                "t": min((odd["was_t"][k] for k in stands), default=None)}

    def reported(self, venue: str) -> float:
        """The venue's own figure this tick, in doubt or not."""
        return self._read[venue]["usd"]

    def volume_said(self, venue: str) -> None:
        """Put a doubt into this tick's findings, once the second route was heard (gaps.py and watchdog.py word it)."""
        held, now = self.state["volume"].get(venue) or {}, self._read.get(venue)
        odd, got = held.get("odd"), self.counted(venue)
        if not odd or got is None:
            return
        keys = odd["keys"]
        x = {"now": now["usd"], "was": held.get("v"), "was_t": held.get("t"), "counted": got["usd"], "counted_t": got["t"]}
        if not odd["whole"]:
            x.update(now=sum(now["m"].get(k, 0.0) for k in keys), was=sum((held.get("m") or {}).get(k, 0.0) for k in keys),
                     was_t=min((t for t in odd["was_t"].values() if t), default=None), names=self._volume_names(now, keys),
                     counted=None if got["missing"] else sum(got["markets"].get(k, 0.0) for k in keys),
                     total=now["usd"], gone=not any(k in now["m"] for k in keys))
            if 0 < len(got["missing"]) < len(keys):
                x["mixed"] = True
            if now["apart"]:  # Cantex: what its markets add up to, beside the total it states (``total``)
                x["sum"] = sum(now["m"].values())
            if x["was_t"] is None:
                x["was"] = None
        elif odd["by"] == "record":
            x["edge"] = odd["edge"]
        asks = now["second"] and (odd["whole"] or not set(keys) <= now["alone"])
        self._say(venue, "volume", odd["since"], **x, asks=asks, **({"heard": odd["heard"]} if asks and odd.get("heard") else {}))
        odd.pop("new", None)
        odd["now"] = now["usd"]  # what ``accept_volume`` takes

    def accept(self, venue: str, usd: float) -> bool:
        """The owner looked and says the volume in doubt is real: ``usd`` is what he looked at. Nothing is accepted when
        the venue reports something else by now."""
        held, now = self.state["volume"].get(venue) or {}, self._read.get(venue)
        if not held.get("odd") or now is None or _times(now["usd"], usd) > ASK_STEP:
            return False
        self._volume_ended(venue, "hand")
        held["ok"] = [*(held.get("ok") or ()), [now["usd"], self.now]]
        self._volume_kept(venue)
        return True

    # --- fees ---

    def fee(self, venue: str, market: str, name: str, fee: Decimal | None, stated: bool = True) -> Decimal | None:
        """The fee to use: the one stated, or the last good one (None when there is none). ``stated``: False for our own
        stand-in where the venue gives none, which is no change of the venue's."""
        if fee is None:
            return None
        key = f"{venue}:{market}"
        last = Decimal(self.state["fee"][key]) if key in self.state["fee"] else None
        if 0 <= fee <= FEE_MAX and not (last and fee and _times(float(fee), float(last)) >= FEE_STEP):
            if stated:
                if last is not None and fee != last:
                    self._fee_changed(venue, key, name, last, fee)
                self.state["fee"][key] = str(fee)
            return fee
        x = self._say(venue, "fee", names=[name], stated=float(fee), held=float(last) if last is not None else None)
        if last is None:
            x["out"] = sorted({*x.get("out", ()), name})
        return last

    def _fee_changed(self, venue: str, key: str, name: str, was: Decimal, fee: Decimal) -> None:
        changes = self.state["fee_changes"]
        last = next((x for x in reversed(changes) if x["key"] == key), None)
        if last and self.now - last["t"] < FEE_SETTLES_S:  # one change still on its way, or a slip that is over
            last["now"] = float(fee)
            if last["now"] == last["was"]:
                changes.remove(last)
            return
        changes.append({"venue": venue, "key": key, "name": name, "was": float(was), "now": float(fee), "t": self.now})

    def fee_changes(self) -> list[dict]:
        """The fees that changed in the last two days and stayed so, for the watchdog to tell once each."""
        return [{k: v for k, v in x.items() if k != "key"} for x in self.state["fee_changes"] if self.now - x["t"] >= FEE_SETTLES_S]

    # --- perps' funding ---

    def funding(self, venue: str, rates: dict[str, float], part: str = "") -> set[str]:
        """``rates``: market -> its funding rate an hour, one venue's (``part``: one of its exchanges, read apart). Returns
        the markets whose rate is to be shown as unknown. Each is held against the last rate of its own that was taken, and
        while one is held that stays the last one. It ends when the rate is back near it or, for a rate that alone moved,
        under ``FUNDING_USUAL_1H``; a whole venue's move that leaves every rate under that ends after a day as well: such
        rates can be real, and the last ones would never come back. A market's first reading has nothing to be held against."""
        held = self.state["funding"].setdefault(f"{venue}:{part}" if part else venue, {})
        for k in [k for k, (_, _, seen) in held.items() if self.now - seen >= DAY]:
            del held[k]  # not read for a day: no start of a step
        last = {k: held[k][0] for k in rates if k in held}
        both = [k for k in last if rates[k] and abs(last[k]) >= FUNDING_NONE_1H]
        up = sum(abs(rates[k]) >= FUNDING_STEP * abs(last[k]) for k in both)
        down = sum(abs(last[k]) >= FUNDING_STEP * abs(rates[k]) for k in both)
        units = len(both) >= 3 and max(up, down) * 2 > len(both)
        if units and all(abs(x) <= FUNDING_USUAL_1H for x in rates.values()):
            units = any(self.now - held[k][1] < DAY for k in both)
        over, steps = [], []
        for k, x in rates.items():
            was = last.get(k)
            if abs(x) > FUNDING_MAX_1H:
                over.append(k)
            elif was is not None and (units and x or abs(x) > FUNDING_USUAL_1H and abs(x) >= FUNDING_STEP * max(abs(was), FUNDING_NONE_1H)):
                steps.append(k)
            else:
                held[k] = [x, self.now, self.now]  # the rate, when it was taken, when the market was last read
                continue
            if was is not None:
                held[k][2] = self.now
        if out := over + steps:
            said = self._say(venue, "funding", names=sorted(out))
            said["stated"] = max(abs(said.get("stated") or 0), *(abs(rates[k]) for k in out))
            said["over"] = sorted({*said.get("over", ()), *over})
            if steps and abs(rates[k := max(steps, key=lambda k: abs(rates[k]))]) > abs((said.get("step") or {}).get("now") or 0):
                said["step"] = {"name": k, "was": last[k], "now": rates[k]}  # the largest, to say how far
        return set(out)

    # --- pools' reserves ---

    def reserves(self, venue: str, pools: dict[str, tuple], cc_usd: float, elsewhere,
                 worth: dict[str, float] | None = None) -> tuple[bool, set[str]]:
        """``pools``: id -> (name, one side, the other, the token against CC or None for a pool of two others),
        CC's side first where there is one. ``elsewhere(token)``: the token's price in dollars last tick, or None.
        ``worth``: what a pool without CC holds in dollars, where we can price it.
        Returns (whether the venue's reserves can be used, the ids to leave out)."""
        held = self.state["reserves"].setdefault(venue, {})
        pools = {i: (n, float(a), float(b), token) for i, (n, a, b, token) in pools.items()}
        both, common = [], 0
        for i, (_, a, b, _) in pools.items():
            if i in held and min(a, b, *held[i][:2]) > 0:
                common += 1
                x, y = a / held[i][0], b / held[i][1]
                if min(x, y) > STEP or max(x, y) < 1 / STEP:
                    both.append((x * y) ** 0.5)
        if common >= 3 and len(both) * 2 > common:
            self._say(venue, "reserves", times=statistics.median(both), n=len(both), of=common)
            return False, set()
        out = self._sizes(venue, {i: (n, a, b, 2 * a * cc_usd if token else (worth or {}).get(i)) for i, (n, a, b, token) in pools.items()
                                  if not token or i not in held or _times(a * held[i][1], b * held[i][0]) <= STEP})
        for i, (name, a, b, token) in pools.items():
            was = held.get(i)
            if i in out:
                continue
            if token and was and min(a, b, *was[:2]) > 0 and max(a, was[0]) * cc_usd >= MIN_POOL_USD:
                px, had = a / b, was[0] / was[1]
                if _times(px, had) > STEP:
                    since = was[2] if len(was) > 2 else self.now
                    other = elsewhere(token)
                    agrees = other and abs(px * cc_usd / other - 1) <= AGREE
                    if not agrees and (other or self.now - since < ALONE_S):
                        held[i] = [was[0], was[1], since]
                        out.add(i)
                        self._say(venue, "pool", since, names=[name])
                        continue
            held[i] = [a, b]
        return True, out

    def _sizes(self, venue: str, pools: dict[str, tuple], part: str = "") -> set[str]:
        """``pools``: id -> (name, one side, the other, dollars or None): those whose size cannot be taken yet. Cases m1
        to m3 of 30 Dec 2026: one pool of 37 with both reserves 1,000 times over made a venue of $2.5M one of $57.8M,
        with nothing said. The pool's price is right in it, so nothing else here sees it."""
        held = self.state["size"].setdefault(f"{venue}:{part}" if part else venue, {})
        odd = {}
        for i, (name, a, b, usd) in pools.items():
            size, was = (a * b) ** 0.5, held.get(i)
            if size <= 0 or usd is None:  # drained, or of two tokens we cannot price: in no dollar figure
                continue
            if was and self.now - was["t"] <= DAY:
                times = size / was["size"]
                if _times(size, was["size"]) >= SIZE_STEP and usd / times >= SIZE_MIN_USD:  # what it held before
                    if "since" not in was or _times(size, was["odd"]) > STEP:  # moved on again: its hour starts anew
                        was.update(since=self.now, odd=size)
                    if self.now - was["since"] < ALONE_S:
                        was["t"] = self.now
                        odd[i] = (name, times, was["since"])
                        continue
            held[i] = {"size": size, "t": self.now}
        for i in [i for i, x in held.items() if self.now - x["t"] > DAY]:
            del held[i]
        if odd:
            self._say(venue, "size", min(x[2] for x in odd.values()), names=sorted({x[0] for x in odd.values()}),
                      times={x[0]: x[1] for x in odd.values()})
        return set(odd)

    def sizes(self, venue: str, pools: dict[str, tuple], part: str) -> set[str]:
        """The same for pools read apart from ``reserves`` (Tradecraft's V7, whose reserves are not two numbers):
        id -> (name, dollars held or None)."""
        return self._sizes(venue, {i: (n, usd or 0.0, usd or 0.0, usd) for i, (n, usd) in pools.items()}, part)

    # --- one order book's price ---

    def prices(self, books: list[tuple], beside: dict[str, dict[str, tuple]]) -> set[tuple[str, str]]:
        """``books``: (venue, market, token, price in dollars, dollars within 1% of it), every one read this tick.
        ``beside``: token -> {venue: (price, dollars, whether it is an order book)}, the markets not judged here (the
        pools). Returns the (venue, market) to leave out.

        A book is held against its own last good price and against the other venues at the same moment, so a market that
        falls everywhere is no fault. Until 31 Dec 2026 neither was looked at: Temple's CBTC at ten times its price made
        CBTC $500,145 on the site, and Kora's at 30% more won best execution (cases x1, x2 of 30 Dec)."""
        held = self.state["price"]
        key = lambda b: f"{b[0]}:{b[1]}"  # noqa: E731
        bad = {key(b) for b in books if "since" in held.get(key(b), {})}

        def others(b) -> tuple[float | None, bool, float]:
            """(the other venues' price of the token, whether it can overrule this book, the dollars behind it): an order
            book elsewhere can, and pools alone when they are as deep; a thin pool is slow to follow and proves nothing."""
            there = [(x[3], x[4], True) for x in books if x[2] == b[2] and x[0] != b[0] and key(x) not in bad]
            there += [x for v, x in beside.get(b[2], {}).items() if v != b[0]]
            depth = sum(x[1] for x in there)
            if depth < MIN_BESIDE_USD:
                return None, False, depth
            return (sum(x[0] * x[1] for x in there) / depth,
                    depth >= b[4] or any(x[2] and x[1] >= MIN_BESIDE_USD for x in there), depth)

        def off(a: float, b: float) -> float:
            return abs(a / b - 1)
        for b in [b for b in books if key(b) in bad]:  # those out: is it over?
            x, p = held[key(b)], b[3]
            bad.discard(key(b))
            ref, sure, _ = others(b)
            if ref and off(p, ref) <= AGREE or not sure and x.get("p") and off(p, x["p"]) <= AGREE:
                held[key(b)] = {"p": p, "r": ref, "t": self.now}
                continue
            if off(p, x["at"]) > AGREE:  # moved on again: where no other venue can tell, its hour starts anew
                x.update(at=p, at_t=self.now)
            if not sure and self.now - x["at_t"] >= ALONE_S:
                held[key(b)] = {"p": p, "r": ref, "t": self.now}
                continue
            x.update(now=p, beside=ref, t=self.now)
            bad.add(key(b))

        def moved(b) -> float:
            x = held.get(key(b), {})
            return off(b[3], x["p"]) if x.get("p") else 0.0
        for b in sorted((b for b in books if key(b) not in bad), key=moved, reverse=True):
            x, p = held.get(key(b), {}), b[3]
            ref, sure, depth = others(b)
            gap = bool(ref) and off(p, ref) > AGREE
            if moved(b) > PRICE_STEP and self.now - x["t"] <= FRESH_S and (gap or not ref):
                wrong = True
            elif gap and sure:
                # two venues apart: the one that left where they last agreed is doubted, or the thinner if they never did
                mine = moved(b) >= off(ref, x["r"]) if x.get("p") and x.get("r") else b[4] <= depth
                wrong = mine and "off" in x and self.now - x["off"] <= FRESH_S
                if not wrong:
                    held[key(b)] = {**x, "off": self.now, "t": self.now if not x.get("p") else x["t"]}
                    continue
            else:
                wrong = False
            if wrong:
                held[key(b)] = {**{k: x[k] for k in ("p", "r") if k in x}, "since": self.now, "at": p, "at_t": self.now,
                                "now": p, "beside": ref, "t": self.now}
                bad.add(key(b))
            else:
                held[key(b)] = {"p": p, "r": ref, "t": self.now}
        for k in [k for k, x in held.items() if self.now - x["t"] > DAY]:
            del held[k]
        out = {(b[0], b[1]) for b in books if key(b) in bad}
        for v, s in sorted(out):
            x = held[f"{v}:{s}"]
            self._say(v, "price", x["since"], names=[s], prices={s: [x.get("p"), x["now"], x["beside"]]})
        return out

    # --- a dollar token books are quoted in ---

    def dollar(self, venue: str, quote: str, usd: float, books: list[str]) -> bool:
        """Whether ``quote`` is a dollar at ``usd``; if not, ``books``, those quoted in it on ``venue``, are named as out.
        Inside ``BAND`` it is taken at what it trades for, off its peg or not."""
        if BAND[0] <= usd <= BAND[1]:
            return True
        if books:
            self._say(venue, "quote", names=sorted(books), quotes={quote: float(usd)})
        return False

    def still(self, venue: str, market: str, since: float, off: float) -> None:
        """A book unchanged since ``since`` whose price the other venues have left by ``off`` (a fraction of theirs)."""
        self._say(venue, "still", int(since), names=[market], off={market: float(off)})

    # --- a venue's list of pools or markets ---

    def listed(self, venue: str, names: dict[str, str], part: str = "") -> None:
        """``names``: id -> name, everything on the list this tick. ``part``: one of a venue's lists, read apart. What
        left it is weighed by what it held at the last reading (``weigh``)."""
        held = self.state["lists"].setdefault(f"{venue}:{part}" if part else venue, {})
        gone = {i: x for i, x in held.items() if i not in names and self.now - x["t"] < DAY}
        for i in [i for i, x in held.items() if i not in names and i not in gone]:
            del held[i]
        for i, name in names.items():
            held[i] = {**held.get(i, {"f": self.now}), "n": name, "t": self.now}
        # the list as it was when they left: a token renamed brings its weight back under the new name (case T6)
        when = max((x["t"] for x in gone.values()), default=self.now)
        then = [x for x in held.values() if x.get("f", 0) <= when]
        total = [sum(x.get(k) or 0.0 for x in then) for k in ("d", "v")]
        if any(total):
            # a name with no live book and no volume counts for nothing: Temple still lists the pairs it closed on 29 Dec
            gone, then = {i: x for i, x in gone.items() if x.get("d") or x.get("v")}, [x for x in then if x.get("d") or x.get("v")]
            left = [sum(x.get(k) or 0.0 for x in gone.values()) for k in ("d", "v")]
            much = any(x > GONE_WORTH * y for x, y in zip(left, total, strict=True))
        else:
            much = len(gone) >= 2 and len(gone) > GONE_SHARE * (len(names) + len(gone))
        if much:
            self._say(venue, "list", max(x["t"] for x in gone.values()), names=sorted({x["n"] for x in gone.values()}),
                      gone=len(gone), of=len(then), live=any(total))

    def weigh(self, venue: str, worth: dict[str, tuple[float | None, float | None]], part: str = "") -> None:
        """What each name on a list holds at this reading, id -> (dollars of depth, 24h volume): what the next
        ``listed`` weighs those gone by. None: not read this time, so what it held before stands, as it does for a
        name no longer on the list."""
        held = self.state["lists"].get(f"{venue}:{part}" if part else venue, {})
        for i, (d, v) in worth.items():
            if i in held and held[i]["t"] == self.now:
                held[i].update({k: round(float(x), 2) for k, x in (("d", d), ("v", v)) if x is not None})

    # --- how much of its books a venue sends ---

    def levels(self, venue: str, books: dict[str, int], near: dict[str, float] | None = None) -> None:
        """``books``: market -> the levels on its longer side; ``near``: the dollars within 1% of its price. Two readings
        in a row, as a maker who takes his quotes away for one is no cut (Edel, 39 times in December). At a third of the
        levels alone, the rule to 31 Dec 2026, books sent at 40% of theirs passed (case h2)."""
        near = near or {}
        held = self.state["levels"].setdefault(venue, {"t": self.now, "n": {}})
        usual = held.setdefault("d", {})
        both = [s for s in books if held["n"].get(s) and books[s]]
        if len(both) >= 3 and self.now - held["t"] < DAY:
            share = statistics.median(books[s] / held["n"][s] for s in both)
            usd = statistics.median([near[s] / usual[s] for s in both if s in near and usual.get(s)] or [1.0])
            if share < 0.5 or share < 2 / 3 and usd < 0.5:
                low = held.setdefault("low", self.now)
                if self.now > low:
                    self._say(venue, "levels", low, now=round(statistics.median(books[s] for s in both)),
                              was=round(statistics.median(held["n"][s] for s in both)), near=round(usd, 3))
                return
        held.pop("low", None)
        held["n"].update(books)
        usual.update(near)
        held["t"] = self.now

    def cut(self) -> set[str]:
        """The venues whose books come short of levels at this reading, said already or not yet."""
        return {v for v, x in self.state["levels"].items() if "low" in x}

    # --- a token's depth ---

    def depths(self, tokens: dict[str, dict[str, float]], read: set[str], out: dict[str, set[str]],
               names: dict[str, str] | None = None) -> None:
        """``tokens``: token -> {venue: dollars within 1% of its price} this tick; ``read``: the venues read; ``out``: by
        venue, the tokens with a market there left out and named already; ``names``: a token as it is written. Only what
        was read both times is compared: a venue that does not answer is a gap of its own. A token renamed at a venue
        shows here (cSOL to SOL on every Temple market, case T6: cSOL's depth went from $707K to $927 in silence); the
        new name is never joined to the old by itself."""
        held = self.state["depth"]
        for k in sorted({*held, *tokens}):
            here = {v: d for v, d in tokens.get(k, {}).items() if v in read and k not in out.get(v, ())}
            x, have = held.setdefault(k, {"by": {}, "t": self.now}), sum(here.values())
            if k in (names or {}):
                x["n"] = names[k]
            if "since" in x:
                if have < DEPTH_BACK * x["was"] and self.now - x["since"] < DAY:
                    if self.now - x["since"] >= DEPTH_HOLDS_S:
                        self.found.append({"venue": None, "kind": "depth", "since": x["since"], "token": k, "name": x.get("n", k),
                                           "was": x["was"], "now": round(have, 2)})
                    x["t"] = self.now
                    continue
                for y in ("since", "was"):  # back, or a day at the new level: that is its depth now
                    del x[y]
            else:
                was = sum(d for v, (d, t) in x["by"].items()
                          if v in read and k not in out.get(v, ()) and self.now - t <= FRESH_S)
                if was >= TOKEN_USD and have < DEPTH_FALL * was:
                    x.update(since=self.now, was=round(was, 2), t=self.now)
                    continue
            x["by"] = {**{v: y for v, y in x["by"].items() if self.now - y[1] <= FRESH_S and v not in here and (
                v not in read or k in out.get(v, ()))}, **{v: [round(d, 2), self.now] for v, d in here.items()}}
            if here:
                x["t"] = self.now
            elif self.now - x["t"] > DAY:
                del held[k]

    def new_names(self, tokens: dict[str, float]) -> dict[str, float]:
        """The tokens never seen before with ``TOKEN_USD`` or more near their price, for one message to the owner; mark
        them ``name_told``. The first run knows every name already there."""
        if "names" not in self.state:
            self.state["names"] = {k: self.now for k in tokens}
        return {k: d for k, d in tokens.items() if d >= TOKEN_USD and k not in self.state["names"]}

    def name_told(self, k: str) -> None:
        self.state["names"][k] = self.now

    def fell(self) -> list[str]:
        """The tokens whose depth fell away within the last hour: one of them may be what a new name was called."""
        return sorted(k for k, x in self.state["depth"].items() if self.now - x.get("since", 0) < ALONE_S)


def with_fee(state, fee: Decimal):
    """A Tradecraft V4 pool's state at another total fee, its two parts in the same proportion."""
    k = fee / state.total_fee if state.total_fee else Decimal(0)
    return dataclasses.replace(state, lp_fee=state.lp_fee * k, operator_fee=state.operator_fee * k)


# --- the same rules over our own archive (market_archive.py), to choose limits by what they would have said ---

def _mid(b: dict) -> float | None:
    if not b.get("bids") or not b.get("asks"):
        return None
    return (float(b["bids"][0][0]) + float(b["asks"][0][0])) / 2 * float(b.get("quote_usd") or 1)


def _near(b: dict, mid: float) -> float:
    """Dollars within 1% of the book's price, both sides."""
    q = float(b.get("quote_usd") or 1)
    return sum(float(p) * float(s) * q for k in ("bids", "asks") for p, s in b[k] if abs(float(p) * q / mid - 1) <= 0.01)


def replay(directory: Path, last: int = 4) -> None:
    """The archive's last ``last`` days through every rule but the volumes' (``replay_volumes``). It keeps no list as a venue gave
    it: a pool of two tokens leaves the archive when it stops trading and a one-sided book for that reading, so the
    lists here are the CC pools', which are all kept."""
    g, told, firsts, ticks = Guards({}), Counter(), Counter(), 0
    still: dict = {}   # (venue, market) -> (signature, since)
    seen: dict = {}    # token -> {venue: (price, dollars)} at the reading before, as the collector holds it
    for path in sorted(directory.glob("*.jsonl.gz"))[-last:]:
        with gzip.open(path, "rt") as f:
            for line in f:
                d = json.loads(line)
                ticks += 1
                t, cc = d["t"], float(d["cc_usd"])
                g.begin(t)
                tok = {k: v[1] for k, v in d["tokens"].items()}
                px = lambda k: cc if k == "CC" else 1.0 if k == "USDCX" else tok.get(k)  # noqa: B023, E731
                byv: dict = {}
                worth: dict = {}
                beside: dict = {"CC": {}}
                at = {v: float(p["token_reserve"]) / float(p["cc_reserve"]) for v, p in (d["pools"].get("USDCX") or {}).items()
                      if 2 * float(p["cc_reserve"]) * cc >= MIN_BESIDE_USD}
                for k, vs in d["pools"].items():
                    for v, p in vs.items():
                        a, b = float(p["cc_reserve"]), float(p["token_reserve"])
                        byv.setdefault(v, {})[f"CC/{k}"] = (f"CC/{k}", p["cc_reserve"], p["token_reserve"], k)
                        g.fee(v, k, f"CC/{k}", Decimal(p["fee_param"]))
                        if a > 0 and b > 0:
                            beside.setdefault("CC" if k == "USDCX" else k, {})[v] = (
                                b / a if k == "USDCX" else at.get(v, cc) * a / b, a * cc * 0.00998, False)
                for v, ps in byv.items():
                    g.listed(v, {i: x[0] for i, x in ps.items()})
                    g.weigh(v, {i: (2 * float(x[1]) * cc, None) for i, x in ps.items()})
                for p in d.get("other_pools") or []:
                    i = f"{p['a']}/{p['b']}"
                    byv.setdefault(p["venue"], {})[i] = (i, p["ra"], p["rb"], None)
                    a, b = px(p["a"]), px(p["b"])
                    worth.setdefault(p["venue"], {})[i] = (float(p["ra"]) * a + float(p["rb"]) * b if a and b else
                                                           2 * float(p["ra"]) * a if a else 2 * float(p["rb"]) * b if b else None)
                for v, ps in byv.items():
                    g.reserves(v, ps, cc, lambda k: tok.get(k), worth.get(v))
                lv: dict = {}
                near: dict = {}
                books: list = []
                quoted: dict = {}
                for k, bs in d["books"].items():
                    for b in bs.values():
                        v, s = b["venue"], b["symbol"]
                        lv.setdefault(v, {})[s] = max(len(b["bids"]), len(b["asks"]))
                        if (mid := _mid(b)) is None:
                            continue
                        usd = near.setdefault(v, {})[s] = _near(b, mid)
                        books.append((v, s, k, mid, usd))
                        quoted.setdefault((v, s.replace("/", "-").rpartition("-")[2].upper()), []).append(s)
                        sig = json.dumps([b["bids"][:10], b["asks"][:10]])
                        if (v, s) not in still or still[(v, s)][0] != sig:
                            still[(v, s)] = (sig, t)
                        there = [x for w, x in seen.get(k, {}).items() if w != v]
                        w = sum(x[1] for x in there)
                        if t - still[(v, s)][1] >= 900 and w >= MIN_BESIDE_USD:
                            ref = sum(x[0] * x[1] for x in there) / w
                            if abs(mid / ref - 1) > 0.01:
                                g.still(v, s, still[(v, s)][1], mid / ref - 1)
                for v, _, k, mid, _ in books:
                    if (v, k) in quoted and ("USD" in k or k == "SBC"):
                        g.dollar(v, k, mid, quoted[(v, k)])
                g.prices(books, beside)
                for v, n in lv.items():
                    g.levels(v, n, near.get(v))
                seen = {k: {v: x[:2] for v, x in vs.items()} for k, vs in beside.items()}
                for v, _, k, mid, usd in books:
                    if usd:
                        was = seen.setdefault(k, {}).get(v, (0.0, 0.0))
                        seen[k][v] = ((was[0] * was[1] + mid * usd) / (was[1] + usd), was[1] + usd)
                g.depths({k: {v: x[1] for v, x in vs.items()} for k, vs in seen.items()}, set(byv) | set(lv), {})
                if new := g.new_names({k: sum(x[1] for x in vs.values()) for k, vs in seen.items() if k != "CC"}):
                    print(time.strftime("%d %b %H:%M", time.gmtime(t)), "a new token:", {k: round(x) for k, x in new.items()})
                    for k in new:
                        g.name_told(k)
                before = g._before
                for x in g.end():
                    who = f"{x.get('token') or x['venue']}:{x['kind']}"
                    told[who] += 1
                    if f"{x['venue']}:{x['kind']}" not in before or x["kind"] == "depth" and t - x["since"] < 2 * DEPTH_HOLDS_S - 300:
                        firsts[who] += 1
                        print(time.strftime("%d %b %H:%M", time.gmtime(t)), {k: v for k, v in x.items() if k != "since"})
    print(ticks, "readings; how often each was said anew:", dict(firsts.most_common()))
    print("and at how many readings:", dict(told.most_common()))


def replay_volumes(hist: dict, days: int = 30, second=("temple", "kora", "edel", "cantex", "tradecraft")) -> dict[str, dict]:
    """How often each venue's volume would have been doubted over the last ``days`` of our hourly record
    (venue_history.json): ``old``, by the rule to 31 Dec 2026 (over 3 times between two readings), and ``new``, by
    ``Guards.volume``, with how many of them have a second route to ask. The five-minute archive keeps no volume by
    venue, so these are the steps from hour to hour: a slow climb counts here though five minutes of it would not, and a
    spike between two readings does not. A doubt is taken as settled at once, as when the second route agrees, so each
    jump counts once."""
    h = hist.get("hourly") or {}
    ts, out = h.get("t") or [], {}
    for slug, cols in (h.get("venues") or {}).items():
        for column in ("spot_volume", "perp_volume"):
            rows = [(t, v) for t, v in zip(ts, cols.get(column) or []) if v is not None and t >= ts[-1] - days * DAY]
            if not rows:
                continue
            asks, daily, x, last = slug in second, volume_ledger.readings(hist, slug, column), Guards({}), None
            n = out[f"{slug} {column.partition('_')[0]}"] = {"readings": len(rows), "old": 0, "new": 0, "asks": asks, "at": []}
            for t, v in rows:
                if last and t - last[0] <= MAX_GAP_S and max(v, last[1]) >= MIN_USD and _times(v, last[1]) > STEP:
                    n["old"] += 1
                last = (t, v)
                x.begin(t)
                today = t - t % DAY
                x.volume(slug, v, second=asks, daily=[daily[d] for d in sorted(daily) if today - RECORD_DAYS * DAY <= d < today])
                x.volume_said(slug)
                if found := x.end():
                    n["new"] += 1
                    n["at"].append((t, found[0].get("edge") or found[0]["was"], v))
                    x.accept(slug, v)
    return out


def accept_volume(state: Path, venue: str) -> str:
    """Ask the collector to take the volume ``venue`` reports, now in doubt, as real: it does at its next reading, if the
    venue then reports about the same. Raises ValueError when nothing of the venue's is in doubt."""
    held = json.loads((state / "guards.json").read_text()).get("volume") or {}
    doubted = {v: x["odd"]["now"] for v, x in held.items() if "now" in (x.get("odd") or {})}
    if venue not in doubted:
        raise ValueError(f"No volume of {venue}'s is in doubt." + (f" In doubt: {', '.join(sorted(doubted))}." if doubted else ""))
    path = state / ACCEPT_FILE
    have = json.loads(path.read_text()) if path.exists() else {}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(have | {venue: doubted[venue]}))
    os.replace(tmp, path)
    return (f"{venue}: ${doubted[venue]:,.0f} in 24 hours will be counted from the collector's next reading, within five minutes, "
            "if the venue still reports about as much then.")


def in_doubt(state: Path) -> set[str]:
    """The venues whose whole 24h volume is in doubt now, by the collector's own state: weekly.py takes no day of theirs
    from the route that gives it. Empty when nothing is, or the state is not there."""
    try:
        held = json.loads((state / "guards.json").read_text()).get("volume") or {}
        return {v for v, x in held.items() if (x.get("odd") or {}).get("whole")}
    except (OSError, ValueError, AttributeError):
        return set()


def main(args: list[str]) -> None:
    if args[:1] == ["accept"] and len(args) == 3:
        try:
            print(accept_volume(Path(args[1]), args[2]))
        except (OSError, ValueError) as exc:
            sys.exit(str(exc))
    elif args[:1] == ["volumes"] and len(args) in (2, 3):
        for name, n in replay_volumes(json.loads(Path(args[1]).read_text()), int(args[2]) if len(args) > 2 else 30).items():
            print(f"{name}: {n['readings']} readings, doubted {n['old']} times by the old rule, {n['new']} by this one"
                  f"{' (each asked of its second route)' if n['asks'] else ''}")
            for t, was, now in n["at"]:
                print("   ", time.strftime("%d %b %H:%M", time.gmtime(t)), f"{was:,.0f} -> {now:,.0f}")
    else:
        replay(Path(args[0]), int(args[1]) if len(args) > 1 else 4)


if __name__ == "__main__":
    main(sys.argv[1:])
