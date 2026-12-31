"""Canton trading this week: one share card and page for the last seven finished UTC days.

    python weekly.py --api /var/www/canton-venues/api/v1 --out /var/www/canton-venues

Writes ``<out>/weekly/index.html`` (the latest week), ``<out>/weekly/<last day>/`` (a permalink per
period, so a post keeps its preview after the next week replaces the latest one), each with a
1200x630 ``card.png``, and ``<out>/api/v1/weekly.json`` with every number on them. A timer runs it
after midnight UTC (deploy/canton-venues-weekly.timer); no model is involved anywhere.

Each venue's volume for each UTC day comes from the first of these that has it:

1. The venue's own record of that exact day, read here and kept in ``weekly/days.json``:
   Temple ``/api/exchange/settled_volume`` (USD, one call per day: it refuses windows over 24 h) and, for the
   markets that report leaves out, ``/api/exchange/historical_trades`` (settled trades, added up),
   Cantex ``/v1/public/volume`` (CC, converted at the mean of our own CC price readings that day,
   ``history.json``, when they cover at least ``MIN_PRICE_HOURS`` of its hours), and Tradecraft's
   hourly ``/volume_history``, summed into complete UTC days by the collector (venue_history.py).
2. Our own reading: Rocky spot and Pool Party publish only a rolling 24-hour volume; the
   collector's first hourly reading after midnight UTC (within ``volume_ledger.READING_WINDOW_S``) stands for
   the day that just closed. Recorded from 7 Oct 2026. Kora and Edel are read this way too, and a day
   that reading missed or fell short of is the venue's own daily candles (``repair_days``): on 14 Dec
   2026 Kora closed six markets at noon, its counter forgot their morning ($0.16M for a $2.2M day) and
   the whole week went out without Kora.
3. DefiLlama's Canton DEX record, per protocol per UTC day (``totalDataChartBreakdown``), only
   when neither of the above exists and only from a read made after the day closed (its running
   day is partial). Its point at time T covers [T, T + 1 day): checked 2026-10-07, its Temple point
   for 6 Oct ($36,118,149) is Temple's own figure for that day ($36,117,825). Credited on the page's
   notes, never on the card.

- The big number: the sum over the period for the venues with a figure on all seven days. A venue
  missing a day is left out and named on the page with what its other days add up to, never estimated.
  A zero counts as missing unless the venue's own record says it and its pools did not move that whole
  day (``stood_still``: Cantex on 24 Dec 2026), and
  so does our reading when it is under a tenth of the venue's neighbouring days (a broken counter).
  A run before the collector's first hourly sample after midnight publishes nothing while a venue we
  read hourly lacks only that last day: the next run counts it.
- Week on week: the same venues over the seven days before, only when each has all seven.
- Share by venue: each counted venue's seven-day sum over the total.
- Scope: "Canton DEX spot volume" only when every protocol on DefiLlama's Canton DEX list, on every
  day of the period, is a venue we count (its per-protocol figures add up to its Canton total, so
  none is missing); otherwise "Spot volume, Canton venues we read".

Left out because the data does not exist for a week: best execution (we keep a snapshot, not a
week of quotes), new markets listed (no market list from a week ago), and perps (not spot).

Before anything is overwritten the period's total goes through the publish guard
(publish_guard.py, state in ``weekly/published.json``): an implausible jump or stale data keeps the
last good card and page up.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import re
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import gaps
import guards
import venue_history
import volume_ledger
from crosscheck import CANTEX, TEMPLE, http_get, temple_beyond
from publish_guard import PublishGuard
from venue_pages import (SITE, THEMES, UP, VENUES, X_ICON, _fit, _font, _hex, _mix, _shell, _write,
                         draw_logo, e, money, stamp)

log = logging.getLogger("venues.weekly")

DAY = 86400
DAYS = 7
SLUG = "weekly"  # the guard's key
# DefiLlama's Canton total and its per-protocol figures we keep must agree to this, per day, for the
# card to say "Canton": rounding to cents in venue_history leaves a few cents of difference.
TOTAL_TOLERANCE_USD = 1.0
EARLIER_SHOWN = 12
# a venue's own day record: read once the day has been closed this long, and read again on later
# runs until a read lands this long after the close (late settlement), then kept as final
SETTLE_S = 600
FINAL_AFTER_S = 6 * 3600
# Temple's day grows after it closed when settlement is late: 6 Dec 2026 read $11.11M six hours after its
# close and $11.45M on 29 Dec, the day Temple's status page reported delays again
FINAL_AFTER = {"temple": 72 * 3600}
BACKFILL_DAYS = 2 * DAYS  # this period and the one before, for week on week
MIN_PRICE_HOURS = 22      # our CC price readings must cover this many of a day's hours to convert it
# our reading of a venue's 24-hour counter under this share of its neighbouring days is no figure
# (``implausible_readings``): a real quiet day on a venue we count is not a tenth of its week
READING_FLOOR = 0.1
# our venue slug -> its name in DefiLlama's Canton DEX list (venue_pages.LLAMA_NAMES, by slug)
LLAMA_SLUG = {"temple": "Temple", "cantex": "Cantex", "rocky": "Rocky Exchange Spot", "pool-party": "Pool Party"}
# where a day's figure came from, as the page says it
SOURCE = {"temple": "Temple's own settled volume", "cantex": "Cantex's own volume in CC, at our CC price that day",
          "rocky": "Rocky's own daily candles, every market",
          "tradecraft": "Tradecraft's own volume history",
          "kora": "Kora's own daily candles at each day's average price",
          "edel": "Edel's own daily candles at each day's average price", "reading": "our reading of its 24-hour volume "
          "just after midnight UTC", "defillama": "an outside daily record of the closed day (small print)"}
OWN_DAY = {"temple", "cantex", "rocky"}  # venues whose own API answers for an exact past day
KORA = "https://spot.api.prod.kora.so/public/v1"
EDEL = "https://mainnet.edel-api.xyz/v2/spot"
CANDLE_DOLLARS = ("USDCX", "USDC", "TRUSD")  # quotes counted at $1
# our midnight reading stands unless the venue's own candles show this much more for the day: on 36 of the
# 43 venue days read from 29 Nov to 28 Dec 2026 the two were within 3%, and within 8% on all but the two
# days the reading fell short of (Kora 14 Dec, Edel 18 Dec)
READING_SHORT = 0.10
STILL_MIN_READINGS = 200  # of a day's 288 five-minute readings, to say a venue's pools never moved
# Rocky's daily candles are its day record from 20 Oct 2026: they matched the outside record to 0.01%
# on most days from 30 Sep, but for 16-19 Oct (its API answered nobody from 18 Oct 01:53 to 20 Oct 04:29
# UTC) they read $2.2M-$13.9M against $0.7M-$4.3M from its own 24h counter, its two CBTC books showing
# the same volume to within $1K. From 2026-10-28 its 24h counter is the broken one ($740 against $766K).
ROCKY = "https://api.rocky.exchange/api/v3"
ROCKY_DAY_FROM = 1792454400  # 2026-10-20 00:00 UTC
# books Rocky no longer lists whose candles still answer (USDC.B left its market list 26 Oct ~08:44 UTC)
ROCKY_PAST = ("CBTC-USDCB", "CETH-USDCB", "CETH-CBTC")
ROCKY_DOLLARS = ("USDCX", "USDM1", "USDCB")  # quotes counted at $1, as every outside record does


# === the venues' own day records =============================================

def _iso(t: int) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get_twice(get, url: str, params: dict):
    try:
        return get(url, params)
    except Exception:  # noqa: BLE001 - Temple answers a 502 now and then; one retry
        return get(url, params)


COUNT_KEYS = ("trades", "market_trades")  # kept off the web root (``fetch_days`` ``counts``)


def own_day(get, slug: str, t: int) -> dict:
    """One venue's own figure for the UTC day starting at ``t``: the window DefiLlama's adapters ask
    for too, day start + 1 s to day end. With its trade count (None when the venue gives none) and,
    for Temple, each market's dollar volume and trade count (``markets`` always there: it says the
    record was asked for them), for the volume ledger (volume_ledger.py). ``beyond`` names the markets
    added to Temple's report from its own trade list (``crosscheck.temple_beyond``)."""
    params = {"start_time": _iso(t + 1), "end_time": _iso(t + DAY)}
    if slug == "temple":
        raw = _get_twice(get, TEMPLE, params)
        n = raw.get("trade_count")
        rows = [x for x in raw.get("markets") or [] if x.get("symbol") and x.get("quote_volume") is not None]
        more = temple_beyond(lambda url, q: _get_twice(get, url, q), t, raw)
        return {"usd": float(raw["total_volume_usd"]) + sum(v for v, _ in more.values()),
                "trades": None if n is None else int(n) + sum(k for _, k in more.values()),
                "markets": {**{x["symbol"]: float(x["quote_volume"]) for x in rows}, **{s: v for s, (v, _) in more.items()}},
                "market_trades": {**{x["symbol"]: int(x.get("trade_count") or 0) for x in rows},
                                  **{s: k for s, (_, k) in more.items()}}, "beyond": sorted(more)}
    if slug == "rocky":
        return rocky_day(get, t)
    raw = _get_twice(get, CANTEX, params)["data"]
    n = raw.get("swap_count")
    return {"cc": float(raw["volume_cc"]), "trades": None if n is None else int(float(n))}


def rocky_day(get, t: int) -> dict:
    """Rocky's day from its own 1d candle of every spot book it lists and the ones it delisted
    (``ROCKY_PAST``): dollar-quoted books at $1, a CBTC-quoted one at that day's CBTC-USDCX average.
    Any book that does not answer fails the day, which is read again on the next run, and so does a book
    whose price moved over the day with no trade counted: Rocky's candles of 26 Dec 2026 read 0 on every
    dollar book while they traded (RockyAdapter.uncounted)."""
    if t < ROCKY_DAY_FROM:
        raise ValueError("Rocky's candles are its record from 20 Oct 2026 only")
    listed = [s["symbol"] for s in (_get_twice(get, f"{ROCKY}/exchangeInfo", {}) or {}).get("symbols") or []]
    candles = {}
    for sym in dict.fromkeys(listed + list(ROCKY_PAST)):
        k = _get_twice(get, f"{ROCKY}/klines", {"symbol": sym, "interval": "1d", "startTime": t * 1000,
                                               "endTime": (t + DAY) * 1000 - 1, "limit": 1})
        if not isinstance(k, list):
            raise ValueError(f"{sym}: unexpected candles {str(k)[:80]}")
        if k and int(k[0][0]) // 1000 == t:
            candles[sym] = k[0]
    btc = candles.get("CBTC-USDCX")
    btc_usd = float(btc[7]) / float(btc[5]) if btc and float(btc[5]) else None
    usd, trades, markets = 0.0, 0, {}
    for sym, c in candles.items():
        quote = sym.rpartition("-")[2]
        rate = 1.0 if quote in ROCKY_DOLLARS else btc_usd if quote == "CBTC" else None
        if rate is None:
            if float(c[7]):
                raise ValueError(f"{sym}: no dollar value for its quote")
            continue
        if int(c[8]) == 0 and float(c[2]) != float(c[3]):
            raise ValueError(f"{sym}: its price moved and no trade was counted")
        markets[sym] = float(c[7]) * rate
        usd += markets[sym]
        trades += int(c[8])
    return {"usd": usd, "trades": trades, "markets": markets}


def cc_price_day(history: dict, t: int) -> float | None:
    """The mean of our own CC price readings in the UTC day from ``t``, when they cover enough of it."""
    ts, col = history.get("t") or [], (history.get("usd") or {}).get("CC") or []
    vals, hours = [], set()
    for x, p in zip(ts, col):
        if t <= x < t + DAY and p:
            vals.append(float(p))
            hours.add((x - t) // 3600)
    return sum(vals) / len(vals) if len(hours) >= MIN_PRICE_HOURS else None


def fetch_days(cache: dict, history: dict, now: int, get=http_get, counts: dict | None = None, doubted=()) -> dict:
    """Read every venue-own day record the period and the one before still lack, and the volume
    ledger's days (``volume_ledger.DAYS``) read before Temple's markets, those its report leaves out
    (30 Dec 2026) and the trade counts were kept. ``cache`` (weekly/days.json, under the web root) gets the volumes; ``counts`` (kept off
    the web root, None to drop them) gets the trade counts (``COUNT_KEYS``), given on request only.
    Each venue and day fails alone: a day that cannot be read is simply not there (and the card
    leaves it out). A re-read keeps a converted dollar figure: Cantex's needs our CC price readings
    of that day, which history.json keeps for a week only. A venue in ``doubted`` (its 24-hour volume cannot be right
    now, guards.py) is not asked: its days come from the same route, and are read once the doubt is over (31 Dec 2026)."""
    end = now - now % DAY
    for t in range(end - max(BACKFILL_DAYS, volume_ledger.DAYS) * DAY, end, DAY):
        if now < t + DAY + SETTLE_S:
            continue
        for slug in sorted(set(OWN_DAY) - set(doubted)):
            have = cache.setdefault(slug, {}).get(str(t))
            final = have is not None and have["t"] >= t + DAY + FINAL_AFTER.get(slug, FINAL_AFTER_S)
            lacks = ((slug == "temple" and "beyond" not in have) if have else True) or (
                counts is not None and str(t) not in counts.get(slug, {}))
            if final and not lacks:
                continue
            if have is None and t < end - BACKFILL_DAYS * DAY:
                continue  # the ledger fills in days the card read, it does not reach further back
            if slug == "rocky" and t < ROCKY_DAY_FROM:
                continue  # its candles are no record before then (ROCKY_DAY_FROM)
            try:
                rec = own_day(get, slug, t)
                if counts is not None:
                    counts.setdefault(slug, {})[str(t)] = {k: rec[k] for k in COUNT_KEYS if k in rec}
                kept = {k: have[k] for k in ("usd", "cc_usd") if final and k in have and slug == "cantex"}
                cache[slug][str(t)] = {**{k: v for k, v in rec.items() if k not in COUNT_KEYS}, **kept, "t": now}
            except Exception as exc:  # noqa: BLE001
                log.warning("weekly: %s %s: %s", slug, _iso(t)[:10], type(exc).__name__)
    for t, rec in (cache.get("cantex") or {}).items():
        if rec.get("usd") is None and rec.get("cc") is not None:
            price = cc_price_day(history, int(t))
            if price:
                rec.update(usd=rec["cc"] * price, cc_usd=price)
    return cache


# === days our reading missed ==================================================

def candle_days(get, slug: str, known: set[str], first: int, now: int) -> dict[int, dict[str, float]]:
    """Each closed UTC day's dollar volume by market from the venue's own daily candles, from ``first``:
    base volume at the day's average price (the mean of open, high, low and close). ``known``: markets the
    venue had on a day we read, asked for too, since it may have closed them. A market quoted in another
    token is priced by that token's own dollar market that day; a day where that is not there is left out."""
    if slug == "kora":
        listed = [m["symbol"] for m in _get_twice(get, f"{KORA}/markets", {})["markets"]]
    else:
        listed = [m["symbol"] for m in _get_twice(get, f"{EDEL}/markets", {})]
    if not listed:
        raise ValueError("no markets listed")
    series: dict[str, dict[int, tuple[float, float]]] = {}
    for sym in dict.fromkeys(listed + sorted(known)):
        try:
            if slug == "kora":
                raw = _get_twice(get, f"{KORA}/exchange/candlesticks/{sym}", {"interval": "1d", "startTime": _iso(first)})
                rows = [(int(datetime.fromisoformat(c["openTime"].replace("Z", "+00:00")).timestamp()),
                         c["o"], c["h"], c["l"], c["c"], c["v"]) for c in raw["candles"]]
            else:
                rows = [(int(c[0]) // 1000, *c[1:6])
                        for c in _get_twice(get, f"{EDEL}/markets/{quote(sym, safe='')}/candles", {"timeframe": "1d"})]
        except Exception:  # noqa: BLE001
            if sym in listed:
                raise
            continue  # closed, and its candles are gone: the days it traded on read short, not wrong
        series[sym] = {t: (sum(map(float, p)) / 4, float(v)) for t, *p, v in rows if first <= t and t + DAY <= now}
    parts = {sym: re.split(r"[-/]", sym) for sym in series}
    price: dict[tuple[str, int], float] = {}
    for sym, days in series.items():
        if parts[sym][-1].upper() in CANDLE_DOLLARS:
            for t, (p, v) in days.items():
                if v:
                    price[parts[sym][0], t] = p
    out: dict[int, dict[str, float]] = {}
    unpriced = set()
    for sym, days in series.items():
        q = parts[sym][-1]
        for t, (p, v) in days.items():
            rate = 1.0 if q.upper() in CANDLE_DOLLARS else price.get((q, t))
            if v and rate is None:
                unpriced.add(t)
            elif v:
                out.setdefault(t, {})[sym] = p * v * rate
    return {t: m for t, m in out.items() if t not in unpriced}


def stood_still(market: Path | None, slug: str, t: int) -> bool:
    """Whether every reserve of the venue's pools stayed the same through the UTC day from ``t``, by our
    five-minute archive: the proof that a day its own record gives as zero had no trade."""
    path = market and market / f"{_iso(t)[:10]}.jsonl.gz"
    if not path or not path.exists():
        return False
    first, n = None, 0
    with gzip.open(path, "rt") as f:
        for line in f:
            pools = json.loads(line).get("pools") or {}
            now = {k: (v[slug].get("cc_reserve"), v[slug].get("token_reserve")) for k, v in pools.items() if slug in v}
            if not now:
                continue
            first = first or now
            if now != first:
                return False
            n += 1
    return n >= STILL_MIN_READINGS


def repair_days(cache: dict, hist: dict, now: int, get=http_get, market: Path | None = None) -> dict:
    """The days our midnight reading of a venue's 24-hour counter missed or fell short of
    (``READING_SHORT``), from the venue's own daily candles, kept in ``cache`` as its day record; and
    whether a day Cantex's own record gives as zero was one without a trade (``still``). A venue that
    does not answer keeps the days it has."""
    end = now - now % DAY
    for slug in ("kora", "edel"):
        read = volume_ledger.readings(hist, slug)
        if not read:
            continue
        first = max(min(read), end - volume_ledger.DAYS * DAY)
        have = cache.setdefault(slug, {})
        known = {sym for d in (((hist.get("market_days") or {}).get(slug) or {}).get("days") or {}).values() for sym in d}
        known |= {sym for rec in have.values() for sym in rec.get("markets") or {}}
        try:
            days = candle_days(get, slug, known, first, now)
        except Exception as exc:  # noqa: BLE001
            log.warning("weekly: %s candles: %s", slug, type(exc).__name__)
            continue
        for t, markets in days.items():
            usd_day = sum(markets.values())
            if now < t + DAY + volume_ledger.READING_WINDOW_S:
                continue  # our reading of this day may still come
            if usd_day <= read.get(t, 0.0) * (1 + READING_SHORT) or usd_day <= (have.get(str(t)) or {}).get("usd", 0.0):
                continue
            log.info("weekly: %s %s: its candles give %.0f, our reading %s", slug, _iso(t)[:10], usd_day,
                     f"{read[t]:.0f}" if t in read else "is missing")
            have[str(t)] = {"usd": usd_day, "markets": markets, "t": now}
    for t, rec in (cache.get("cantex") or {}).items():
        if rec.get("cc") == 0 and not rec.get("still") and int(t) >= end - volume_ledger.DAYS * DAY and int(t) + DAY <= now:
            if stood_still(market, "cantex", int(t)):
                rec["still"] = True
    return cache


# === numbers ===============================================================

def period(now: int) -> tuple[int, int]:
    """(first day, end): the seven finished UTC days before the day ``now`` falls in."""
    end = now - now % DAY
    return end - DAYS * DAY, end


# weeks published with a figure that was wrong, and what was wrong: such a page is drawn again from the days we
# hold now, and says at the top what it said before (``correct``)
CORRECTED = {
    "2026-12-20": ("29 Dec 2026: this page first said $115.4M, with Temple at 90.2% of it. Kora had "
                   "been left out of the whole week because we missed its figure for one day; that day is now read "
                   "from Kora's own daily candles, and Kora is counted."),
}
# The other kept weeks that had left a venue out without a word (all 82 read again on 29 Dec 2026): what the page
# said (its total, Temple's share of it) and who was missing. The missed days of ``LEFT_OUT`` are held now, so those
# weeks count everybody; Kora's first six days with us and Rocky's week in October still have days we never held, and
# those pages now say so. The other October weeks stay as they were: they counted Rocky, by days we no longer hold.
LEFT_OUT = {
    "2026-12-13": ("$130.0M", "69.5%", "Tradecraft"), "2026-12-14": ("$110.4M", "91.2%", "Kora"),
    "2026-12-15": ("$110.0M", "90.5%", "Kora"), "2026-12-16": ("$112.5M", "90.4%", "Kora"),
    "2026-12-17": ("$113.7M", "90.1%", "Kora"), "2026-12-18": ("$114.2M", "90.0%", "Kora"),
    "2026-12-19": ("$115.6M", "90.0%", "Kora"), "2026-12-21": ("$141.3M", "71.7%", "Edel"),
    "2026-12-22": ("$152.6M", "65.7%", "Edel"), "2026-12-23": ("$160.6M", "61.3%", "Edel"),
    "2026-12-24": ("$165.9M", "60.0%", "Cantex", "Edel"), "2026-12-25": ("$171.3M", "58.9%", "Cantex", "Edel"),
    "2026-12-26": ("$183.2M", "56.1%", "Cantex"), "2026-12-27": ("$190.0M", "55.1%", "Cantex"),
}
NOT_SAID = {"2026-10-25": ("$168.5M", "94.6%", "Rocky"), "2026-11-23": ("$124.7M", "91.2%", "Kora"),
            "2026-11-24": ("$126.0M", "91.5%", "Kora"), "2026-11-25": ("$128.7M", "91.8%", "Kora"),
            "2026-11-26": ("$126.2M", "91.6%", "Kora"), "2026-11-27": ("$124.4M", "91.3%", "Kora"),
            "2026-11-28": ("$121.0M", "91.2%", "Kora")}
for _slug, (_total, _share, *_out) in LEFT_OUT.items():
    CORRECTED[_slug] = (f"29 Dec 2026: this page first said {_total}, with Temple at {_share} of it. {gaps.listed(_out)} "
                        f"had been left out because we missed a day of {'their' if len(_out) > 1 else 'its'} volume; we "
                        f"hold those days now, and {gaps.listed(_out)} {'are' if len(_out) > 1 else 'is'} counted.")
for _slug, (_total, _share, _out) in NOT_SAID.items():
    CORRECTED[_slug] = (f"29 Dec 2026: this page first said {_total}, with Temple at {_share} of it, and did not say that "
                        f"{_out} was not counted: we hold {_out}'s volume for only some of these seven days.")
# Temple's cSOL/SBC market opened on 8 Dec 2026 and is in no volume report of Temple's (``crosscheck.temple_beyond``):
# every week that holds a day of it was short of it until 30 Dec. What the page first said, where no other correction does.
CSOL_LEFT_OUT = {
    "2026-12-08": ("$143.7M", "68.3%"), "2026-12-09": ("$139.9M", "67.0%"), "2026-12-10": ("$135.3M", "66.6%"),
    "2026-12-11": ("$131.0M", "67.3%"), "2026-12-12": ("$128.6M", "67.9%"), "2026-12-28": ("$201.0M", "54.0%"),
}
for _slug, (_total, _share) in CSOL_LEFT_OUT.items():
    CORRECTED[_slug] = (f"30 Dec 2026: this page first said {_total}, with Temple at {_share} of it. Temple's cSOL/SBC market, "
                        "open since 8 Dec, had been left out: Temple's own volume report does not name it. It is counted "
                        "now, from Temple's list of trades, and Temple's other markets are read again.")
for _slug in ("2026-12-20", *LEFT_OUT):
    CORRECTED[_slug] += (" 30 Dec 2026: Temple's cSOL/SBC market, which Temple's own volume report does not name, is "
                         "counted too.")


def _date(t: int, year: bool = True) -> str:
    d = datetime.fromtimestamp(t, UTC)
    return f"{d.day} {d:%b %Y}" if year else f"{d.day} {d:%b}"


def date_range(start: int, end: int) -> str:
    """"30 Sep to 6 Oct 2026", "1 to 7 Oct 2026": the first and the last day counted."""
    a, b = datetime.fromtimestamp(start, UTC), datetime.fromtimestamp(end - DAY, UTC)
    if a.year != b.year:
        return f"{_date(start)} to {_date(end - DAY)}"
    if a.month != b.month:
        return f"{_date(start, False)} to {_date(end - DAY)}"
    return f"{a.day} to {_date(end - DAY)}"


def _days_text(ts: list[int]) -> str:
    return ", ".join(_date(t, False) for t in ts)


def final_after(source: str) -> int:
    """How long after a day closes a read of this daily record holds that day's final figure.
    DefiLlama's point for the running day is a rolling 24-hour figure, not the day so far (its 7 Oct
    point at 21:00 UTC, $34.86M, was its 24 h total; Temple's own 00:00 to 21:00 was $31.31M), so
    just after midnight its point for the day that closed may still be a pre-midnight reading: it
    counts only from a read ``FINAL_AFTER_S`` after the close. Tradecraft's own hourly history is
    final once read after the close (its last hour may be partial before)."""
    return FINAL_AFTER_S if source == "defillama" else 0


def day_figures(hist: dict, days_cache: dict, slug: str) -> tuple[dict[int, tuple[float, str]], set[int]]:
    """(every day we have a final figure for, with where it came from, best source first; the days
    whose only figure is not final yet). The order is the docstring's: the venue's own day record
    (weekly/days.json, or Tradecraft's own hourly history summed into the day), then our reading,
    then the outside record. 30 Nov 2026: our reading used to overwrite Tradecraft's own day, so the
    card and volume.json (volume_ledger.py) disagreed for the same day. A reading far under the
    venue's neighbouring days (``implausible_readings``) is no figure: the day is missing."""
    own: dict[int, tuple[float, str]] = {}
    outside: dict[int, tuple[float, str]] = {}
    early: set[int] = set()
    series = (hist.get("daily") or {}).get(slug) or {}
    read = series.get("t") or 0
    source = series.get("source") or "defillama"
    points = {int(t): v for t, v in series.get("points") or []}
    for t, v in points.items():
        # an outside record that stopped reading a venue repeats its last day: DefiLlama gave Rocky
        # $690,821 for both 18 and 19 Oct 2026, while Rocky's API answered nobody, so a day equal to
        # the one before to the cent is no figure (the venue is then left out, never filled in)
        if source == "defillama" and v and round(v, 2) == round(points.get(t - DAY) or 0, 2):
            continue
        if source == "defillama" and volume_ledger.outside_broken(slug, t):
            continue
        if v and v > 0:
            if read >= int(t) + DAY + final_after(source):
                (outside if source == "defillama" else own)[int(t)] = (float(v), source)
            else:
                early.add(int(t))
    for t, rec in (days_cache.get(slug) or {}).items():
        if rec.get("usd") and rec["usd"] > 0:
            own[int(t)] = (float(rec["usd"]), slug)
        elif rec.get("still"):
            own[int(t)] = (0.0, slug)  # a day without a trade, not a day without a record
    reading = {t: (v, "reading") for t, v in volume_ledger.readings(hist, slug).items()}
    bad = implausible_readings(reading, own, outside)
    out = {**outside, **reading, **own}
    for t in bad:
        log.warning("weekly: %s %s: our reading %.0f is far under its other days, the day is missing",
                    slug, _iso(t)[:10], reading[t][0])
        if t not in own:
            out.pop(t, None)
    return out, early - set(out) - bad


def implausible_readings(reading: dict, own: dict, outside: dict) -> set[int]:
    """The days whose reading is under ``READING_FLOOR`` of the median of the venue's figures within
    three days either side (any record). 30 Nov 2026: a reading is a venue's live 24-hour counter, and
    Rocky's broke on 28 Oct ($740 for a $1.45M day, 0 today); it fills a day whose candle read failed.
    A zero is no reading already (volume_ledger.readings)."""
    best = {**outside, **reading, **own}
    bad = set()
    for t, (v, _) in reading.items():
        if t in own:
            continue
        near = [best[t + k * DAY][0] for k in (-3, -2, -1, 1, 2, 3) if t + k * DAY in best]
        if near and v < READING_FLOOR * statistics.median(near):
            bad.add(t)
    return bad


def week(hist: dict, now: int, days_cache: dict | None = None) -> dict | None:
    """The period's figures, or None when no venue has a figure for every day."""
    start, end = period(now)
    days = [start + n * DAY for n in range(DAYS)]
    before = [t - DAYS * DAY for t in days]
    # a venue whose only record is our midnight reading of its 24-hour counter (Kora) counts too
    known = set((hist.get("daily") or {})) | set(days_cache or {}) | {
        v["slug"] for v in VENUES if volume_ledger.first_read(hist, v["slug"]) is not None}  # from the first hour it is read, before
    # any day of it has closed (OneSwap, Supanova and Cardiv were in no week and named in none on 30 Dec 2026)
    # 30 Nov 2026: the 00:20 run can come before the collector's first hourly sample after midnight, and
    # a venue counted from our reading (Kora) then lacked its last day and went out as "Not counted" on
    # a card the 06:20 run only replaces if it runs. While that sample can still come, the card waits.
    window = volume_ledger.READING_WINDOW_S
    reading_due = now < end + window and not any(
        end <= x < end + window for x in (hist.get("hourly") or {}).get("t") or [])
    venues, left_out, pending, joined = [], [], [], []
    for v in VENUES:
        if v["slug"] not in known:
            continue
        figs, early = day_figures(hist, days_cache or {}, v["slug"])
        missing = [t for t in days if t not in figs]
        if missing and set(missing) <= early:  # only not final yet: the card waits for it
            pending.append({"slug": v["slug"], "name": v["name"], "days": missing})
            continue
        # a venue we read every hour (a reading on another day of the period) whose last day's reading
        # is not taken yet
        if missing == [days[-1]] and reading_due and set(volume_ledger.readings(hist, v["slug"])) & set(days):
            pending.append({"slug": v["slug"], "name": v["name"], "days": missing})
            continue
        since = min([*figs, *([x - x % DAY] if (x := volume_ledger.first_read(hist, v["slug"])) else [])], default=None)
        if missing:
            new = since is not None and since > start  # a venue we have just begun to read, not one that missed days
            left_out.append({"slug": v["slug"], "name": v["name"], "why": f"our record of its volume starts on {_date(since, False)}, so it has no full week yet"
                             if new else f"no daily figure for {_days_text(missing)}", **({"since": _iso(since)[:10]} if new else {}),
                             "known_days": DAYS - len(missing),
                             "known_usd": round(sum(figs[t][0] for t in days if t in figs), 2)})
            continue
        prev = [figs.get(t) for t in before]
        if since > before[0]:  # its first full week: the week before was without it, by our reading and not by its trading
            joined.append(v["slug"])
        venues.append({"slug": v["slug"], "name": v["name"],
                       "daily": [figs[t][0] for t in days], "src": [figs[t][1] for t in days],
                       "total": sum(figs[t][0] for t in days), "still": [t for t in days if figs[t][0] == 0],
                       "prev": sum(p[0] for p in prev) if all(prev) else None})
    if not venues:
        return None
    total = sum(v["total"] for v in venues)
    by_day = [sum(v["daily"][n] for v in venues) for n in range(DAYS)]
    for v in venues:
        v["share"] = v["total"] / total
    venues.sort(key=lambda v: -v["total"])
    prev_total = sum(v["prev"] for v in venues) if all(v["prev"] is not None for v in venues) else None
    return {"start": start, "end": end, "slug": datetime.fromtimestamp(end - DAY, UTC).strftime("%Y-%m-%d"),
            "range": date_range(start, end), "days": days, "by_day": by_day, "total": total,
            "prev_total": prev_total, "change": total / prev_total - 1 if prev_total else None,
            "venues": venues, "left_out": left_out, "pending": pending, "joined": [v for v in venues if v["slug"] in joined and len(joined) < len(venues)],
            "scope": "canton" if on_canton(hist, days, {v["slug"] for v in venues}) else "read",
            "sources": sorted({s for v in venues for s in v["src"]})}


def on_canton(hist: dict, days: list[int], counted: set[str]) -> bool:
    """True when, on every day, DefiLlama's Canton DEX total is made of protocols we know (its
    per-protocol figures we keep add up to it) and every one of them with volume is a venue we count."""
    total = {int(t): float(x) for t, x in hist.get("daily_total") or []}
    per = {slug: {int(t): float(x) for t, x in ((hist.get("daily") or {}).get(slug) or {}).get("points") or []}
           for slug in LLAMA_SLUG if ((hist.get("daily") or {}).get(slug) or {}).get("source") == "defillama"}
    for t in days:
        if t not in total:
            return False
        listed = {s: p[t] for s, p in per.items() if p.get(t)}
        if abs(sum(listed.values()) - total[t]) > TOTAL_TOLERANCE_USD or not set(listed) <= counted:
            return False
    return True


def label(w: dict) -> str:
    return "Canton DEX spot volume" if w["scope"] == "canton" else "Spot volume, Canton venues we read"


def pct(x: float) -> str:
    return "<0.1%" if x < 0.0005 else f"{x * 100:.1f}%"


def shares(w: dict) -> list[str]:
    """Each venue's share in tenths of a percent, rounded by largest remainder so the shown shares
    add up to 100.0%; a share that rounds to nothing shows as "<0.1%"."""
    raw = [v["share"] * 1000 for v in w["venues"]]
    units = [int(x) for x in raw]
    for i in sorted(range(len(raw)), key=lambda i: -(raw[i] - units[i]))[:1000 - sum(units)]:
        units[i] += 1
    return ["<0.1%" if u == 0 else f"{u / 10:.1f}%" for u in units]


def usd(v: float) -> str:
    """Money with one decimal kept in millions, so a column of days reads alike: $28.0M, $45.7M."""
    return f"${v / 1e6:.1f}M" if abs(v) >= 999_950 else money(v)


def known_text(x: dict) -> str:
    """What a venue left out for a missing day did on the others: "$19.9M on 6 of 7 days"."""
    return f"{usd(x['known_usd'])} on {x['known_days']} of {DAYS} days" if x.get("known_usd") else ""


def not_counted(w: dict) -> str:
    """"Not counted: Rocky ($670K on 3 of 7 days) and Pool Party, for missing days." for the card and the
    channel's post, or "". A venue with no figure on any day is named alone."""
    out = [x["name"] + (f" ({known_text(x)})" if known_text(x) else "") for x in w.get("left_out") or []]
    return f"Not counted, for missing days: {gaps.listed(out, 5)}." if out else ""


def change_text(w: dict) -> str | None:
    return None if w["change"] is None else f"{w['change'] * 100:+.1f}% on the 7 days before"


# === card ==================================================================

def render_card(w: dict, path: Path) -> None:
    """1200x630, drawn at 2x and scaled down: the dashboard's dark theme, one number dominant, the
    seven days as bars, each counted venue's share, and our name as the source: which record each
    day came from is on the page, not on the card."""
    from PIL import Image, ImageDraw

    c = {k: (_hex(v) if isinstance(v, str) else v) for k, v in THEMES["dark"].items()}
    S = 2
    W, H, M = 1200 * S, 630 * S, 56 * S
    img = Image.new("RGB", (W, H), c["bg"])
    d = ImageDraw.Draw(img)

    draw_logo(d, M, 40 * S, 36 * S, c["text"], c["bg"])
    d.text((M + 50 * S, 58 * S), "Canton Venues", font=_font("Bold", 27 * S), fill=c["text"], anchor="lm")
    d.text((W - M, 58 * S), "Canton trading this week", font=_font("SemiBold", 24 * S), fill=c["text2"],
           anchor="rm")

    # left: what is counted, the number, the days it covers, the change
    left = 560 * S
    lab = label(w) + ", 7 days"
    d.text((M, 140 * S), lab, font=_fit(d, lab, "Regular", 28 * S, left, 20 * S), fill=c["text2"], anchor="lt")
    big = money(w["total"])
    bf = _fit(d, big, "Bold", 150 * S, left, 96 * S)
    d.text((M - 4 * S, 186 * S), big, font=bf, fill=c["text"], anchor="lt")
    y = 186 * S + bf.size + 24 * S
    d.text((M, y), w["range"] + ", UTC", font=_font("SemiBold", 28 * S), fill=c["text"], anchor="lt")
    if ch := change_text(w):
        col = _hex(UP) if w["change"] >= 0 else _hex("#ea3943")
        d.text((M, y + 44 * S), ch, font=_font("SemiBold", 26 * S), fill=col, anchor="lt")

    # right: one bar a day, the largest day labelled
    x0, x1, top, base = 664 * S, W - M, 172 * S, 418 * S
    d.text((x0, 140 * S), "By day", font=_font("Regular", 24 * S), fill=c["text2"], anchor="lt")
    gap = 14 * S
    bw = (x1 - x0 - gap * (DAYS - 1)) / DAYS
    hi = max(w["by_day"]) or 1
    peak = w["by_day"].index(hi)
    bar = _mix(_hex(THEMES["dark"]["accent"]), c["bg"], 0.52)  # a tone of the accent, not the accent itself
    for n, v in enumerate(w["by_day"]):
        bx = x0 + n * (bw + gap)
        h = max(2 * S, (base - top - 34 * S) * v / hi)
        d.rounded_rectangle((bx, base - h, bx + bw, base), radius=5 * S, fill=bar, corners=(True, True, False, False))
        day = datetime.fromtimestamp(w["days"][n], UTC)
        d.text((bx + bw / 2, base + 22 * S), str(day.day), font=_font("SemiBold", 22 * S), fill=c["text2"],
               anchor="mm")
        d.text((bx + bw / 2, base + 46 * S), f"{day:%a}", font=_font("Regular", 17 * S), fill=c["text3"],
               anchor="mm")
        if n == peak:
            d.text((bx + bw / 2, base - h - 14 * S), usd(v), font=_font("SemiBold", 20 * S), fill=c["text"],
                   anchor="ms")
    d.line((x0, base, x1, base), fill=c["line2"], width=S)

    # each counted venue's share of the week, largest first, on one line
    parts = [(v["name"], sh) for v, sh in zip(w["venues"], shares(w))]
    head = "By venue"
    for z in range(27, 17, -1):
        nf, pf, sep = _font("SemiBold", z * S), _font("Regular", z * S), 34 * S
        width = (d.textlength(head, font=pf) + sep * len(parts)
                 + sum(d.textlength(a + " ", font=nf) + d.textlength(b, font=pf) for a, b in parts))
        if width <= W - 2 * M:
            break
    # what is not in these figures, on the card itself: it is shared without its page
    note = not_counted(w)
    x, ys = M, (500 if note else 512) * S
    if note:
        d.text((M, 538 * S), note, font=_fit(d, note, "Regular", 18 * S, W - 2 * M, 11 * S), fill=c["text2"], anchor="lm")
    d.text((x, ys), head, font=pf, fill=c["text2"], anchor="lm")
    x += d.textlength(head, font=pf) + sep
    for a, b in parts:
        d.text((x, ys), a + " ", font=nf, fill=c["text"], anchor="lm")
        x += d.textlength(a + " ", font=nf)
        d.text((x, ys), b, font=pf, fill=c["text2"], anchor="lm")
        x += d.textlength(b, font=pf) + sep

    # the source strip
    st = 560 * S
    d.rectangle((0, st, W, H), fill=c["strip"])
    sf = _font("SemiBold", 22 * S)
    x, yf = M, st + 35 * S
    for part, col in (("Data: ", c["strip_text"]), ("cantonvenues.com", c["strip_accent"])):
        d.text((x, yf), part, font=sf, fill=col, anchor="lm")
        x += d.textlength(part, font=sf)

    out = img.resize((1200, 630), Image.LANCZOS)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    out.save(tmp, "PNG", optimize=True)
    os.replace(tmp, path)


# === page ==================================================================

# the shared footer's method line is about the live pages (24h figures); this page has its own
SHELL_METHOD = "Volumes are each venue's 24h figures; where a venue reports token amounts rather than dollars we convert them, and each venue's page says how."
WEEKLY_METHOD = ("This week's volume is each venue's spot volume for each closed UTC day, summed over the "
                 "seven days; where a venue reports token amounts we convert them at that day's price, and "
                 "How this is counted above says which record each day comes from.")

PAGE_CSS = """<style>
.wk .vbig { font-size: 44px; }
.wk .charts { margin-top: 14px; }
.wk .hbars .hrow { grid-template-columns: minmax(0, 7em) minmax(0, 1fr) 5.2em; }
.wk ol.earlier { margin: 8px 0 0; padding-left: 18px; color: var(--text-2); }
.wk ol.earlier li { margin: 3px 0; }
.wk .fine { color: var(--text-3); font-size: 12px; margin: 10px 0 0; max-width: 80ch; }
.wk .corrected { border-left: 3px solid var(--accent); padding: 2px 0 2px 12px; margin: 12px 0 18px; color: var(--text); max-width: 80ch; }
@media (max-width: 720px) { .wk .vbig { font-size: 36px; } }
</style>"""


def share_text(w: dict) -> str:
    ch = f", {change_text(w)}" if w["change"] is not None else ""
    return f"Canton trading this week: {label(w)} {money(w['total'])}, {w['range']}{ch}."


def intent_url(w: dict) -> str:
    url = f"{SITE}/weekly/{w['slug']}/"
    return f"https://x.com/intent/post?text={quote(share_text(w))}&url={quote(url, safe='')}"


def _bars(rows: list[tuple[str, float, str]]) -> str:
    top = max(v for _, v, _ in rows) or 1
    return '<div class="hbars">' + "".join(
        f'<div class="hrow" tabindex="0" title="{e(k)}, {e(shown)}"><span class="hl">{e(k)}</span>'
        f'<span class="hb"><i style="width:{v / top * 100:.1f}%"></i></span><span class="hn num">{e(shown)}</span></div>'
        for k, v, shown in rows) + "</div>"


def venue_note(v: dict, days: list[int]) -> str:
    """Where one venue's seven figures came from: "Temple: Temple's own settled volume, each UTC day."
    or, mixed, each source with the days it covers."""
    by: dict[str, list[int]] = {}
    for t, s in zip(days, v["src"]):
        by.setdefault(s, []).append(t)
    if len(by) == 1:
        return f"{v['name']}: {SOURCE.get(next(iter(by)), next(iter(by)))}, each UTC day."
    return f"{v['name']}: " + "; ".join(f"{SOURCE.get(s, s)} for {_days_text(ts)}" for s, ts in by.items()) + "."


def notes(w: dict) -> list[str]:
    """How the week is counted, venue by venue. Names no outside aggregator: that is ``small_print``."""
    # a venue counted wholly from our readings gets the fuller line below, not a second short one (Kora was
    # described twice, 1 Dec 2026)
    out = [venue_note(v, w["days"]) for v in w["venues"] if not all(s == "reading" for s in v["src"])]
    if any(v["slug"] == "temple" and "temple" in v["src"] for v in w["venues"]):
        out.append("Temple's figure counts a trade once it has settled: a trade that settles late is added to its day "
                   "for up to three days after.")
    read = [v["name"] for v in w["venues"] if "reading" in v["src"]]
    if read:
        who = read[0] if len(read) == 1 else ", ".join(read[:-1]) + " and " + read[-1]
        out.append(f"{who}: the venue's own rolling 24-hour volume, as it reports it; our first reading "
                   "after midnight UTC stands for the day that just closed.")
    if w["scope"] == "canton":
        out.append("Canton DEX spot volume: every DEX on the public list of Canton DEX volume, on every day "
                   "of the week, is counted here.")
    else:
        out.append("Not every DEX on the public list of Canton DEX volume has a full week here, so this is the "
                   "volume among the Canton venues we read, not all of Canton.")
    if new := w.get("joined"):
        out.append(f"{gaps.listed([v['name'] for v in new], 9)} {'is' if len(new) == 1 else 'are'} counted for the first time "
                   f"({usd(sum(v['total'] for v in new))}): the seven days before this period are without {'it' if len(new) == 1 else 'them'}.")
    for x in w["left_out"]:
        out.append(f"Not in the total: {x['name']}, {x['why']}"
                   + (f" ({known_text(x)})" if known_text(x) else "")
                   + ". A missing day is never estimated or filled with a zero.")
    for v in w["venues"]:
        if v["still"]:
            out.append(f"{v['name']} did not trade on {_days_text(v['still'])}: its own record reads zero and none of "
                       "its pools moved, so the day counts as $0.")
    if w["change"] is None:
        out.append("No week-on-week change: not every venue counted has all seven days before this period.")
    out.append("Not in the total: perps.")
    return out


def small_print(w: dict) -> str:
    """The one line that names the outside daily history: where it fills a day, and the list the
    "Canton DEX" scope is checked against."""
    if "defillama" in w["sources"]:
        return ("The outside daily record that fills a closed day we have no venue record or reading of is "
                "DefiLlama's daily history, also the public list of Canton DEX volume the scope is checked "
                "against.")
    return "The public list of Canton DEX volume the scope is checked against is DefiLlama's."


def page(w: dict, t: int, permalink: bool, card_v: int, earlier: list[str]) -> str:
    url = f"{SITE}/weekly/{w['slug']}/" if permalink else f"{SITE}/weekly/"
    card = f"{SITE}/weekly/{w['slug']}/card.png?v={card_v}"
    title = f"Canton trading, {w['range']} | Canton Venues"
    desc = (f"{label(w)}, {w['range']}: {money(w['total'])} over seven days"
            + (f", {change_text(w)}" if w["change"] is not None else "")
            + ". Daily spot volume by venue, from cantonvenues.com.")
    stats = [(f"{label(w)}, 7 days", money(w["total"]))]
    if w["change"] is not None:
        stats.append(("Week on week", f"{w['change'] * 100:+.1f}%"))
    stats.append(("Venues counted", str(len(w["venues"]))))
    days = [(f"{datetime.fromtimestamp(t0, UTC):%a} {_date(t0, False)}", v, usd(v))
            for t0, v in zip(w["days"], w["by_day"])]
    by_venue = [(v["name"], v["total"], sh) for v, sh in zip(w["venues"], shares(w))]
    alt = f"{label(w)}, {w['range']}: {money(w['total'])}."
    out = [f"{x['name']} ({known_text(x)})" for x in w["left_out"] if known_text(x)]
    aside = f'<p class="fine">Not in these shares, for missing days: {e(", ".join(out))}.</p>' if out else ""
    fixed = f'\n  <p class="corrected"><b>Correction.</b> {e(CORRECTED[w["slug"]])}</p>' if w["slug"] in CORRECTED else ""
    crumbs = (f'<a href="/">Canton Venues</a> / <a href="/weekly/">This week</a> / {e(w["slug"])}' if permalink
              else '<a href="/">Canton Venues</a> / This week')
    prior = "".join(f'<li><a href="/weekly/{e(s)}/">Seven days to {e(_date(int(datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=UTC).timestamp())))}</a></li>'
                    for s in earlier[:EARLIER_SHOWN])
    body = f"""{PAGE_CSS}
  <div class="wk">
  <p class="crumbs">{crumbs}</p>
  <div class="vhead"><h1>Canton trading this week</h1></div>
  <p class="vcap">{e(w['range'])}: the seven finished UTC days to {e(_date(w['end']))} 00:00 UTC.</p>{fixed}
  <div class="stats">{"".join(f'<div class="stat"><div class="k">{e(k)}</div><div class="v num">{e(v)}</div></div>' for k, v in stats)}</div>
  <section class="block">
    <h2>Share this week</h2>
    <p class="sub">Shared on X, the card shows as the preview. This link keeps this week's card.</p>
    <div class="vtop">
    <img class="vcard" src="/weekly/{e(w['slug'])}/card.png?v={card_v}" width="1200" height="630" alt="{e(alt)}">
    <div class="acts">
      <a class="btn x" href="{e(intent_url(w))}" target="_blank" rel="noopener">{X_ICON}Share on X</a>
      <a class="btn" href="/weekly/{e(w['slug'])}/card.png?v={card_v}" download="canton-trading-{e(w['slug'])}.png">Download card</a>
      <p class="muted">Updated {e(stamp(t))}.</p>
    </div>
    </div>
  </section>
  <section class="block">
    <h2>By day and by venue</h2>
    <div class="charts">
      <div class="panel"><h3>Spot volume by day</h3><p class="sub">Every venue counted, each UTC day.</p>{_bars(days)}</div>
      <div class="panel"><h3>Share of the week</h3><p class="sub">Each counted venue's seven days over the total.</p>{_bars(by_venue)}{aside}</div>
    </div>
  </section>
  <section class="block">
    <h2>How this is counted</h2>
    <ul class="notes">{"".join(f"<li>{e(n)}</li>" for n in notes(w))}</ul>
    <p class="fine">{e(small_print(w))}</p>
    <p class="sub" style="margin-top:12px">Every figure is in <a href="/api/v1/weekly.json">weekly.json</a>. Something wrong? <a href="/#contact">Write to us</a>.</p>
  </section>
  {f'<section class="block"><h2>Earlier seven-day windows, one a day</h2><ol class="earlier">{prior}</ol></section>' if prior else ""}
  </div>"""
    html = _shell(title, desc, url, card, body, t)
    assert SHELL_METHOD in html, "the shared footer's method text changed: update SHELL_METHOD"
    return html.replace(SHELL_METHOD, WEEKLY_METHOD)


# === build =================================================================

def _api(w: dict, t: int) -> dict:
    return {"t": t, "start": w["start"], "end": w["end"], "slug": w["slug"], "range": w["range"],
            "scope": w["scope"], "label": label(w), "total_usd": round(w["total"], 2),
            "prev_total_usd": None if w["prev_total"] is None else round(w["prev_total"], 2),
            "change": None if w["change"] is None else round(w["change"], 5),
            "by_day": [[t0, round(v, 2)] for t0, v in zip(w["days"], w["by_day"])],
            "venues": [{"slug": v["slug"], "name": v["name"], "total_usd": round(v["total"], 2),
                        "share": round(v["share"], 5), "daily": [round(x, 2) for x in v["daily"]],
                        "daily_source": v["src"], **({"still_days": v["still"]} if v["still"] else {})}
                       for v in w["venues"]],
            "left_out": w["left_out"], "notes": notes(w), "small_print": small_print(w),
            # venues in the total for the first time: a step in it that is our reading, not the market's
            **({"joined": [{"slug": v["slug"], "name": v["name"], "total_usd": round(v["total"], 2)} for v in w["joined"]]} if w["joined"] else {}),
            "shares_shown": shares(w)}


def build(out: Path, hist: dict, now: int, guard: PublishGuard | None = None,
          days_cache: dict | None = None) -> dict | None:
    """Write the latest page, the period's permalink, both cards' image and weekly.json. Returns the
    week written, or None when nothing was (no full week, or the guard held the last good one).
    ``days_cache`` is weekly/days.json, the venues' own day records (``fetch_days``)."""
    w = week(hist, now, days_cache)
    root = out / "weekly"
    if w is None:
        log.warning("weekly: no venue has a full week of daily figures read since the week ended")
        return None
    if w["pending"]:  # never publish a week with a day that is not final yet; a later run will
        log.warning("weekly held: not final yet: %s", "; ".join(
            f"{x['name']} {_days_text(x['days'])}" for x in w["pending"]))
        return None
    if guard is not None:
        # the collector's last read of a daily record (every slow refresh, ~15 min): a stopped
        # collector holds the card (STALE_AFTER_S). Not hist["t"]: that moves only once an hour
        reads = [x.get("t") for x in (hist.get("daily") or {}).values() if x.get("t")]
        age = now - max(reads) if reads else None
        why = guard.check(SLUG, {"total": w["total"]}, now, age)
        if why and (root / "index.html").exists():
            log.warning("weekly held on its last good card: %s", why)
            guard.save()
            return None
    d = root / w["slug"]
    render_card(w, d / "card.png")
    earlier = sorted((p.name for p in root.iterdir() if p.is_dir() and p.name != w["slug"]
                      and (p / "index.html").exists()), reverse=True)
    _write(d / "index.html", page(w, now, True, now, earlier))
    _write(root / "index.html", page(w, now, False, now, earlier))
    _write(out / "api" / "v1" / "weekly.json", json.dumps(_api(w, now), separators=(",", ":")))
    if guard is not None:
        guard.accept(SLUG, {"total": w["total"]}, {"rule": "weekly", "title": label(w), "sub": w["range"]}, now)
        guard.save()
    log.info("weekly %s: %s %s, %d venues, scope %s, change %s, left out %s", w["slug"], label(w),
             money(w["total"]), len(w["venues"]), w["scope"], change_text(w),
             ", ".join(x["name"] for x in w["left_out"]) or "none")
    return w


def correct(out: Path, hist: dict, now: int, days_cache: dict) -> list[str]:
    """Draw each ``CORRECTED`` week's kept page and card again from the days we hold now, once: a page that
    already says so, or a week we no longer hold every day of, is left alone. The slugs drawn."""
    done, root = [], out / "weekly"
    for slug, text in CORRECTED.items():
        kept = root / slug / "index.html"
        if not kept.exists() or e(text) in kept.read_text():
            continue
        end = int(datetime.strptime(slug, "%Y-%m-%d").replace(tzinfo=UTC).timestamp()) + DAY
        w = week(hist, end + FINAL_AFTER_S + 3600, days_cache)  # any later hour of that day: the same seven days
        if not w or w["slug"] != slug or w["pending"]:
            log.warning("weekly %s: not corrected, its days are not all held", slug)
            continue
        render_card(w, kept.with_name("card.png"))
        earlier = sorted((p.name for p in root.iterdir() if p.is_dir() and p.name < slug
                          and (p / "index.html").exists()), reverse=True)
        _write(kept, page(w, now, True, now, earlier))
        log.info("weekly %s corrected: %s, %s", slug, money(w["total"]),
                 ", ".join(f"{v['name']} {s}" for v, s in zip(w["venues"], shares(w))))
        done.append(slug)
    return done


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--api", type=Path, required=True, help="directory holding venue_history.json, history.json")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--now", type=int, help="unix time to build for (default: now)")
    ap.add_argument("--state", type=Path, help="private records (default: <out>-state, beside the web root)")
    args = ap.parse_args()
    state = args.state or args.out.with_name(args.out.name + "-state")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    now = args.now or int(time.time())
    hist = venue_history.read(json.loads((args.api / "venue_history.json").read_text()))
    try:  # our CC price readings, to convert Cantex's CC volume
        prices = json.loads((args.api / "history.json").read_text())
    except (OSError, ValueError):
        prices = {}
    cache_path = args.out / "weekly" / "days.json"
    try:
        cache = json.loads(cache_path.read_text())
    except (OSError, ValueError):
        cache = {}
    # the venues' trade counts, off the web root: given on request (volume_ledger.py --averages)
    counts_path = state / volume_ledger.COUNTS_FILE
    try:
        counts = json.loads(counts_path.read_text())
    except (OSError, ValueError):
        counts = {}
    if doubted := guards.in_doubt(state):
        log.warning("weekly: no day read while its 24h volume is in doubt: %s", ", ".join(sorted(doubted)))
    fetch_days(cache, prices, now, counts=counts, doubted=doubted)
    repair_days(cache, hist, now, market=state / "market")
    _write(cache_path, json.dumps(cache, separators=(",", ":")))
    _write(counts_path, json.dumps(counts, separators=(",", ":")))
    try:  # every venue's daily volume for the last month, each day's records side by side
        _write(args.out / "api" / "v1" / "volume.json",
               json.dumps(volume_ledger.build(hist, cache, now, VENUES), separators=(",", ":")))
    except Exception:  # the weekly card does not wait on the ledger
        log.exception("volume ledger")
    build(args.out, hist, now, PublishGuard(args.out / "weekly" / "published.json"), cache)
    correct(args.out, hist, now, cache)


if __name__ == "__main__":
    main()
