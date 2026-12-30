"""Whether what a venue answers can be so: the checks between a venue's answer and our figures.

The review of 29 Dec 2026 changed one venue's answer at a time (a volume 1,000 times over, a fee in other units,
reserves in other units, a pool list cut by a page limit, books cut to five levels) and every one of them went
to the API on the next tick with nothing said. Each check here looks at one kind of answer, against what the same
venue answered before, and gives a fact for ``gaps.build`` to put into words beside the figures; the watchdog tells
the owner. The figures the venue states are never made up for:

- ``volume``: a 24h volume that moved over ``STEP`` times within one reading. A rolling 24 hours moves by what trades
  in five minutes, so a step is a fault or a change of units, while the same move over hours is trade. Shown as
  the venue reports it, with that said, and kept out of our own records, for a day or until it is back.
- ``fee``: outside 0 to 1%, or ``FEE_STEP`` times the last one. The last good fee stands, and that is said; a pool
  never seen with a good one is left out.
- ``reserves``: over half of a venue's pools with both sides over ``STEP`` times larger (or smaller) than at the last
  good read: other units, so the venue is left out. One CC pool whose own price moved over ``STEP`` times: that pool is
  left out until its price is back, or the token's other markets agree with it, or for an hour if it has none.
- ``listed``: over a fifth of the pools or markets a venue listed in the last 24 hours, two at least, gone from
  its list: said for the day.
- ``funding``: over 4% an hour: shown as unknown.
- ``levels``: a venue's books at under a third of their usual number of levels: its prices stand, its depth is
  said to read low.

``python guards.py <state>/market`` replays the last days of our own archive through the same rules and prints what
they would have said (how the limits were chosen; run it before changing one).
"""

from __future__ import annotations

import dataclasses
import gzip
import json
import statistics
import sys
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path

DAY = 86400
STEP = 3.0
MIN_VOLUME_USD = 50_000  # under it a single trade is a step
MAX_GAP_S = 3 * 3600     # a venue back after longer than this is compared with nothing
FEE_MAX = Decimal("0.01")
FEE_STEP = 20
MIN_POOL_USD = 500       # a pool of a few dollars moves its own price three times with one swap
AGREE = 0.10
ALONE_S = 3600
GONE_SHARE = 0.2
FUNDING_MAX_1H = 0.04    # 4% an hour, past any exchange's cap


def _times(a: float, b: float) -> float:
    """How many times apart two figures are, 1 or more."""
    if a == b:
        return 1.0
    return float("inf") if min(a, b) <= 0 else max(a, b) / min(a, b)


class Guards:
    """``state`` is kept on disk by the collector (guards.json), so a restart compares with the last good reading."""

    def __init__(self, state: dict | None) -> None:
        self.state = state if isinstance(state, dict) else {}
        for k in ("volume", "fee", "reserves", "lists", "levels", "since"):
            self.state.setdefault(k, {})
        self.found: list[dict] = []
        self.now = 0

    def begin(self, now: int) -> None:
        self.now, self.found, self._before = int(now), [], dict(self.state["since"])

    def end(self) -> list[dict]:
        """This tick's findings; what was not found again starts anew the next time."""
        self.state["since"] = {f"{x['venue']}:{x['kind']}": x["since"] for x in self.found}
        return self.found

    def _say(self, venue: str, kind: str, since: int | None = None, **facts) -> dict:
        key = f"{venue}:{kind}"
        have = next((x for x in self.found if x["venue"] == venue and x["kind"] == kind), None)
        if have is not None:  # a second list of the same venue (Tradecraft's V4 and V7 pools)
            have["names"] = sorted({*have.get("names", ()), *facts.get("names", ())})
            for k in ("of", "gone"):
                if k in facts:
                    have[k] = have.get(k, 0) + facts[k]
            return have
        x = {"venue": venue, "kind": kind, "since": int(since or self._before.get(key) or self.now), **facts}
        self.found.append(x)
        return x

    def odd(self, venue: str, kind: str) -> dict | None:
        return next((x for x in self.found if x["venue"] == venue and x["kind"] == kind), None)

    # --- a venue's 24h volume ---

    def volume(self, venue: str, value: float | None) -> None:
        if value is None:
            return
        held = self.state["volume"].get(venue)
        new = {"v": value, "t": self.now}
        if held:
            if o := held.get("odd"):
                if _times(value, o["was"]) > STEP and self.now - o["since"] < DAY:
                    new["odd"] = o
            elif (self.now - held["t"] <= MAX_GAP_S and max(value, held["v"]) >= MIN_VOLUME_USD
                    and _times(value, held["v"]) > STEP):
                new["odd"] = {"was": held["v"], "since": self.now}
        self.state["volume"][venue] = new
        if o := new.get("odd"):
            self._say(venue, "volume", o["since"], was=o["was"], now=value)

    # --- fees ---

    def fee(self, venue: str, market: str, name: str, fee: Decimal | None) -> Decimal | None:
        """The fee to use: the one stated, or the last good one (None when there is none)."""
        if fee is None:
            return None
        key = f"{venue}:{market}"
        last = Decimal(self.state["fee"][key]) if key in self.state["fee"] else None
        if 0 <= fee <= FEE_MAX and not (last and fee and _times(float(fee), float(last)) >= FEE_STEP):
            self.state["fee"][key] = str(fee)
            return fee
        x = self._say(venue, "fee", names=[name], stated=float(fee), held=float(last) if last is not None else None)
        if last is None:
            x["out"] = sorted({*x.get("out", ()), name})
        return last

    def funding(self, venue: str, market: str, rate_1h: float) -> None:
        """A perps funding rate over ``FUNDING_MAX_1H``: shown as unknown (the collector leaves it out)."""
        self._say(venue, "funding", names=[market], stated=rate_1h)

    # --- pools' reserves ---

    def reserves(self, venue: str, pools: dict[str, tuple], cc_usd: float, elsewhere) -> tuple[bool, set[str]]:
        """``pools``: id -> (name, one side, the other, the token against CC or None for a pool of two others),
        CC's side first where there is one. ``elsewhere(token)``: the token's price in dollars last tick, or None.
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
        out = set()
        for i, (name, a, b, token) in pools.items():
            was = held.get(i)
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

    # --- a venue's list of pools or markets ---

    def listed(self, venue: str, names: dict[str, str], part: str = "") -> None:
        """``names``: id -> name, everything on the list this tick. ``part``: one of a venue's lists, read apart."""
        held = self.state["lists"].setdefault(f"{venue}:{part}" if part else venue, {})
        gone = {i: x for i, x in held.items() if i not in names and self.now - x["t"] < DAY}
        for i in [i for i, x in held.items() if i not in names and i not in gone]:
            del held[i]
        for i, name in names.items():
            held[i] = {"n": name, "t": self.now}
        n = len(names) + len(gone)
        if len(gone) >= 2 and len(gone) > GONE_SHARE * n:
            self._say(venue, "list", max(x["t"] for x in gone.values()), names=sorted({x["n"] for x in gone.values()}),
                      gone=len(gone), of=n)

    # --- how much of its books a venue sends ---

    def levels(self, venue: str, books: dict[str, int]) -> None:
        """``books``: market -> the levels on its longer side."""
        held = self.state["levels"].setdefault(venue, {"t": self.now, "n": {}})
        both = [(books[s], held["n"][s]) for s in books if held["n"].get(s) and books[s]]
        if len(both) >= 3 and self.now - held["t"] < DAY and statistics.median(a / b for a, b in both) < 1 / STEP:
            self._say(venue, "levels", now=round(statistics.median(a for a, _ in both)),
                      was=round(statistics.median(b for _, b in both)))
            return
        held["n"].update(books)
        held["t"] = self.now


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
    """Dollars within 1% of the book's price, its thinner side."""
    q = float(b.get("quote_usd") or 1)
    side = [sum(float(p) * float(s) * q for p, s in b[k] if abs(float(p) * q / mid - 1) <= 0.01) for k in ("bids", "asks")]
    return min(side)


def replay(directory: Path, last: int = 4) -> None:
    g, told, ticks = Guards({}), Counter(), 0
    still: dict = {}   # (venue, market) -> (signature, since)
    off, runs = Counter(), {}
    for path in sorted(directory.glob("*.jsonl.gz"))[-last:]:
        with gzip.open(path, "rt") as f:
            for line in f:
                d = json.loads(line)
                ticks += 1
                t, cc = d["t"], float(d["cc_usd"])
                g.begin(t)
                tok = {k: v[1] for k, v in d["tokens"].items()}
                byv: dict = {}
                for k, vs in d["pools"].items():
                    for v, p in vs.items():
                        byv.setdefault(v, {})[f"CC/{k}"] = (f"CC/{k}", p["cc_reserve"], p["token_reserve"], k)
                        g.fee(v, k, f"CC/{k}", Decimal(p["fee_param"]))
                for p in d.get("other_pools") or []:
                    byv.setdefault(p["venue"], {})[f"{p['a']}/{p['b']}"] = (f"{p['a']}/{p['b']}", p["ra"], p["rb"], None)
                for v, ps in byv.items():
                    g.listed(v, {i: x[0] for i, x in ps.items()})
                    g.reserves(v, ps, cc, lambda k: tok.get(k))
                lv: dict = {}
                quotes: dict = {}
                for k, bs in d["books"].items():
                    for name, b in bs.items():
                        v = b["venue"]
                        lv.setdefault(v, {})[b["symbol"]] = max(len(b["bids"]), len(b["asks"]))
                        if (mid := _mid(b)) is not None and k != "CC":
                            sig = json.dumps([b["bids"][:10], b["asks"][:10]])
                            key = (v, b["symbol"])
                            if key not in still or still[key][0] != sig:
                                still[key] = (sig, t)
                            quotes.setdefault(k, []).append((v, b["symbol"], mid, _near(b, mid), t - still[key][1], "book"))
                    for v, p in (d["pools"].get(k) or {}).items():
                        if k != "CC":
                            quotes.setdefault(k, []).append((v, "pool", float(p["cc_reserve"]) * cc / float(p["token_reserve"]),
                                                             float(p["cc_reserve"]) * cc * 0.005, 0, "pool"))
                for v, n in lv.items():
                    g.levels(v, n)
                for k, qs in quotes.items():
                    for v, sym, mid, near, quiet, kind in qs:
                        if kind == "book" and quiet >= 900:
                            peers = [(x[2], x[3], x[5]) for x in qs if x[0] != v and x[3] > 0]
                            w = sum(x[1] for x in peers)
                            told["books still 15 min"] += 1
                            if w >= 1000 and abs(mid / (sum(x[0] * x[1] for x in peers) / w) - 1) > 0.01:
                                off[(v, sym, "a book among its peers" if any(x[2] == "book" for x in peers) else "pools alone")] += 1
                                runs.setdefault((v, sym), []).append((t, round(quiet / 60), round(mid / (sum(x[0] * x[1] for x in peers) / w) - 1, 4), round(near), round(w)))
                for x in g.end():
                    told[f"{x['venue']}:{x['kind']}"] += 1
                    if x["since"] == t:
                        print(time.strftime("%d %b %H:%M", time.gmtime(t)), {k: v for k, v in x.items() if k != "since"})
    print(ticks, "ticks;", dict(told))
    print("still 15 min and over 1% off its peers:", {" ".join(k): n for k, n in off.items()})
    for k, xs in runs.items():
        print("  ", *k, len(xs), "ticks, e.g.", xs[:2], xs[-1:])


if __name__ == "__main__":
    replay(Path(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 4)
