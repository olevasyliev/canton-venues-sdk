"""Per-venue history for the venue pages, kept small in ``api/v1/venue_history.json``.

Two kinds of series, each labelled on the page with where it comes from and since when:

- ``daily``: one day's volume per point, from an outside record that already goes back. DefiLlama's
  Canton DEX overview carries a per-protocol daily breakdown (``totalDataChartBreakdown``, read
  2026-10-07) for Temple, Cantex, Rocky spot and Pool Party; Tradecraft's own ``/volume_history``
  route gives each pool's hourly volume for the last week, summed here into complete UTC days and
  kept as they accumulate. ``daily_total`` is the sum of the protocols on DefiLlama's Canton list for each day
  (``daily_total_of`` names them): not all of Canton, and not our total, which is volume.json ``by_day``.
  In the file as published Temple's days are our own record of them (weekly/days.json) from its first, for DefiLlama's
  lack the markets Temple's report does not name (cSOL/SBC: 29 Dec 2026 read $17.06M there and $17.89M here); DefiLlama's
  stand apart under ``daily_outside``. In memory both programs keep DefiLlama's under ``daily`` (``published``, ``read``).
- ``hourly``: our own reading of each venue's figures (spot volume, pool liquidity, perps volume,
  open interest), one sample an hour, from the day this file started. Nobody else publishes these.
- ``market_days``: each day's volume per market where the venue's per-market figure is read and was
  until 30 Nov 2026 thrown away (the venue pages' Overview stacks its daily chart by market with it).
  Tradecraft: each pool's hourly history summed into the UTC day (``pool_days``, the same record as
  its daily total, so a day's pools add up to it; the first read fills the last week), and from
  26 Dec 2026 its V7 pools, which have no hourly history, by our reading (``record_v7_day``). Kora,
  Cantex and OneSwap (from 30 Dec 2026): our first reading after midnight UTC of each market's own rolling 24-hour figure, taken in
  the tick of the hourly sample (``record_market_readings``): Kora's and OneSwap's add up to the venue's reading of
  that day; Cantex's are its per-pool counters beside its own day record, so the page draws their
  shares. Temple's and Rocky's own per-market days are in weekly/days.json (weekly.fetch_days).

Capped: ``KEEP_DAILY_DAYS`` of daily points, ``KEEP_HOURLY_S`` of hourly ones and
``KEEP_MARKET_DAYS`` of market days.
"""

from __future__ import annotations

import logging
from datetime import datetime

log = logging.getLogger("venues.history")

KEEP_DAILY_DAYS = 365
KEEP_HOURLY_S = 90 * 86400
KEEP_MARKET_DAYS = 120  # one value per market and day: Tradecraft alone has ~50 pools
# our first hourly reading within this of 00:00 UTC stands for the day that closed
# (volume_ledger.READING_WINDOW_S, restated: the ledger imports nothing of ours and this stays so)
READING_WINDOW_S = 3600
HOURLY_STEP_S = 3300  # a tick every five minutes: one sample per hour, give or take a tick
FIGURES = ("spot_volume", "tvl", "perp_volume", "open_interest")
# hourly samples known to be wrong, (venue, figure, from, to) in unix time: a gap, never a figure. Rocky's
# candles counted no trade from 25 Dec 2026 17:00 UTC while its trades went on, so our sum of its last 24
# hours lost an hour of volume every hour, down to $0.00 on 26 Dec 19:42 (RockyAdapter.uncounted). To 27 Dec
# 20:00 UTC: the hour from 26 Dec 20:00 was not counted either and is in every 24-hour sum until then
# 20:00 on its candles gave no volume at all, and from 29 Dec 07:11 UTC, a day after the last trade in its
# list, which had stopped too (repairs.py), that read as $0.00
MISREAD = (("rocky", "spot_volume", 1798218000, 1798401600), ("rocky", "spot_volume", 1798401600, 1798560900))
# DefiLlama protocol name -> our venue slug (venue_pages.LLAMA_NAMES, by row id)
LLAMA_SLUG = {"Temple": "temple", "Cantex": "cantex", "Rocky Exchange Spot": "rocky", "Pool Party": "pool-party"}
SOURCES = {"defillama": "DefiLlama's Canton DEX list", "tradecraft": "Tradecraft's own volume history"}
V7_TAG = " V7"  # ends the name of a Tradecraft V7 pool in ``market_days``, as in lp.json


ABOUT = {
    "daily": "One UTC day's volume per point, in dollars; source says whose record: tradecraft and temple are the venue's own "
             "(temple from own_since; its days before that are DefiLlama's), defillama is DefiLlama's Canton DEX list",
    "daily_outside": "DefiLlama's own daily figures of a venue whose days in daily are our record of the venue's; its running "
                     "day is a rolling 24-hour figure",
    "daily_total": "The sum of the protocols on DefiLlama's Canton DEX list that day ({of}), by DefiLlama's figures: it leaves out "
                   "every other venue and is not all of Canton. The sum of the venues we read, by day, is volume.json by_day",
}


def read(doc: dict) -> dict:
    """venue_history.json as the programs use it: DefiLlama's record of a venue under ``daily``, as it was before 31 Dec 2026."""
    out = {k: v for k, v in doc.items() if k not in ("daily_outside", "about")}
    if doc.get("daily_outside"):
        out["daily"] = {**(doc.get("daily") or {}), **doc["daily_outside"]}
    return out


def published(state: dict, days: dict | None) -> dict:
    """The file: ``read``'s inverse, with Temple's days from our own record of them (``days``, weekly/days.json). A day of
    ours that is missing is left out, never filled with DefiLlama's, which is short by the markets it lacks."""
    daily, outside = dict(state.get("daily") or {}), {}
    own = {int(t): rec for t, rec in ((days or {}).get("temple") or {}).items() if rec.get("usd")}
    if own:
        first, theirs = min(own), daily.get("temple") or {}
        before = [[int(t), v] for t, v in theirs.get("points") or [] if int(t) < first]
        daily["temple"] = {"source": "temple", "t": max(int(rec.get("t") or 0) for rec in own.values()), "own_since": first,
                           "points": before + [[t, round(float(own[t]["usd"]), 2)] for t in sorted(own)]}
        if theirs:
            outside["temple"] = theirs
    of = ", ".join(state.get("daily_total_of") or []) or "Temple, Cantex, Tradecraft, Rocky's spot and Pool Party"
    return {**state, "daily": daily, **({"daily_outside": outside} if outside else {}),
            "about": {k: v.format(of=of) for k, v in ABOUT.items() if k in state or k == "daily_outside" and outside}}


def llama_daily(dex: dict, now: int) -> tuple[dict[str, list], list]:
    """(per-venue daily volume, Canton daily total) from DefiLlama's dex overview response."""
    cut = now - KEEP_DAILY_DAYS * 86400
    per: dict[str, list] = {}
    total = []
    for t, by in dex.get("totalDataChartBreakdown") or []:
        if t < cut or not isinstance(by, dict):
            continue
        s = 0.0
        for name, v in by.items():
            s += v or 0
            slug = LLAMA_SLUG.get(name)
            if slug:
                per.setdefault(slug, []).append([int(t), round(float(v or 0), 2)])
        total.append([int(t), round(s, 2)])
    return per, total


def llama_names(dex: dict) -> list[str]:
    """The protocols ``llama_daily``'s total is the sum of."""
    return sorted({name for _, by in dex.get("totalDataChartBreakdown") or [] if isinstance(by, dict) for name in by})


def _ts(x) -> int:
    if isinstance(x, datetime):
        return int(x.timestamp())
    if isinstance(x, str):
        return int(datetime.fromisoformat(x.replace("Z", "+00:00")).timestamp())
    return int(x)


class Days(list):
    """``hourly_to_days``'s points, with ``cover``: per day, how many pool-hours carried a figure."""

    cover: dict[int, int]


def hourly_to_days(histories: list[list]) -> Days:
    """Sum hourly volume series (one per pool) into complete UTC days: a day is kept only when all 24
    of its hours are present, so the first and the running day never show as a dip. ``cover`` counts
    each day's pool-hours with a figure, so a later read with fewer pools or a null hour is told
    apart from a fuller one (``set_daily``)."""
    hours: dict[int, float] = {}
    cover: dict[int, int] = {}
    for h in histories:
        for ts, v in h:
            t = _ts(ts)
            hours[t] = hours.get(t, 0.0) + float(v or 0)
            if v is not None:
                cover[t - t % 86400] = cover.get(t - t % 86400, 0) + 1
    days: dict[int, list] = {}
    for t, v in hours.items():
        d = days.setdefault(t - t % 86400, [0.0, set()])
        d[0] += v
        d[1].add(t % 86400 // 3600)
    out = Days([d, round(v, 2)] for d, (v, hrs) in sorted(days.items()) if len(hrs) == 24)
    out.cover = {d: cover.get(d, 0) for d, _ in out}
    return out


def merge_daily(old: list, new: list, now: int) -> list:
    """Old points kept, new ones win on the same day, capped to ``KEEP_DAILY_DAYS``."""
    by = {int(t): v for t, v in old or []}
    by.update({int(t): v for t, v in new})
    cut = now - KEEP_DAILY_DAYS * 86400
    return [[t, by[t]] for t in sorted(by) if t >= cut]


def set_daily(state: dict, slug: str, source: str, points: list, now: int) -> None:
    """Merge a fresh read of a venue's daily record. ``t`` is when it was read: the weekly card
    (weekly.py) counts a day only from a read made after that day ended, since an outside record
    shows the running day as a partial figure until it closes.

    Points with ``cover`` (``hourly_to_days``) keep it beside the series. 30 Nov 2026: a Tradecraft
    read that returned fewer pools, or a null hour, rewrote a good closed day lower, and the volume
    ledger counts that day as Tradecraft's own; a day already read with more pool-hours is not
    replaced by a smaller figure from a read with fewer."""
    prev = (state.setdefault("daily", {}).get(slug) or {})
    same = prev.get("source") == source
    keep = prev.get("points") if same else []
    old_cover = {int(t): n for t, n in (prev.get("cover") or {}).items()} if same else {}
    cover = getattr(points, "cover", None)
    entry: dict = {"source": source, "t": int(now)}
    if cover is not None:
        old = {int(t): v for t, v in keep or []}
        kept_new = []
        for t, v in points:
            t = int(t)
            if t in old and v < old[t] and cover.get(t, 0) < old_cover.get(t, 0):
                log.warning("%s %s: kept %s from %d pool-hours over %s from %d", slug, t, old[t],
                            old_cover[t], v, cover.get(t, 0))
                continue
            kept_new.append([t, v])
            old_cover[t] = cover.get(t, 0)
        points = kept_new
    entry["points"] = merge_daily(keep, points, now)
    if old_cover:
        days = {t for t, _ in entry["points"]}
        entry["cover"] = {str(t): n for t, n in sorted(old_cover.items()) if t in days}
    state["daily"][slug] = entry


def pool_days(histories: list[list], names: list[str], days: list) -> dict[int, dict[str, float]]:
    """Each pool's volume in each of ``days`` (``hourly_to_days``'s complete UTC days, so the pools of a
    day add up to its total), from the same hourly series, by pool name. A pool with no volume that day
    is left out (it counts as 0)."""
    keep = {int(d) for d, _ in days}
    out: dict[int, dict[str, float]] = {}
    for name, h in zip(names, histories, strict=False):
        for ts, v in h or []:
            t = _ts(ts)
            d = t - t % 86400
            if d in keep and v:
                row = out.setdefault(d, {})
                row[name] = row.get(name, 0.0) + float(v)
    return out


def set_market_days(state: dict, slug: str, source: str, days: dict, now: int) -> None:
    """Merge per-market day figures (``days``: {day start: {market: dollars}}) into ``market_days``.
    A later read wins market by market; a market a later read lacks keeps its figure (one pool that did
    not answer does not erase its day). A change of ``source`` starts the record again."""
    entry = state.setdefault("market_days", {}).setdefault(slug, {})
    if entry.get("source") not in (None, source):
        entry.clear()
    have = entry.get("days") or {}
    for t, mk in days.items():
        row = dict(have.get(str(int(t))) or {})
        row.update({k: round(float(v), 2) for k, v in (mk or {}).items() if v is not None and float(v) > 0})
        if row:
            have[str(int(t))] = row
    cut = now - KEEP_MARKET_DAYS * 86400
    entry["days"] = {k: have[k] for k in sorted(have, key=int) if int(k) >= cut}
    entry["source"], entry["t"] = source, int(now)


def record_market_readings(state: dict, now: int, markets: dict[str, dict]) -> list[str]:
    """Our first reading after midnight UTC of each venue's own 24-hour figure per market, kept for the
    day that closed, as volume_ledger.readings keeps the venue's total: call it in the tick that took the
    hourly sample, so a venue whose total is the sum of its markets (Kora) adds up to that day's reading.
    Returns the venues recorded."""
    if now % 86400 >= READING_WINDOW_S:
        return []
    day = now - now % 86400 - 86400
    done = []
    for slug, mk in markets.items():
        vals = {k: v for k, v in (mk or {}).items() if v is not None and float(v) > 0}
        entry = (state.get("market_days") or {}).get(slug) or {}
        if not vals or str(day) in (entry.get("days") or {}):
            continue
        set_market_days(state, slug, "venue_24h", {day: vals}, now)
        done.append(slug)
    return done


def record_v7_day(state: dict, now: int, pools: dict[str, float]) -> bool:
    """Tradecraft's V7 pools for the day that closed: our first reading after midnight UTC of each pool's own
    24-hour figure (it publishes no hourly history for them, 26 Dec 2026), beside the V4 pools' hours of that day in
    ``market_days``; ``with_v7`` adds it to the day's total. A day already read is left as it is."""
    if now % 86400 >= READING_WINDOW_S:
        return False
    day = now - now % 86400 - 86400
    vals = {k: v for k, v in pools.items() if v > 0}
    if not vals or _v7_usd(state, day):
        return False
    set_market_days(state, "tradecraft", "tradecraft", {day: vals}, now)
    row = next((p for p in ((state.get("daily") or {}).get("tradecraft") or {}).get("points") or [] if int(p[0]) == day), None)
    if row is not None:  # the day's V4 hours were summed before this reading: its total takes the V7 pools now
        row[1] = round(row[1] + _v7_usd(state, day), 2)
    return True


def _v7_usd(state: dict, day: int) -> float:
    days = ((state.get("market_days") or {}).get("tradecraft") or {}).get("days") or {}
    return sum(v for k, v in (days.get(str(int(day))) or {}).items() if k.endswith(V7_TAG))


def with_v7(state: dict, days: Days) -> Days:
    """Tradecraft's V4 days (``hourly_to_days``) with each day's V7 volume added, where it was read."""
    out = Days([t, round(v + _v7_usd(state, t), 2)] for t, v in days)
    out.cover = days.cover
    return out


def drop_misread(state: dict) -> int:
    """Blank the hourly samples of ``MISREAD`` in ``state``. Returns how many held a figure."""
    h = state.get("hourly") or {}
    n = 0
    for slug, figure, start, end in MISREAD:
        col = ((h.get("venues") or {}).get(slug) or {}).get(figure) or []
        for i, t in enumerate((h.get("t") or [])[:len(col)]):
            if start <= t < end and col[i] is not None:
                col[i] = None
                n += 1
    return n


def total_change(state: dict, now: int, figure: str = "spot_volume") -> float | None:
    """The change in our own Canton total of ``figure`` over a day: the latest hourly sample against
    the one a day before it. None without a sample in the last two hours, without one within an hour
    of a day earlier, or when the two samples do not cover the same venues."""
    h = state.get("hourly") or {}
    ts = h.get("t") or []
    if not ts or now - ts[-1] > 7200:
        return None
    j = min(range(len(ts)), key=lambda k: abs(ts[k] - (ts[-1] - 86400)))
    if abs(ts[j] - (ts[-1] - 86400)) > 3600:
        return None
    cols = [c[figure] for c in (h.get("venues") or {}).values() if figure in c]
    then, latest = [c[j] for c in cols], [c[-1] for c in cols]
    if [x is None for x in then] != [x is None for x in latest]:
        return None
    base = sum(x for x in then if x is not None)
    return sum(x for x in latest if x is not None) / base - 1 if base > 0 else None


def last_value(state: dict, slug: str | None, figure: str) -> tuple[float, int] | None:
    """The newest hourly reading of a venue's figure and its time, or None when we hold none."""
    h = (state or {}).get("hourly") or {}
    col = ((h.get("venues") or {}).get(slug) or {}).get(figure) or []
    return next(((v, int(t)) for t, v in zip(reversed(h.get("t") or []), reversed(col)) if v is not None), None)


def record_hourly(state: dict, now: int, facts: dict[str, dict]) -> bool:
    """One sample of every venue's figures, at most once an hour. True when one was taken."""
    h = state.setdefault("hourly", {"t": [], "venues": {}})
    if h["t"] and now - h["t"][-1] < HOURLY_STEP_S:
        return False
    h["t"].append(int(now))
    n = len(h["t"])
    for slug, f in facts.items():
        cols = h["venues"].setdefault(slug, {})
        for k in FIGURES:
            if f.get(k) is None and k not in cols:
                continue
            cols.setdefault(k, [None] * (n - 1)).append(None if f.get(k) is None else round(float(f[k]), 2))
    for cols in h["venues"].values():  # a venue missing this hour gets a gap, not a shifted series
        for col in cols.values():
            col.extend([None] * (n - len(col)))
    cut = next((i for i, t in enumerate(h["t"]) if t >= now - KEEP_HOURLY_S), 0)
    if cut:
        h["t"] = h["t"][cut:]
        for cols in h["venues"].values():
            for k in cols:
                cols[k] = cols[k][cut:]
    state["t"] = int(now)
    return True
