"""Every venue's daily spot volume for the last month, with each day's records side by side
(``api/v1/volume.json``, written by the weekly job twice a day).

A day's volume on a venue can be read up to three ways, and the ledger keeps every one it has:

- ``venue_day``: the venue's own record of that exact UTC day. Temple's settled volume (and each
  market's), Cantex's volume in CC at the mean of our CC price readings that day, Tradecraft's
  hourly volume history summed into the day.
- ``venue_24h``: our reading, just after midnight UTC, of the venue's own rolling 24-hour counter
  (the only figure Rocky spot and Pool Party publish). Kora and Edel are read this way; where that
  reading is missing or falls short of their own daily candles, the candles are the ``venue_day``
  (weekly.repair_days).
- ``outside``: an outside aggregator's daily record of the closed day, read after the day ended; a
  day equal to the one before to the cent is a stuck record and is left out.

``usd`` is the first of those, in that order (the weekly card counts the same figure). ``spread``
is how far the records the day has disagree (largest over smallest, less one) and ``check`` says
``agree`` (within ``AGREE``), ``differ``, or ``single`` (one record only). A venue's own day record
and the aggregator's can share a source (Temple's agree to the dollar), so ``agree`` means the
records match, not that they were made independently; our midnight reading of the venue's live
counter is the one made by us.

The venues' own trade counts (Temple's and Cantex's, Temple's per market too) are kept off the web
root (``COUNTS_FILE`` in the state directory, written by the weekly job) and are not published: the
number of trades and the average trade size are given on request, from ``averages`` (run this file
with ``--averages``).

For anyone who has to state how much traded where: an issuer's or an oracle's adoption figure, a
reward programme's baseline, a reviewer checking either.
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

DAY = 86400
DAYS = 30
AGREE = 0.05
# a venue's own day record (weekly/days.json), by our slug
OWN_DAY = {"temple", "cantex", "rocky", "kora", "edel"}
FILLED = {"kora", "edel"}  # their own day record only fills the days our midnight reading missed
SOURCES = {
    "venue_day": "the venue's own record of that UTC day",
    "venue_24h": "our reading of the venue's own rolling 24-hour volume just after midnight UTC",
    "outside": "an outside aggregator's daily record of the closed day",
}
# where a venue's own day record comes from, as the ledger says it
OWN_SOURCE = {"temple": "Temple's settled volume for the day",
              "cantex": "Cantex's volume in CC for the day, at the mean of our CC price readings that day",
              "kora": "Kora's daily candles at each day's average price, for a day our midnight reading missed or fell short of",
              "edel": "Edel's daily candles at each day's average price, for a day our midnight reading missed or fell short of",
              "tradecraft": "Tradecraft's hourly volume history, summed into the day; from 26 Dec 2026 with its V7 pools, by "
                            "their 24-hour figures read just after midnight UTC",
              "rocky": "Rocky's daily candles over every spot book it lists or listed, from 20 Oct 2026 (its "
                       "candles for 16-19 Oct, around an outage, disagree with its own 24-hour counter)"}
# what a reader needs to know before comparing a venue's figures
NOTES = {"temple": "Temple's volume report leaves out its markets quoted in another token than a dollar (cSOL/SBC, open "
                   "since 8 Dec 2026). They are added here from Temple's own public list of what settled, since 30 Dec "
                   "2026 and for the days before it too.",
         "pool-party": "Pool Party's own 24-hour headline and the outside record add up both sides of every "
                       "swap; our reading counts the CC side of swaps in its CC pools only, so it reads lower "
                       "by design."}
OUTSIDE_FINAL_S = 6 * 3600  # the aggregator's point for a closed day is final this long after (weekly.final_after)
# venues the outside record cannot read, from this day on: DefiLlama adds up Rocky's 24h ticker, which broke
# on 28 Oct 2026, and has since given Rocky $0 to $2,826 a day against $130K to $400K by its candles
OUTSIDE_BROKEN = {"rocky": 1793145600}
READING_WINDOW_S = 3600     # our first reading within this of 00:00 UTC stands for the day that closed
COUNTS_FILE = "volume_counts.json"  # in the state directory, beside the web root
ON_REQUEST = ("Trade counts and the average trade size per venue and day (Temple also per market) are "
              "recorded and given on request: https://cantonvenues.com/#contact")


def _day(t: int) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d")


def readings(hist: dict, slug: str, column: str = "spot_volume") -> dict[int, float]:
    """Our first hourly reading of the venue's rolling 24 h spot volume after each midnight UTC, by
    the day it closes (the weekly card's figure for Rocky spot and Pool Party). ``column`` reads another
    of the hourly figures the same way (``perp_volume``: the venue pages' daily perps chart)."""
    h = hist.get("hourly") or {}
    col = ((h.get("venues") or {}).get(slug) or {}).get(column) or []
    out: dict[int, float] = {}
    for x, v in zip(h.get("t") or [], col, strict=False):
        day = x - x % DAY - DAY
        if x % DAY < READING_WINDOW_S and v and v > 0 and day not in out:
            out[day] = float(v)
    return out


def first_read(hist: dict, slug: str) -> int | None:
    """When our hourly samples first hold a spot volume of the venue: the day a venue we add is read from, before any
    day of it has closed. None for one never read (its samples start when the file does, its volume when it is read)."""
    h = hist.get("hourly") or {}
    col = ((h.get("venues") or {}).get(slug) or {}).get("spot_volume") or []
    return next((int(x) for x, v in zip(h.get("t") or [], col, strict=False) if v is not None), None)


def last_read(hist: dict, slug: str) -> int | None:
    h = hist.get("hourly") or {}
    col = ((h.get("venues") or {}).get(slug) or {}).get("spot_volume") or []
    return next((int(x) for x, v in zip(reversed(h.get("t") or []), reversed(col), strict=False) if v is not None), None)


def outside_broken(slug: str, t: int) -> bool:
    """Whether the outside record of the day from ``t`` is no figure for this venue (``OUTSIDE_BROKEN``)."""
    return slug in OUTSIDE_BROKEN and t >= OUTSIDE_BROKEN[slug]


def _daily(hist: dict, slug: str) -> tuple[str | None, dict[int, float]]:
    """(its source, each closed day's final point) from venue_history's daily series, leaving out a
    stuck aggregator day (equal to the day before to the cent)."""
    series = (hist.get("daily") or {}).get(slug) or {}
    source, read = series.get("source"), series.get("t") or 0
    points = {int(t): v for t, v in series.get("points") or []}
    out = {}
    for t, v in points.items():
        if not v or v <= 0:
            continue
        stuck = round(v, 2) == round(points.get(t - DAY) or 0, 2)
        if source == "defillama" and (stuck or outside_broken(slug, t) or read < t + DAY + OUTSIDE_FINAL_S):
            continue
        # 30 Nov 2026: Tradecraft's history read before the day closed holds a partial last hour; the
        # weekly card counts it only from a read after the close (weekly.final_after), and so does this
        if source != "defillama" and read < t + DAY:
            continue
        out[t] = float(v)
    return source, out


def venue_days(hist: dict, cache: dict, slug: str, days: list[int]) -> list[dict]:
    """The ledger's rows for ``slug`` on ``days``. ``markets_usd``: the day's figure by market where it
    is kept, the venue's own (Temple, Rocky: weekly/days.json) or venue_history.json ``market_days``
    when that record is the one ``usd`` came from (Tradecraft's hourly history by pool; Kora's
    per-market figures read with its midnight reading); Cantex's per-pool readings are another record
    than its own day figure, so they are not given as its split here."""
    source, daily = _daily(hist, slug)
    reading = readings(hist, slug)
    own = cache.get(slug) or {}
    md = (hist.get("market_days") or {}).get(slug) or {}
    md_source = {"tradecraft": "venue_day", "venue_24h": "venue_24h"}.get(md.get("source"))
    md_days = md.get("days") or {}
    rows = []
    for t in days:
        figs: dict[str, float] = {}
        rec = own.get(str(t)) or {}
        if slug in OWN_DAY and rec.get("usd"):
            figs["venue_day"] = float(rec["usd"])
        elif slug in OWN_DAY and rec.get("still"):
            figs["venue_day"] = 0.0  # a day without a trade (weekly.stood_still), not one without a record
        elif source == "tradecraft" and t in daily:
            figs["venue_day"] = daily[t]
        if t in reading:
            figs["venue_24h"] = reading[t]
        if source == "defillama" and t in daily:
            figs["outside"] = daily[t]
        row: dict = {"day": _day(t), "t": t}
        if figs:
            best = next(k for k in SOURCES if k in figs)
            spread = max(figs.values()) / min(figs.values()) - 1 if len(figs) > 1 and min(figs.values()) else None
            row.update(usd=round(figs[best], 2), source=best,
                       figures={k: round(v, 2) for k, v in figs.items()},
                       spread=None if spread is None else round(spread, 5),
                       check="single" if spread is None else ("agree" if spread <= AGREE else "differ"))
        else:
            row.update(usd=None, check="none")
        if row["usd"] == 0:
            row["still"] = True
        if rec.get("cc") is not None:
            row["volume_cc"] = round(float(rec["cc"]), 4)
        if rec.get("markets"):
            row["markets_usd"] = {sym: round(usd, 2) for sym, usd in sorted(rec["markets"].items())}
        elif md_days.get(str(t)) and row.get("source") is not None and row["source"] == md_source:
            row["markets_usd"] = {sym: round(usd, 2) for sym, usd in sorted(md_days[str(t)].items())}
        rows.append(row)
    return rows


def build(hist: dict, cache: dict, now: int, venues: list[dict]) -> dict:
    """volume.json: ``hist`` is venue_history.json, ``cache`` weekly/days.json (the venues' own day
    records), ``venues`` the venue pages' list (those with any spot record are kept, and those whose spot volume
    was read in these days or since)."""
    end = now - now % DAY
    days = [end - (DAYS - n) * DAY for n in range(DAYS)]
    known = set(hist.get("daily") or {}) | set(cache) | set((hist.get("hourly") or {}).get("venues") or {})
    out_venues = []
    for v in venues:
        if v["slug"] not in known:
            continue
        rows = venue_days(hist, cache, v["slug"], days)
        # a venue read for less than a day has no closed day yet and is named as missing from each one all the same
        # (OneSwap, Supanova and Cardiv on 30 Dec 2026: in no total, and nothing here said so)
        if not any(r["usd"] is not None for r in rows) and (last_read(hist, v["slug"]) or 0) < days[0]:
            continue
        out_venues.append({"slug": v["slug"], "name": v["name"], "own_record": OWN_SOURCE.get(v["slug"]),
                           **({"note": NOTES[v["slug"]]} if v["slug"] in NOTES else {}), "days": rows})
    by_day = []
    for i, t in enumerate(days):
        have = [(v["name"], v["days"][i]["usd"]) for v in out_venues if v["days"][i]["usd"] is not None]
        by_day.append({"day": _day(t), "t": t, "usd": round(sum(x for _, x in have), 2),
                       "venues": [n for n, _ in have],
                       "missing": [v["name"] for v in out_venues if v["days"][i]["usd"] is None]})
    return {"t": now, "days": DAYS, "agree_within": AGREE, "sources": SOURCES, "venues": out_venues,
            "by_day": by_day,
            "method": ("Spot volume per venue per closed UTC day. usd is the venue's own day record where it "
                       "publishes one, else our midnight reading of its 24-hour counter, else an outside "
                       "daily record; for Kora and Edel their own daily candles stand only where our reading is "
                       "missing or over 10% short; a day marked still had no trade; figures lists every record the day has and check says whether they "
                       f"agree within {int(AGREE * 100)}%. A venue with no record for a day is missing that "
                       "day, never estimated. Perpetuals are not counted; the days of OneSwap, Supanova and Cardiv start on 30 Dec 2026, when we first "
                       "read their volume. by_day's missing names the venues listed here that have no figure for the day."),
            "on_request": ON_REQUEST}


def averages(cache: dict, counts: dict, now: int, days: int = DAYS) -> list[dict]:
    """For a request: each venue's trades and average trade in dollars per closed day (Temple per
    market too), from the venues' own day records (``cache``) and their counts (``counts``)."""
    end = now - now % DAY
    out = []
    for slug in sorted(counts):
        for t in range(end - days * DAY, end, DAY):
            n, rec = (counts[slug].get(str(t)) or {}), (cache.get(slug) or {}).get(str(t)) or {}
            if not n.get("trades") or not rec.get("usd"):
                continue
            row = {"venue": slug, "day": _day(t), "usd": round(rec["usd"], 2), "trades": n["trades"],
                   "avg_trade_usd": round(rec["usd"] / n["trades"], 2)}
            mt, mu = n.get("market_trades") or {}, rec.get("markets") or {}
            if mt:
                row["markets"] = {s: {"usd": round(mu[s], 2), "trades": k, "avg_trade_usd": round(mu[s] / k, 2)}
                                  for s, k in sorted(mt.items()) if k and mu.get(s)}
            out.append(row)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="Trade counts and average trade size per venue and day, on request")
    ap.add_argument("--averages", action="store_true", required=True)
    ap.add_argument("--out", type=Path, required=True, help="the web root (its weekly/days.json)")
    ap.add_argument("--state", type=Path, help="private records (default: <out>-state)")
    ap.add_argument("--days", type=int, default=DAYS)
    args = ap.parse_args()
    state = args.state or args.out.with_name(args.out.name + "-state")
    cache = json.loads((args.out / "weekly" / "days.json").read_text())
    counts = json.loads((state / COUNTS_FILE).read_text())
    now = int(datetime.now(UTC).timestamp())
    print(json.dumps(averages(cache, counts, now, args.days), indent=1))


if __name__ == "__main__":
    main()
