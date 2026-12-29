"""Records put right after the fact: what a feed that stood still had put into them, taken out once, and said.

From 28 December 2026 07:20 UTC Rocky's public API answered every read with the same books (feed_watch.py found
it on 29 December). Until it was left out, our records took those standing prices as quotes: the paper desk
booked trips and orders on them, the feed fired spread alerts, four tokens' prices and premiums carried them,
and the hourly record of best execution named Rocky best. ``STILL`` holds the window; each function takes one
record, corrects it once and writes under ``corrections`` in that record what was changed, in words a reader sees.

The four tokens' prices are worked out again from the archive of every reading (market_archive.py), from the
same markets and weights without Rocky's books (``repairs/rocky_2026-12-28.json``; with them, the same sum gave
back the published eXAU and BETH prices to 0.0002% in the middle). Where Temple's books were not read either,
the sample is blank.
"""

from __future__ import annotations

import json
from pathlib import Path

import model as m

ID = "rocky-standing-2026-12-28"
STILL = {"rocky": (1798442411, 1798560900)}  # venue -> from, to (unix): its books in our records stood still
NAMES = {"rocky": "Rocky"}
DATA = Path(__file__).parent / "repairs" / "rocky_2026-12-28.json"
WHEN = "28 Dec 07:20 to 29 Dec 16:15 UTC"


def standing(venue: str | None, t: float) -> bool:
    a, b = STILL.get(venue or "", (0, 0))
    return a <= t < b


def any_standing(t: float) -> bool:
    return any(a <= t < b for a, b in STILL.values())


def _done(record: dict) -> bool:
    return ID in {x.get("id") for x in record.get("corrections") or []}


def _say(record: dict, now: int, text: str, **more) -> None:
    record["corrections"] = [*(record.get("corrections") or []), {"id": ID, "t": int(now), "text": text, **more}]


def reading(r: dict | None) -> dict | None:
    """One reading of the market archive without the books that stood still in it, named in its ``not_read``."""
    if r is None or not any_standing(r["t"]):
        return r
    out = [v for v in STILL if standing(v, r["t"])]
    books = {k: {n: b for n, b in bs.items() if b.get("venue") not in out} for k, bs in (r.get("books") or {}).items()}
    named = {x.get("venue") for x in r.get("not_read") or []}
    said = [{"venue": v, "name": NAMES[v], "missing": "all", "markets": None,
             "short": f"{NAMES[v]} (its public feed had not changed since 28 Dec 07:20 UTC)",
             "text": f"{NAMES[v]}: its public feed had not changed since 28 Dec 07:20 UTC, so it is not compared here."}
            for v in out if v not in named]
    return {**r, "books": {k: bs for k, bs in books.items() if bs}, "not_read": [*(r.get("not_read") or []), *said]}


def prices(history: dict, now: int, data: dict | None = None) -> bool:
    """history.json: the tokens' samples of the window, the price from ``DATA`` (blank where it has none) and the
    premium moved with it."""
    if _done(history) or not history.get("t"):
        return False
    data = data or json.loads(DATA.read_text())
    at = {t: i for i, t in enumerate(data["t"])}
    n = 0
    for k, new in data["usd"].items():
        usd, prem = history["usd"].get(k) or [], (history.get("premium") or {}).get(k) or []
        for i, t in enumerate(history["t"][:len(usd)]):
            if not any_standing(t) or usd[i] is None:
                continue
            old, usd[i] = usd[i], new[at[t]] if t in at else None
            if i < len(prem) and prem[i] is not None:
                prem[i] = round((1 + prem[i]) * usd[i] / old - 1, 6) if usd[i] else None
            n += 1
    if n:
        _say(history, now, f"Corrected on 29 Dec 2026: prices of {WHEN} were worked out again without Rocky, whose "
             "public feed had stopped changing. Blank where no other order book was read.", keys=sorted(data["usd"]))
    return bool(n)


def desk(record: dict, now: int, data: dict | None = None) -> bool:
    """desk.json: the router's orders won by, or measured against, a standing venue and the trips through one leave
    the lists, the counts, the totals and every point of the running totals. The lists keep the last 400 only, so
    those of the window up to our copy of the record are in ``DATA``."""
    router, arb = record.get("router") or {}, record.get("arb") or {}
    if _done(record) or not record.get("pnl"):
        return False
    kept = (data or json.loads(DATA.read_text()))["desk"]
    if arb.get("since") != kept["since"]:  # another record than the one ``DATA`` was taken from
        return False
    bad_order = lambda f: standing(f["venue"], f["t"]) or standing(f.get("other"), f["t"])  # noqa: E731
    bad_trip = lambda x: standing(x["buy_on"], x["t"]) or standing(x["sell_on"], x["t"])  # noqa: E731
    fills, trades = router.get("fills") or [], arb.get("trades") or []
    orders = kept["orders"] + [[f["t"], f["venue"], f["extra_usd"]] for f in fills if f["t"] > kept["until"] and bad_order(f)]
    trips = kept["trips"] + [[x["t"], x["net_usd"]] for x in trades if x["t"] > kept["until"] and bad_trip(x)]
    router["fills"], arb["trades"] = [f for f in fills if not bad_order(f)], [x for x in trades if not bad_trip(x)]
    usd, net = sum(x[2] for x in orders), sum(x[1] for x in trips)
    router["n"] -= len(orders)
    router["extra_usd"] = round(router["extra_usd"] - usd, 4)
    for _, venue, _ in orders:
        router["by_venue"][venue] -= 1
    router.update(m.router_stats(router["fills"]))
    arb["pnl_usd"] = round(arb["pnl_usd"] - net, 4)
    record["pnl"] = [[t, round(a - sum(x[2] for x in orders if x[0] <= t), 4),
                      round(b - sum(x[1] for x in trips if x[0] <= t), 4)] for t, a, b in record["pnl"]]
    _say(record, now, f"Corrected on 29 Dec 2026: {len(trips)} trips (${net:,.0f}) and {len(orders)} router orders "
         f"(${usd:,.0f}) of {WHEN} were taken out. They counted prices on Rocky, whose public feed had stopped changing.",
         trips=len(trips), trips_usd=round(net, 2), orders=len(orders), orders_usd=round(usd, 2))
    return True


def alerts(state: dict, now: int) -> bool:
    """alerts.json: the spread alerts of the window that named a standing venue leave the feed."""
    feed = state.get("feed") or []
    gone = [x for x in feed if x.get("kind") == "route"
            and any(standing(v, x.get("t") or 0) and n in x.get("text", "") for v, n in NAMES.items())]
    if _done(state) or not gone:
        return False
    state["feed"] = [x for x in feed if x not in gone]
    _say(state, now, f"{len(gone)} spread alerts of {WHEN} were taken out on 29 Dec 2026: they counted prices on Rocky, "
         "whose public feed had stopped changing.", withdrawn=len(gone))
    return True
