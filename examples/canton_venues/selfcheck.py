"""Self-check: are the published figures right and whole? Hourly, from the files on disk only.

The watchdog tells when the site stops refreshing, the quote check (quotecheck.py) when our pool math
leaves the venues' own engines, the cross-check (crosscheck.py) when a card disagrees with an outside
source, the publish guard (publish_guard.py) holds a card whose figure jumped. None of them asks whether
a figure we derived is complete and adds up. On 30 Nov 2026 the founder found by eye that the weekly
card had left Kora out ($120.1M shown, $171.6M with Kora: b102477); this finds that class of thing.

Every hour (canton-venues-selfcheck.timer, :40) it reads what is already published (the API files,
the venue pages, the weekly card and ledger) and runs five checks. Nothing is fetched from a venue.

1. ``totals``: the spot total is the sum of the venue rows with a volume, the priced share and the
   perps total add up, the weekly card's and the ledger's sums and shares add up, and the CC price,
   each token's price and each pool's liquidity are the same in every file that publishes them.
   Kora's volume as Kora reports it is in the totals by the founder's decision of 30 Nov 2026.
2. ``coverage``: each venue the collector reads is in every derived output that lists or sums venues
   (the volume ledger, the weekly card and its two Monday posts, the best-execution table, the venue
   pages, the tokens and pools tables, the exit table), or absent for a reason the output states or
   ``ABSENCES`` below names. Anything else missing is a finding: the Kora class.
3. ``recompute``: best-execution cells (with what a venue that cannot fill a size does fill, its
   ``partial``) and exit-ladder cells worked out again from the published reserves and books, by code
   that imports nothing of the site's pricing (``model.py``): the point is a second, independent hand.
   A cell the files do not hold enough for is skipped and counted.
4. ``consistency``: each execution row's best venue returns the most (gross and after network fees),
   fees and costs follow from the row (partial fills too), ladders run the way they must, a tick's files carry one time,
   books are sorted, and nothing is NaN, negative, or 0 where unknown must be null.
5. ``collector``: the collector's own failure fields (``pairs_failed``, ``sections_failed``,
   ``stale_feeds``, ``volume_partial``) told once they have stood for an hour (two runs in a row).

Each finding has a stable key; ``--state`` (selfcheck.json beside the other records, off the web root)
keeps them with when each began and was told. One Telegram message to the owner (TELEGRAM_BOT_TOKEN,
CONTACT_CHAT_ID: the watchdog's pair) lists what is new on a run, ending with the watchdog's line on
what to do; one says what cleared; no reminders. Once a day, on the first run at or after
``DAILY_HOUR_UTC``, one line says all passed in the last 24 h with what was checked, or what is still
open (``SELFCHECK_DAILY=0`` turns it off). A check that crashes is itself a finding and the others run.
A finding about the weekly card holds the Monday posts built from that same card (``held``, read by
the collector before it builds them).

    python selfcheck.py --out /var/www/canton-venues --state /var/www/canton-venues-state
    python selfcheck.py --api ./api --dry-run       # print what it would send, send and keep nothing
"""

from __future__ import annotations

import argparse
import html
import itertools
import json
import logging
import math
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Context, Decimal
from pathlib import Path

import gaps

log = logging.getLogger("selfcheck")

STATE_FILE = "selfcheck.json"
DAY = 86400
# the watchdog's closing line (watchdog.ACT): every message about a wrong figure ends on what to do
ACT = "\nVisitors see this. What to do: open a Canton session so it gets looked at."
DAILY_HOUR_UTC = 8          # the daily line goes with the 08:40 run, before the 09:00 posts
DAILY_ENV = "SELFCHECK_DAILY"
COLLECTOR_HOLD_S = 3600     # a collector failure field is told once it has stood this long
HOLD_SLACK_S = 300          # runs are an hour apart give or take the timer's jitter
KEEP_RUNS = 48              # run records kept, for the daily line
KEEP_HISTORY = 200          # new and cleared events kept
MAX_LINES = 12              # findings listed in one message; the rest are counted
READ_TRIES, READ_WAIT_S = 4, 10  # a read that lands between two of a tick's writes is read again

# --- tolerances --------------------------------------------------------------------------------------
SUM_TOL_USD = 0.05          # rows rounded to cents, a total rounded once: a few cents apart at most
REL_PRICE = 2e-7            # a price rounded to 8 significant decimals in one file, full in another
RECOMPUTE_REL = 1e-6        # 0.01 bp: the audit's recompute matched every cell to this (30 Nov 2026)
EXIT_ABS = 2e-6             # exit.json shares are rounded to 6 decimals
COST_BPS = 0.01
SHARE_TOL = 2e-5            # weekly shares rounded to 5 decimals
LEDGER_REL = 1e-3           # the card and the ledger built in one run: the same figure per day

# The dollar tokens a dollar pair starts or ends in (collect._dollar_routes: USDC.B counts as USDCx
# while it holds its peg). A venue's book must be in its dollar pair when quoted in the first.
DOLLARS = ("USDCX",)
DOLLAR_ALSO = ("USDC.B",)

# Absences by design, each read off the code that builds the output (30 Nov 2026). A venue missing from
# an output for a reason here is not a finding; missing for any other reason, it is.
ABSENCES = {
    # xpost.weekly (``shares[:4]``) and channel.weekly_post (``[:4]``) name the four largest venues and
    # link the week's page, which names every venue: an X post has 280 characters
    "post_top": 4,
    # the channel's post names every left-out venue, as the X draft does (since 29 Dec 2026)
    "channel_names_left_out": True,
    # the X draft names every left-out venue while the names fit in 280 characters, else says how many they
    # are (xpost.counted_out, 31 Dec 2026)
    "x_counts_left_out": True,
    # a venue with no volume reading at all (venues.json volume null, no midnight reading: OneSwap
    # until 30 Dec 2026) has no row in the ledger or on the card, and no line saying so
    "no_volume": "publishes no volume",
    # perps are not spot volume: no perps venue is in the spot total, the ledger or the card
    "perps": "perps are not spot",
    # a pool or book marked not trading is named in its pair's ``not_trading``, not compared
    "not_trading": "marked not trading",
    # a dollar pair needs a venue's book only when it is quoted in USDCx (USDC.B counts only while it
    # holds its peg: collect._dollar_routes)
    "dollar_quote": "USDCX",
}


# === findings ====================================================================================

# what a finding about the weekly X draft's own words is about (31 Dec 2026). The draft is made only while the X
# posts that make themselves (xauto.py) are off, and then nobody but the owner gets it; filed about "weekly", its
# length would have held the channel's post and the X cards of 4 Jan 2027, whose figures were right
DRAFT = "weekly_x_draft"


@dataclass
class Finding:
    key: str                     # stable across runs: what is wrong, never the values
    figure: str                  # which figure, in plain English
    published: str
    expected: str
    where: str
    about: str = ""              # the output a post is built from ("weekly", ``DRAFT``), for ``held``
    source_t: int | None = None  # that output's ``t``
    since: float | None = None   # when it began, when the data itself says (a feed's as-of time)
    hold_s: int = 0              # told only once it has stood this long


@dataclass
class Result:
    findings: list[Finding] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)
    keep: set[str] = field(default_factory=set)  # key prefixes this run could not judge: kept as they were
    unread: set[str] = field(default_factory=set)  # venues, or whole keys, the site names as not read

    def add(self, *args, **kw) -> None:
        self.findings.append(Finding(*args, **kw))

    def count(self, name: str, n: int = 1) -> None:
        self.counts[name] = self.counts.get(name, 0) + n

    def skip(self, why: str, prefix: str | None = None) -> None:
        if why not in self.skipped:
            self.skipped.append(why)
        if prefix:
            self.keep.add(prefix)


def money(v: float | None, exact: bool = False, digits: int = 1) -> str:
    if v is None:
        return "nothing"
    a = abs(v)
    if exact or a < 1e3:
        return f"${v:,.2f}"
    return f"${v / 1e6:,.{digits}f}M" if a >= 1e6 else f"${v / 1e3:,.{digits}f}K"


def money_pair(a: float | None, b: float | None) -> tuple[str, str]:
    """Two dollar figures at the first precision at which they read apart ("$1.32M" and "$1.34M", never
    "$1.3M" and "$1.3M"), to the cent when the difference is smaller than that."""
    if a is None or b is None:
        return money(a), money(b)
    for digits in (1, 2, 3):
        x, y = money(a, digits=digits), money(b, digits=digits)
        if x != y:
            return x, y
    return money(a, True), money(b, True)


def num(v) -> str:
    return "nothing" if v is None else f"{v:.8g}"


def _close(a: float, b: float, rel: float, absolute: float = 0.0) -> bool:
    return abs(a - b) <= max(rel * max(abs(a), abs(b)), absolute)


def _t(doc) -> int | None:
    t = (doc or {}).get("t") if isinstance(doc, dict) else None
    return t if isinstance(t, int | float) else None


def _day(t: int) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%-d %b")


# === reading =====================================================================================

# The files one tick writes, summary.json last. venues, exit, lp and perps keep their last content
# when their section fails, and summary.json ``sections_failed`` then names it.
TICK_FILES = ("summary", "tokens", "premium", "execution", "scan", "pools", "venues", "exit", "lp", "perps")
SECTION_FILES = {"venues": "venues", "exit": "exit", "lp": "lp", "perps": "perps"}
OTHER_FILES = ("venue_history", "weekly", "volume")


def _read(path: Path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        return {"_unreadable": f"{type(exc).__name__}"}


def load(api: Path, out: Path | None = None, sleep: Callable[[float], None] = time.sleep) -> dict:
    """Everything the checks read, as one snapshot. A tick writes its files one after another over a few
    seconds, tokens.json first and summary.json last, so a read that lands among them sees two ticks:
    they are read again until they carry one time (``READ_TRIES``, ``READ_WAIT_S`` apart). ``out`` (the
    web root) adds the venue pages; without it they are skipped."""
    snap: dict = {}
    for attempt in range(READ_TRIES):
        for name in (*TICK_FILES, "history"):
            snap[name] = _read(api / f"{name}.json")
        hist = snap["history"].get("t") if isinstance(snap["history"], dict) else None
        ts = {_t(snap[n]) for n in ("summary", "tokens", "premium", "execution", "scan", "pools")} | (
            {hist[-1]} if isinstance(hist, list) and hist else set())
        if len(ts - {None}) <= 1:
            break
        if attempt < READ_TRIES - 1:
            log.info("the tick's files are from two ticks; reading them again in %d s", READ_WAIT_S)
            sleep(READ_WAIT_S)
    for name in OTHER_FILES:
        snap[name] = _read(api / f"{name}.json")
    if out is not None and (out / "venues").is_dir():
        snap["published"] = _read(out / "venues" / "published.json")
        snap["pages"] = sorted(p.parent.name for p in (out / "venues").glob("*/index.html"))
        try:
            snap["venues_index"] = (out / "venues" / "index.html").read_text()
        except OSError:
            snap["venues_index"] = None
        snap["overview"], snap["page_mtime"], snap["page_state"] = {}, {}, {}
        for slug in snap["pages"]:
            path = out / "venues" / slug / "index.html"
            try:
                snap["page_mtime"][slug] = path.stat().st_mtime
                text = path.read_text()
                snap["overview"][slug] = overview_data(text)
                snap["page_state"][slug] = page_state(text)
            except OSError:
                snap["overview"][slug] = None
    return snap


LIVE_CHIP = re.compile(r'<span class="vst[^"]*">Live</span>')
ZERO_VOLUME = re.compile(r'<div class="k">[^<]*[Vv]olume[^<]*</div><div class="v num[^"]*">\$0\.00</div>'
                         r'|<dt>24h volume</dt><dd>\$0\.00</dd>')


GAP_NOTE = re.compile(r'<p class="vcap gapnote">([^<]*)</p>')  # venue_pages.gaps_html


def page_state(page: str) -> dict:
    """What a venue page says of the venue's state: a "Live" chip, the "Not read" mark, a 24h volume of
    $0.00 (a tile or a card)."""
    return {"live": bool(LIVE_CHIP.search(page)), "not_read": 'id="notread"' in page,
            "zero_volume": bool(ZERO_VOLUME.search(page)),
            "gaps": html.unescape(x.group(1)) if (x := GAP_NOTE.search(page)) else ""}


OVDATA = re.compile(r'<script type="application/json" id="ovdata">(.*?)</script>', re.S)


def overview_data(page: str) -> dict | None:
    """The figures a venue page's Overview shows, as the page carries them (venue_overview.py), or None
    when the page has no Overview."""
    if 'id="overview"' not in page:
        return None
    m = OVDATA.search(page)
    try:
        return json.loads(m.group(1).replace("<\\/", "</")) if m else {"_unreadable": "no data block"}
    except ValueError:
        return {"_unreadable": "a data block that is not JSON"}


def _doc(s: dict, name: str, r: Result, prefix: str) -> dict | None:
    """A file of the snapshot, or None with the reason recorded (its findings are kept as they were)."""
    d = s.get(name)
    if d is None:
        r.skip(f"{name}.json: not there", prefix)
        return None
    if not isinstance(d, dict) or "_unreadable" in d:
        r.skip(f"{name}.json: unreadable", prefix)
        return None
    return d


def _venue_names() -> tuple[list[dict], dict[str, str]]:
    """venue_pages.VENUES and row id -> slug. Imported here, not at the top: the collector imports this
    file for ``held`` and the recompute below must not see the site's pricing (venue_pages imports it)."""
    from venue_pages import VENUES
    return VENUES, {i: v["slug"] for v in VENUES for i in v["rows"]}


# === 1. totals ===================================================================================

def check_totals(s: dict) -> Result:
    r = Result()
    v = _doc(s, "venues", r, "totals:venues")
    if v is not None:
        _spot_totals(v, r, s.get("pools") if isinstance(s.get("pools"), dict) else None)
    sm, pools = s.get("summary"), s.get("pools")
    if isinstance(sm, dict) and v is not None and _t(sm) == _t(v):
        cx = (sm.get("cantex_24h") or {}).get("volume_usd")
        row = next((x for x in v.get("venues") or [] if x.get("id") == "cantex"), {})
        if cx is not None and row.get("volume_24h_usd") is not None:
            r.count("compared")
            if not _close(cx, row["volume_24h_usd"], 1e-9, SUM_TOL_USD):
                a, b = money_pair(cx, row["volume_24h_usd"])
                r.add("totals:cantex_volume", "Cantex's 24h volume", f"{a} in summary.json",
                      f"{b}, Cantex's row in the venue table, read in the same tick",
                      "api/v1/summary.json cantex_24h against api/v1/venues.json")
    if isinstance(sm, dict):
        cc24 = sm.get("cc_24h") or {}
        known = [x for x in (cc24.get("venues") or {}).values() if x is not None]
        if known and cc24.get("volume_usd") is not None:
            r.count("compared")
            if not _close(sum(known), cc24["volume_usd"], 1e-9, SUM_TOL_USD):
                a, b = money_pair(cc24["volume_usd"], sum(known))
                r.add("totals:cc_24h", "CC's 24h volume on every DEX", a,
                      f"{b}, the sum of the venues it lists with a figure", "api/v1/summary.json cc_24h")
    _prices(s, r)
    _weekly_sums(s, r)
    _ledger_sums(s, r)
    _history_hour(s, v, r)
    if isinstance(pools, dict):
        _liquidity_same(s, r)
    return r


def _spot_totals(v: dict, r: Result, pools: dict | None = None) -> None:
    rows = v.get("venues") or []
    spot = [x for x in rows if x.get("kind") != "Perpetuals" and x.get("volume_24h_usd")]
    total = v.get("spot_volume_24h_usd")
    added = sum(x["volume_24h_usd"] for x in spot)
    r.count("compared")
    # Kora's figure is its own as reported, in the total by the founder's decision of 30 Nov 2026
    if total is None or not _close(added, total, 1e-9, SUM_TOL_USD):
        gap = added - (total or 0)
        left = [x["name"] for x in spot if _close(x["volume_24h_usd"], gap, 1e-6, SUM_TOL_USD)]
        a, b = money_pair(total, added)
        r.add("totals:spot_volume", "The 24h spot volume total (the home page headline)", a,
              f"{b}, the sum of the {len(spot)} spot venue rows with a volume"
              + (f" ({', '.join(left)} is not in the total)" if left else ""), "api/v1/venues.json")
    share = v.get("spot_priced_share")
    if total:
        kept = _kept_books(pools)
        priced = sum(x["volume_24h_usd"] - _unread_usd(x, kept) for x in spot if x.get("status") == "priced")
        r.count("compared")
        if share is None or abs(share - priced / total) > 1.5e-4:
            r.add("totals:priced_share", "The share of spot volume on venues we price",
                  "nothing" if share is None else f"{share:.2%}", f"{priced / total:.2%}, the priced rows without the books not read, over the total",
                  "api/v1/venues.json spot_priced_share (the venue table's lead line)")
    perp_rows = [x for x in rows if x.get("kind") == "Perpetuals" and x.get("volume_24h_usd") is not None]
    perp = v.get("perp_volume_24h_usd")
    if perp is not None:
        r.count("compared")
        added = sum(x["volume_24h_usd"] for x in perp_rows)
        if not _close(added, perp, 1e-9, SUM_TOL_USD):
            a, b = money_pair(perp, added)
            r.add("totals:perp_volume", "The 24h perps volume total", a,
                  f"{b}, the sum of the perps venue rows", "api/v1/venues.json")


def _prices(s: dict, r: Result) -> None:
    """The CC price and each token's price, the same in every file of one tick."""
    pools, sm = s.get("pools"), s.get("summary")
    if not isinstance(pools, dict) or not pools.get("cc_usd"):
        r.skip("CC price: pools.json has none", "totals:price:")
        return
    cc, t = pools["cc_usd"], _t(pools)
    seen: dict[str, float] = {}
    if isinstance(sm, dict) and _t(sm) == t and sm.get("cc_usd") is not None:
        seen["the home page (summary.json)"] = sm["cc_usd"]
    ex = s.get("exit")
    if isinstance(ex, dict) and _t(ex) == t:
        row = next((x for x in ex.get("tokens") or [] if x.get("key") == "CC"), None)
        if row:
            seen["the exit table (exit.json)"] = row.get("price_usd")
    pr = s.get("premium")
    if isinstance(pr, dict) and _t(pr) == t:
        row = next((x for x in pr.get("assets") or [] if x.get("key") == "CC"), None)
        if row:
            seen["the premium table (premium.json)"] = row.get("canton_usd")
    h = s.get("history")
    if isinstance(h, dict) and (h.get("t") or [None])[-1] == t:
        col = (h.get("usd") or {}).get("CC") or []
        if col:
            seen["the price history (history.json)"] = col[-1]
    e = s.get("execution")
    if isinstance(e, dict) and _t(e) == t:
        for p in e.get("pairs") or []:
            row = next((x for x in p.get("rows") or [] if p.get("kind") == "cc" and x.get("side") == "sell"
                        and x.get("amount_in")), None)
            if row:
                seen["best execution's CC sizes (execution.json)"] = row["size_usd"] / row["amount_in"]
                break
    for where, x in seen.items():
        r.count("compared")
        if x is None or not _close(x, cc, REL_PRICE, 6e-9):
            r.add(f"totals:price:CC:{where.split('(')[-1].rstrip(')')}", "The CC price",
                  f"{num(x)} in {where}", f"{num(cc)}, as in pools.json for the same tick", where)
    tokens = s.get("tokens")
    if not isinstance(tokens, dict) or _t(tokens) != t:
        return
    price = {x["key"]: x.get("price_usd") for x in tokens.get("tokens") or [] if x.get("key")}
    off: dict[str, list[str]] = {}
    if isinstance(ex, dict) and _t(ex) == t:
        for row in ex.get("tokens") or []:
            k = row.get("key")
            if k in price and price[k] is not None:
                r.count("compared")
                if not _close(row.get("price_usd") or 0, price[k], REL_PRICE, 6e-9):
                    off.setdefault("the exit table (exit.json)", []).append(f"{row.get('symbol', k)} {num(row.get('price_usd'))} against {num(price[k])}")
    if isinstance(e, dict) and _t(e) == t:
        for p in e.get("pairs") or []:
            k = p.get("token")
            row = next((x for x in p.get("rows") or [] if p.get("kind") == "usd" and x.get("side") == "sell"
                        and x.get("amount_in")), None)
            if row and price.get(k):
                r.count("compared")
                implied = row["size_usd"] / row["amount_in"]
                if not _close(implied, price[k], REL_PRICE, 6e-9):
                    off.setdefault("best execution's dollar sizes (execution.json)", []).append(
                        f"{p.get('symbol', k)} {num(implied)} against {num(price[k])}")
    for where, items in off.items():
        r.add(f"totals:price:tokens:{where.split('(')[-1].rstrip(')')}", "Token prices",
              f"{'; '.join(items[:5])}{' and more' if len(items) > 5 else ''} in {where}",
              "each token's price in tokens.json for the same tick", where)


def _shares_units(shown: list[str]) -> list[int] | None:
    out = []
    for x in shown:
        if x == "<0.1%":
            out.append(0)
            continue
        m = re.fullmatch(r"(\d+(?:\.\d)?)%", x)
        if not m:
            return None
        out.append(round(float(m.group(1)) * 10))
    return out


def _weekly_sums(s: dict, r: Result) -> None:
    w = s.get("weekly")
    if not isinstance(w, dict) or "_unreadable" in w or not w.get("venues"):
        r.skip("weekly.json: not there", "totals:weekly")
        return
    t = _t(w)
    where = f"the weekly card {w.get('range', '')} (api/v1/weekly.json)"
    venues = w["venues"]
    total = w.get("total_usd") or 0
    added = sum(x.get("total_usd") or 0 for x in venues)
    r.count("compared")
    if not _close(added, total, 1e-9, SUM_TOL_USD * len(venues)):
        a, b = money_pair(total, added)
        r.add("totals:weekly:total", "The weekly card's total", a, f"{b}, the sum of its venues", where,
              "weekly", t)
    for x in venues:
        daily = x.get("daily") or []
        r.count("compared")
        if not _close(sum(daily), x.get("total_usd") or 0, 1e-9, SUM_TOL_USD * max(len(daily), 1)):
            a, b = money_pair(x.get("total_usd"), sum(daily))
            r.add(f"totals:weekly:venue:{x.get('slug')}", f"{x.get('name')}'s week on the weekly card", a,
                  f"{b}, the sum of its seven days", where, "weekly", t)
        if total:
            r.count("compared")
            if abs((x.get("share") or 0) - (x.get("total_usd") or 0) / total) > SHARE_TOL:
                r.add(f"totals:weekly:share:{x.get('slug')}", f"{x.get('name')}'s share on the weekly card",
                      f"{(x.get('share') or 0):.2%}", f"{(x.get('total_usd') or 0) / total:.2%}, its week over the total",
                      where, "weekly", t)
    by_day = w.get("by_day") or []
    for i, (day, v) in enumerate(by_day):
        added = sum((x.get("daily") or [0] * 7)[i] for x in venues if len(x.get("daily") or []) > i)
        r.count("compared")
        if not _close(added, v, 1e-9, SUM_TOL_USD * len(venues)):
            a, b = money_pair(v, added)
            r.add(f"totals:weekly:day:{i}", f"The weekly card's {_day(day)} bar", a,
                  f"{b}, the sum of its venues that day", where, "weekly", t)
    units = _shares_units(w.get("shares_shown") or [])
    r.count("compared")
    if units is None or sum(units) != 1000 or len(units) != len(venues) or any(
            abs(u - (x.get("share") or 0) * 1000) > 1.01 for u, x in zip(units, venues)):
        r.add("totals:weekly:shares_shown", "The shares printed on the weekly card",
              ", ".join(w.get("shares_shown") or []) or "none",
              "one per venue counted, adding up to 100.0%, each its share rounded", where, "weekly", t)


def _ledger_sums(s: dict, r: Result) -> None:
    vol = s.get("volume")
    if not isinstance(vol, dict) or "_unreadable" in vol or not vol.get("by_day"):
        r.skip("volume.json: not there", "totals:ledger")
        return
    names = {x.get("name"): x for x in vol.get("venues") or []}
    for i, day in enumerate(vol["by_day"]):
        rows = [x["days"][i] for x in names.values() if len(x.get("days") or []) > i]
        added = sum(d.get("usd") or 0 for d in rows if d.get("t") == day.get("t"))
        r.count("compared")
        if not _close(added, day.get("usd") or 0, 1e-9, SUM_TOL_USD * max(len(rows), 1)):
            a, b = money_pair(day.get("usd"), added)
            r.add(f"totals:ledger:day:{day.get('day')}", f"The volume ledger's total for {day.get('day')}", a,
                  f"{b}, the sum of its venues that day", "api/v1/volume.json by_day")


def _history_hour(s: dict, v: dict | None, r: Result) -> None:
    """The hourly reading the venue pages chart, against the venue table it was taken from (only when
    it was taken in this tick)."""
    vh = s.get("venue_history")
    if not isinstance(vh, dict) or v is None:
        return
    h = vh.get("hourly") or {}
    if not h.get("t") or h["t"][-1] != _t(v):
        return
    VENUES, _ = _venue_names()
    rows = {x.get("id"): x for x in v.get("venues") or []}
    for venue in VENUES:
        row = rows.get(venue["rows"][0])
        col = ((h.get("venues") or {}).get(venue["slug"]) or {}).get("spot_volume")
        if not row or row.get("kind") == "Perpetuals" or not col or row.get("status") not in ("priced", "volume"):
            continue
        r.count("compared")
        got, want = col[-1], row.get("volume_24h_usd")
        if got is None and row.get("volume_doubt"):
            continue  # a volume in doubt, with no confirmed one for all of it, is no reading of ours (31 Dec 2026)
        if (got is None) != (want is None) or (got is not None and not _close(got, want, 1e-9, 0.011)):
            a, b = money_pair(got, want)
            r.add(f"totals:venue_history:{venue['slug']}", f"{venue['name']}'s hourly reading on its page's chart",
                  a, f"{b}, its row in the venue table of the same tick", "api/v1/venue_history.json hourly")


def _liquidity_same(s: dict, r: Result) -> None:
    """A pool's liquidity in the tokens table and the pools table: one figure (twice its CC side)."""
    pools, tokens, lp = s.get("pools"), s.get("tokens"), s.get("lp")
    if not all(isinstance(x, dict) for x in (pools, tokens, lp)) or not (_t(pools) == _t(tokens) == _t(lp)):
        return
    by_tok = {x.get("key"): x for x in tokens.get("tokens") or []}
    lp_rows = {(x.get("venue"), x.get("pair")): x for x in lp.get("pools") or []}
    off = []
    for k, vs in (pools.get("pools") or {}).items():
        for venue, p in vs.items():
            a = ((by_tok.get(k) or {}).get("venues") or {}).get(venue, {}).get("liquidity_usd")
            b = (lp_rows.get((venue, f"CC/{p.get('token')}")) or {}).get("tvl_usd")
            if a is None or b is None:
                continue  # a missing row is coverage's
            r.count("compared")
            if not _close(a, b, 1e-9, 0.011):
                off.append(f"{venue} CC/{p.get('token')} {money(a, True)} against {money(b, True)}")
    # a pool of two other tokens: the same figure in each token's row and in lp.json (11 Dec 2026)
    other_rows = {(x.get("venue"), x.get("pair")): x for x in lp.get("other_pools") or []}
    for t in tokens.get("tokens") or []:
        for x in t.get("other_pools") or []:
            a, b = x.get("liquidity_usd"), (other_rows.get((x.get("venue"), x.get("pair"))) or {}).get("tvl_usd")
            if a is None or b is None:
                continue
            r.count("compared")
            if not _close(a, b, 1e-9, 0.011):
                off.append(f"{x.get('venue')} {x.get('pair')} ({t.get('symbol')}) {money(a, True)} against {money(b, True)}")
    if off:
        r.add("totals:liquidity:tokens_lp", "Pool liquidity in the tokens table against the pools table",
              "; ".join(off[:4]) + (" and more" if len(off) > 4 else ""), "the same figure in both",
              "api/v1/tokens.json against api/v1/lp.json")


# === 2. coverage =================================================================================

LIVE = ("priced", "volume")


def _midnight_readings(vh: dict, slug: str, before: float) -> dict[int, float]:
    """Our first hourly reading of a venue's rolling 24 h after each midnight, by the day it closes,
    taken before ``before`` (restated from volume_ledger.readings: the ledger is what is checked)."""
    h = vh.get("hourly") or {}
    col = ((h.get("venues") or {}).get(slug) or {}).get("spot_volume") or []
    out: dict[int, float] = {}
    for x, v in zip(h.get("t") or [], col, strict=False):
        day = x - x % DAY - DAY
        # the ledger read venue_history.json at ``before``; a reading taken in the last minute before
        # may not have been written yet
        if x % DAY < 3600 and v and v > 0 and day not in out and x < before - 60:
            out[day] = float(v)
    return out


def check_coverage(s: dict) -> Result:
    r = Result()
    VENUES, _ = _venue_names()
    v = _doc(s, "venues", r, "coverage:")
    if v is None:
        return r
    rows = {x.get("id"): x for x in v.get("venues") or []}
    read = {i for i, x in rows.items() if x.get("status") in LIVE}
    r.counts["venues_read"] = len(read)
    _ledger_coverage(s, r, rows)
    _weekly_coverage(s, r)
    _posts_coverage(s, r)
    _execution_coverage(s, r)
    _tables_coverage(s, r)
    _pages_coverage(s, r, VENUES, rows)
    r.counts["outputs"] = len([k for k in ("ledger", "weekly", "posts", "execution", "tokens", "lp", "exit", "pages")
                               if r.counts.get(f"in_{k}")])
    return r


def _ledger_coverage(s: dict, r: Result, rows: dict) -> None:
    vol, vh = s.get("volume"), s.get("venue_history")
    if not isinstance(vol, dict) or not vol.get("by_day") or not isinstance(vh, dict):
        r.skip("the volume ledger or venue_history.json is not there", "coverage:ledger")
        return
    VENUES, _ = _venue_names()
    t = _t(vol) or 0
    first = vol["by_day"][0]["t"]
    listed = {x["slug"]: x for x in vol.get("venues") or []}
    last = vol["by_day"][-1]
    for venue in VENUES:
        main = rows.get(venue["rows"][0]) or {}
        if main.get("kind") == "Perpetuals":
            continue  # ABSENCES["perps"]
        got = {d: x for d, x in _midnight_readings(vh, venue["slug"], t).items() if d >= first}
        if not got:
            continue  # no reading in the ledger's month: ABSENCES["no_volume"], or it has its own record
        r.count("in_ledger")
        if venue["slug"] not in listed:
            r.add(f"coverage:ledger:{venue['slug']}", f"{venue['name']} in the daily volume ledger",
                  "not listed", f"listed: our midnight reading of its 24h volume exists for {len(got)} of its days "
                  f"(last {_day(max(got))}, {money(got[max(got)])})", "api/v1/volume.json")
            continue
        day = next((d for d in listed[venue["slug"]].get("days") or [] if d.get("t") == last["t"]), {})
        if last["t"] in got and not day.get("usd"):
            r.add(f"coverage:ledger_day:{venue['slug']}", f"{venue['name']} on {last['day']} in the daily volume ledger",
                  "missing that day", f"{money(got[last['t']])}, our midnight reading of its 24h volume",
                  "api/v1/volume.json")


def _weekly_coverage(s: dict, r: Result) -> None:
    """The Kora class: a venue the ledger has for the card's days is on the card, counted or named as
    left out. And, built in the same run, each counted day is the ledger's figure for it."""
    w, vol = s.get("weekly"), s.get("volume")
    if not isinstance(w, dict) or not w.get("by_day") or not isinstance(vol, dict) or not vol.get("venues"):
        r.skip("the weekly card or the volume ledger is not there", "coverage:weekly")
        return
    t = _t(w)
    days = [int(d) for d, _ in w["by_day"]]
    ledger_days = {d.get("t") for x in vol["venues"] for d in x.get("days") or []}
    if not set(days) <= ledger_days:
        r.skip("the volume ledger does not cover the weekly card's days", "coverage:weekly")
        return
    counted = {x.get("slug"): x for x in w.get("venues") or []}
    named = {x.get("slug") for x in w.get("left_out") or []}
    where = f"the weekly card {w.get('range', '')} (api/v1/weekly.json) against the volume ledger (api/v1/volume.json)"
    same_run = abs((_t(vol) or 0) - (t or 0)) < 3600
    for x in vol["venues"]:
        by = {d.get("t"): d.get("usd") for d in x.get("days") or []}
        have = [d for d in days if by.get(d) is not None]
        if not have:
            continue
        r.count("in_weekly")
        slug, name = x.get("slug"), x.get("name")
        if slug not in counted and slug not in named:
            week = sum(by[d] for d in have)
            total = w.get("total_usd") or 0
            full = len(have) == len(days)
            r.add(f"coverage:weekly:{slug}", f"{name} on the weekly card",
                  f"not counted and not named as left out (total {money(total)})",
                  (f"counted: the ledger has {name} on all {len(days)} days, {money(week)}, "
                   f"so the total would be {money(total + week)}" if full else
                   f"named as left out: the ledger has {name} on {len(have)} of {len(days)} days"),
                  where, "weekly", t)
            continue
        if slug in counted and same_run:
            daily = counted[slug].get("daily") or []
            off = [(d, a, by.get(d)) for d, a in zip(days, daily) if by.get(d) is None or not _close(a, by[d], LEDGER_REL)]
            if off:
                d, a, b = off[0]
                pa, pb = money_pair(a, b)
                r.add(f"coverage:weekly_day:{slug}", f"{name}'s {_day(d)} on the weekly card", pa,
                      f"{pb}, the ledger's figure for that day (built in the same run)"
                      + (f"; {len(off) - 1} more of its days differ" if len(off) > 1 else ""), where, "weekly", t)
    for slug in counted:
        if slug not in {x.get("slug") for x in vol["venues"]}:
            r.add(f"coverage:weekly_extra:{slug}", f"{counted[slug].get('name')} on the weekly card",
                  f"counted, {money(counted[slug].get('total_usd'))}", "a venue the ledger has days for",
                  where, "weekly", t)


def _posts_coverage(s: dict, r: Result) -> None:
    """The weekly card's two Monday posts, rebuilt from the card as the collector builds them (no post
    text is kept on disk): each counted venue among the four largest is named, and every venue left out is
    named, or counted by the X draft when the names do not fit. What is wrong with the X draft's own words is
    about the draft (``DRAFT``), not about the card."""
    w = s.get("weekly")
    if not isinstance(w, dict) or not w.get("slug") or not w.get("venues"):
        r.skip("the weekly card is not there: its posts are not checked", "coverage:posts")
        return
    import channel  # the posts' own code, not the pricing: imported only here
    import xpost
    day = datetime.fromisoformat(w["slug"]).replace(tzinfo=UTC) + timedelta(days=1)
    t = _t(w)
    where = f"the Monday posts from the weekly card {w.get('range', '')}"
    x = xpost.weekly(w, day)
    post = channel.weekly_post(w, day)
    if x is None:
        r.add("coverage:posts:x_unbuilt", "The Monday X draft", "cannot be built from this card (over 280 characters)",
              "a draft naming the week's total and its largest venues", where, DRAFT, t)
    shown = w["venues"][:ABSENCES["post_top"]]
    for v in w["venues"]:
        r.count("in_posts")
        if v not in shown:
            continue  # ABSENCES["post_top"]
        names = {v.get("name"), xpost.HANDLES.get(v.get("slug", ""))} - {None}
        for label, text, about in (("X draft", x.text if x else None, DRAFT), ("channel post", post.html if post else None, "weekly")):
            if text is not None and not any(n in text for n in names):
                r.add(f"coverage:posts:{label.split()[0].lower()}:{v.get('slug')}", f"{v.get('name')} in the Monday {label}",
                      "not named", f"named with its share ({v.get('name')} is among the four largest venues)",
                      where, about, t)
    left = w.get("left_out") or []
    # ABSENCES["x_counts_left_out"]
    draft = x.text if x and f"{xpost.counted_out(len(left))} without" not in x.text else None
    for v in left:
        for label, text, about in (("X draft", draft, DRAFT),
                                   ("channel post", post.html if post and ABSENCES["channel_names_left_out"] else None, "weekly")):
            if text is not None and v.get("name") not in text:
                r.add(f"coverage:posts:{label.split()[0].lower()}_left_out:{v.get('slug')}",
                      f"{v.get('name')} in the Monday {label}", "not named",
                      "named as not counted, as the card's page names it", where, about, t)


def _markets(pools: dict, exit_view: bool = False) -> dict[str, list[dict]]:
    """Every market each venue has in pools.json, as {"a", "b", ...}: its CC pools, its books (left out
    for the exit view when they show more than exists) and its pools of two other tokens."""
    still = {(x.get("venue"), x.get("pair")) for x in pools.get("not_trading") or []}
    out: dict[str, list[dict]] = {}
    for k, vs in (pools.get("pools") or {}).items():
        for v, p in vs.items():
            if (v, f"CC/{p.get('token')}") in still:
                continue
            out.setdefault(v, []).append({"kind": "pool", "a": "CC", "b": k, "ra": p.get("cc_reserve"),
                                          "rb": p.get("token_reserve"), "formula": p.get("formula"),
                                          "fee": p.get("fee_param") or p.get("fee"), "name": f"CC/{p.get('token')}"})
    for k, books in (pools.get("books") or {}).items():
        for name, b in books.items():
            if (exit_view and b.get("over_supply")) or not (b.get("bids") and b.get("asks")):
                continue  # a book with an empty side has no mid and is no market (model.book_hop)
            if (b.get("venue"), name) in still or (k == "CC" and (b.get("venue"), "CC/USDCx") in still):
                continue
            quote = "USDC.B" if b.get("quote") == "USDCB" else b.get("quote")
            # a USDC book is a market in USDC and, while it holds its peg, one in USDCx (``counts_as``)
            for q in (quote, b.get("counts_as")):
                if q:
                    out.setdefault(b.get("venue"), []).append({"kind": "book", "a": k, "b": q, "book": b, "name": name})
    for o in pools.get("other_pools") or []:
        out.setdefault(o.get("venue"), []).append({"kind": "pool", "a": o.get("a"), "b": o.get("b"), "ra": o.get("ra"),
                                                  "rb": o.get("rb"), "formula": o.get("formula"), "fee": o.get("fee"),
                                                  "usd": o.get("usd"), "name": f"{o.get('a')}/{o.get('b')}"})
    for o in pools.get("cl_pools") or []:
        out.setdefault(o.get("venue"), []).append({"kind": "cl", "a": o.get("a"), "b": o.get("b"), "pool": o,
                                                  "usd": o.get("usd"), "name": o.get("pair")})
    return out


def _execution_coverage(s: dict, r: Result) -> None:
    """Each venue with a market for a pair (a CC pool for a CC pair, Temple's, Kora's and Rocky's CC
    books for CC/USDCx, a USDCx book for a dollar pair, or a book in a token the venue has a USDCx book
    for, as Kora's in trUSD) is compared on that pair, or named not trading;
    a token two venues trade has its pair, or the pair is named failed."""
    e, pools = s.get("execution"), s.get("pools")
    if not isinstance(e, dict) or not isinstance(pools, dict) or _t(e) != _t(pools):
        r.skip("best execution and pools.json are not from one tick", "coverage:execution")
        return
    pairs = {p.get("key"): p for p in e.get("pairs") or []}
    failed = {x.get("key") for x in e.get("pairs_failed") or []} | set((s.get("summary") or {}).get("pairs_failed") or [])
    still = {(x.get("venue"), x.get("pair")) for x in pools.get("not_trading") or []}
    want: dict[str, set[str]] = {}
    for k, vs in (pools.get("pools") or {}).items():
        want[k] = {v for v, p in vs.items() if (v, f"CC/{p.get('token')}") not in still}
    for b in ((pools.get("books") or {}).get("CC") or {}).values():
        if b.get("bids") and b.get("asks") and (b.get("venue"), "CC/USDCx") not in still:
            want.setdefault("USDCX", set()).add(b.get("venue"))
    def in_dollars(b: dict) -> bool:
        return bool({b.get("quote"), b.get("counts_as")} & set(DOLLARS) and b.get("bids") and b.get("asks"))
    for k, books in (pools.get("books") or {}).items():
        if k != "CC":  # a book with an empty side is no market (model.book_hop)
            want[f"{k}:USD"] = {b.get("venue") for b in books.values() if in_dollars(b) or (
                b.get("bids") and b.get("asks") and any(x.get("venue") == b.get("venue") and in_dollars(x) for x in (
                    (pools.get("books") or {}).get(b.get("quote")) or {}).values()))}
    for key, venues in sorted(want.items()):
        p = pairs.get(key)
        if p is None:
            if len(venues) >= 2 and key not in failed:
                r.add(f"coverage:execution_pair:{key}", f"The {key.replace(':USD', ' against dollars')} pair in best execution",
                      "not in the table", f"compared: {', '.join(sorted(venues))} each have a market for it",
                      "api/v1/execution.json")
            continue
        named = set(p.get("venues") or []) | set(p.get("not_trading") or {})
        for v in sorted(venues):
            r.count("in_execution")
            if v not in named:
                r.add(f"coverage:execution:{key}:{v}", f"{v.capitalize()} on {p.get('symbol', key)}"
                      f"{' against dollars' if p.get('kind') == 'usd' else ''} in best execution",
                      "not compared and not named as not trading", f"compared: it has a market for it ({key})",
                      "api/v1/execution.json")
        for row in p.get("rows") or []:
            gone = set(p.get("venues") or []) - set(row.get("out") or {})
            if gone:
                r.add(f"coverage:execution_row:{key}", f"Best execution's {key} rows",
                      f"the ${row.get('size_usd'):,} {row.get('side')} row has no figure for {', '.join(sorted(gone))}",
                      "every venue the pair compares, with null where it cannot fill", "api/v1/execution.json")
                break


def _tables_coverage(s: dict, r: Result) -> None:
    """Every venue's pool and book in pools.json is in its token's row of the tokens table, in the
    pools table (pools), and a venue with a direct USDCx market for a token is in its exit row."""
    pools, tokens, lp, ex = s.get("pools"), s.get("tokens"), s.get("lp"), s.get("exit")
    if not isinstance(pools, dict):
        r.skip("pools.json is not there", "coverage:tables")
        return
    sm = s.get("summary") or {}
    failed = set(sm.get("sections_failed") or [])
    if isinstance(tokens, dict) and _t(tokens) == _t(pools):
        by = {x.get("key"): x for x in tokens.get("tokens") or []}
        need: dict[str, set[str]] = {}
        for k, vs in (pools.get("pools") or {}).items():
            need.setdefault(k, set()).update(vs)
        for k, books in [*(pools.get("books") or {}).items(), *(pools.get("pegged_books") or {}).items()]:
            if k != "CC":
                need.setdefault(k, set()).update(b.get("venue") for b in books.values())
        for k, vs in sorted(need.items()):
            row = by.get(k)
            if row is None:
                if f"tokens:{k}" not in failed:
                    r.add(f"coverage:tokens:{k}", f"{k} in the tokens table", "not listed",
                          f"listed: {', '.join(sorted(vs))} trade it", "api/v1/tokens.json")
                continue
            for v in sorted(vs - set(row.get("venues") or {})):
                r.add(f"coverage:tokens:{k}:{v}", f"{v.capitalize()} in {row.get('symbol', k)}'s row of the tokens table",
                      "not listed", "listed with its price and liquidity: pools.json has its market",
                      "api/v1/tokens.json")
            r.count("in_tokens", len(vs))
    if isinstance(lp, dict) and _t(lp) == _t(pools):
        have = {(x.get("venue"), x.get("pair")) for x in lp.get("pools") or []}
        for k, vs in (pools.get("pools") or {}).items():
            for v, p in vs.items():
                r.count("in_lp")
                if (v, f"CC/{p.get('token')}") not in have:
                    r.add(f"coverage:lp:{v}:{k}", f"{v.capitalize()}'s CC/{p.get('token')} pool in the pools table",
                          "not listed", "listed with its liquidity: pools.json has its reserves", "api/v1/lp.json")
    if isinstance(ex, dict) and _t(ex) == _t(pools):
        markets = _markets(pools, exit_view=True)
        rows = {x.get("key"): x for x in ex.get("tokens") or []}
        for k, row in rows.items():
            for v, ms in markets.items():
                if not any({m["a"], m["b"]} == {k, "USDCX"} for m in ms):
                    continue
                r.count("in_exit")
                if v not in (row.get("venues") or []):
                    r.add(f"coverage:exit:{k}:{v}", f"{v.capitalize()} in {row.get('symbol', k)}'s exit row",
                          "not listed", f"listed: it has a {k}/USDCx market", "api/v1/exit.json")


def _pages_coverage(s: dict, r: Result, VENUES: list[dict], rows: dict) -> None:
    if "pages" not in s:
        r.skip("no web root here: venue pages not checked", "coverage:pages")
        return
    pages, index = set(s.get("pages") or []), s.get("venues_index") or ""
    published = ((s.get("published") or {}).get("venues") or {}) if isinstance(s.get("published"), dict) else {}
    sm = s.get("summary") if isinstance(s.get("summary"), dict) else {}
    stale = {k for k in (sm.get("stale_feeds") or {}) if ":" not in k}  # a venue's whole feed, not one book
    for venue in VENUES:
        if venue["rows"][0] not in rows:
            continue  # facts() builds no page for a venue the table does not list
        slug, name = venue["slug"], venue["name"]
        r.count("in_pages")
        state = (s.get("page_state") or {}).get(slug)
        down = rows[venue["rows"][0]].get("status") not in LIVE or venue["rows"][0] in stale
        if state is not None and down:
            # a venue we are not reading: its kept page must not say it is live, nor that it traded nothing
            if state["live"]:
                r.add(f"coverage:page_live:{slug}", f"{name}'s page while we are not reading it", "says Live",
                      "says Not read, since when and why", f"venues/{slug}/index.html")
            if state["zero_volume"]:
                r.add(f"coverage:page_zero:{slug}", f"{name}'s 24h volume on its page while we are not reading it",
                      "$0.00", "unknown, never 0", f"venues/{slug}/index.html")
        if slug not in pages:
            r.add(f"coverage:page:{slug}", f"{name}'s venue page", "missing", f"venues/{slug}/index.html",
                  "the site's venue pages")
        elif f'href="/venues/{slug}/"' not in index:
            r.add(f"coverage:venues_index:{slug}", f"{name} on the venues page", "not linked",
                  f"a link to /venues/{slug}/", "venues/index.html")
        if slug not in published:
            r.add(f"coverage:published:{slug}", f"{name}'s card figures", "not recorded",
                  "recorded by the publish guard (the cross-check reads them)", "venues/published.json")


# === 2b. the venue pages' Overview ===============================================================
# Each venue page's Overview (venue_overview.py, from 30 Nov 2026) carries its figures as a JSON block.
# They are held against what the API publishes for the same thing, in the same tick: the 24h volume and
# its share against venues.json, the depth and the count of $1K markets worked out again here from
# pools.json's books and lp.json's pools (code of its own, as the recompute below), the seven days
# against the volume ledger, the liquidity bar's parts against its total, and the shares of every page
# against 100%.

AMM_1PCT = math.sqrt(1.01) - 1  # a pool's dollars within 1% of mid per dollar of liquidity (x*y=k)


def _book_depth_1pct(b: dict) -> float | None:
    """Dollars within 1% of a published book's own mid (halfway between the best bid and ask), both
    sides, a side the book marks as over supply left out. None for a one-sided book."""
    try:
        bids = [(float(p), float(q)) for p, q in b.get("bids") or []]
        asks = [(float(p), float(q)) for p, q in b.get("asks") or []]
    except (TypeError, ValueError):
        return None
    if not bids or not asks:
        return None
    over = set(b.get("over_supply") or [])
    mid = (max(p for p, _ in bids) + min(p for p, _ in asks)) / 2
    d = 0.0
    if "bids" not in over:
        d += sum(p * q for p, q in bids if p >= mid * 0.99)
    if "asks" not in over:
        d += sum(p * q for p, q in asks if p <= mid * 1.01)
    return d * float(b.get("quote_usd") or 1)


def _kept_books(pools: dict | None) -> dict[str, set]:
    """The order books our figures are made of, by venue (pools.json)."""
    out: dict[str, set] = {}
    pools = pools or {}
    for bs in [*(pools.get("books") or {}).values(), *(pools.get("pegged_books") or {}).values()]:
        for x in bs.values():
            out.setdefault(x.get("venue"), set()).add(x.get("symbol"))
    return out


def _unread_usd(row: dict, kept: dict[str, set]) -> float:
    """The 24h volume of a book venue's markets whose book is in none of our figures."""
    have = kept.get(row.get("id"))
    if not have:  # Temple's too since 31 Dec 2026: with its SBC/USDC book empty (case d1) the share was right and called wrong
        return 0.0
    return sum(x for k, x in (row.get("markets_24h_usd") or {}).items() if (x or 0) > 0 and k not in have and not _closed(k, have))


def _closed(market: str, read: set) -> bool:
    """A dollar market whose token now trades there in the other dollar (Temple's CC/USDCx since 29 Dec 2026,
    now CC/USDC): the last day of its volume is no unread book."""
    base, _, quote = market.partition("/")
    return quote.upper() in ("USDC", "USDCX") and any(
        s != market and s.partition("/")[0] == base and s.partition("/")[2].upper() in ("USDC", "USDCX") for s in read)


def _venue_depths(pools: dict, lp: dict, venues: dict | None = None, usd: dict | None = None) -> tuple[dict, dict, dict, dict]:
    """Per venue row id: dollars within 1% of mid (books and pools), markets, markets with $1K or more
    within 1% of mid, and the figure its by-token bar splits (book depth plus pool reserves). The rule of
    1 Dec 2026, as the Overview has it: a pool not trading has no depth and is not deep, and a venue's
    book markets we do not read (in its 24h report, ``venues``) count among its markets. ``usd`` is each
    token's price, which values a V7 pool's depth."""
    depth: dict[str, float] = {}
    n: dict[str, int] = {}
    k1: dict[str, int] = {}
    whole: dict[str, float] = {}
    read: dict[str, set] = {}
    for mk in [*(pools.get("books") or {}).values(), *(pools.get("pegged_books") or {}).values()]:
        for b in (mk or {}).values():
            d = _book_depth_1pct(b)
            if d is None:
                continue
            v = b.get("venue")
            read.setdefault(v, set()).add(b.get("symbol"))
            depth[v], n[v], k1[v] = depth.get(v, 0.0) + d, n.get(v, 0) + 1, k1.get(v, 0) + (d >= 1000)
            whole[v] = whole.get(v, 0.0) + d
    cl = {(o.get("venue"), str(o.get("pair")).upper()): o for o in pools.get("cl_pools") or []}
    for kind in ("pools", "unpriced_pools", "other_pools"):
        for p in lp.get(kind) or []:
            if p.get("tvl_usd") is None:
                continue
            v, tvl = p.get("venue"), float(p["tvl_usd"])
            d = 0.0 if p.get("not_trading_since") else tvl * AMM_1PCT
            if d and p.get("version"):  # a V7 pool's depth is not a share of what it holds
                o = cl.get((v, str(p.get("pair")).upper()))
                d = cl_depth_1pct(o, (usd or {}).get(o["b"])) if o else float(p.get("depth_1pct_usd") or 0)
            depth[v], n[v], k1[v] = depth.get(v, 0.0) + d, n.get(v, 0) + 1, k1.get(v, 0) + (d >= 1000)
            whole[v] = whole.get(v, 0.0) + tvl
    for row in (venues or {}).get("venues") or []:
        v = row.get("id")
        if v in read:
            n[v] += sum(1 for k, x in (row.get("markets_24h_usd") or {}).items()
                        if k not in read[v] and (x or 0) > 0 and not _closed(k, read[v]))
    return depth, n, k1, whole


def _same(a: float | None, b: float | None, rel: float = 1e-6, absolute: float = 0.011) -> bool:
    return (a is None) == (b is None) and (a is None or _close(a, b, rel, absolute))


# a page picks up a newly written ledger at its next tick; past this it is built from an old one
LEDGER_PICKUP_S = 900
# the ledger is rewritten at 00:20 and 06:20 UTC: past this no run has written it for a whole day
LEDGER_MAX_AGE_S = 26 * 3600


def _seven_days(sp: dict, slug: str, name: str, where: str, vol: dict, ledger: dict, t: int | None,
                r: Result) -> None:
    """A page's 7-day figure against the published ledger it says it was built from (``ledger_t``): the
    same file, so any difference is a finding (30 Nov 2026: worked out from the day records every tick,
    the figure left the ledger's whenever the records were revised or missing between its runs). A page
    built without the ledger while one is published, or from one older than the published by more than
    a few ticks, is a finding too; a page that has not yet had its tick since a new ledger waits."""
    led_t = _t(vol) if vol.get("by_day") else None
    pt = sp.get("ledger_t")
    if led_t is None:
        r.count("skipped_7d")  # no published ledger to hold it against
        return
    what = f"{name}'s 7-day spot volume in its Overview"
    if pt is None:
        r.add(f"overview:ledger:{slug}", what, "worked out from the day records, no ledger read",
              f"the published volume ledger's (written {_stamp(led_t)}), as on the weekly page", where,
              hold_s=COLLECTOR_HOLD_S)
        return
    if pt != led_t:
        if pt < led_t and t is not None and t - led_t > LEDGER_PICKUP_S:
            r.add(f"overview:ledger_stale:{slug}", what, f"from the ledger written {_stamp(pt)}",
                  f"from the ledger written {_stamp(led_t)}, published since", where)
        else:
            r.count("skipped_7d")  # a ledger written since this page's tick: its next tick reads it
        return
    days = sp.get("days_7d") or []
    held = ledger.get(slug) or {}
    want = sum(held[x] for x in days) if len(days) == 7 and all(held.get(x) is not None for x in days) else None
    r.count("compared", 2)
    if not _same(sp.get("volume_7d"), want, 1e-9, 0.011):
        a, b = money_pair(sp.get("volume_7d"), want)
        r.add(f"overview:volume_7d:{slug}", what, a,
              f"{b}, the volume ledger's same seven days" if want is not None
              else "nothing: the ledger has no figure for one of the seven days", where + " against api/v1/volume.json")
    last7 = [d.get("t") for d in (vol.get("by_day") or [])[-7:]]
    if days != last7:
        r.add(f"overview:days_7d:{slug}", f"The seven days of {name}'s 7-day spot volume",
              f"{_day(days[0])} to {_day(days[-1])}" if days else "none",
              f"{_day(last7[0])} to {_day(last7[-1])}, the ledger's last seven" if last7 else "the ledger's last seven",
              where)


def check_overview(s: dict) -> Result:
    r = Result()
    if "overview" not in s:
        r.skip("no web root here: the venue pages' Overview not checked", "overview:")
        return r
    v = _doc(s, "venues", r, "overview:")
    if v is None:
        return r
    VENUES, _ = _venue_names()
    rows = {x.get("id"): x for x in v.get("venues") or []}
    t = _t(v)

    def this_tick(name: str) -> dict | None:
        d = s.get(name)
        return d if isinstance(d, dict) and "_unreadable" not in d and _t(d) == t else None

    pools, lp, perps = this_tick("pools"), this_tick("lp"), this_tick("perps")
    tokens = this_tick("tokens")
    usd = {x.get("key"): x.get("price_usd") for x in (tokens or {}).get("tokens") or []}
    depths = _venue_depths(pools, lp, v, usd | {"CC": (pools or {}).get("cc_usd")}) if pools is not None and lp is not None else None
    if depths is None:
        r.skip("pools.json or lp.json is not of the venue table's tick: the Overview's depth not checked")
    failed = set(((s.get("summary") or {}) if isinstance(s.get("summary"), dict) else {}).get("sections_failed") or [])
    vol = s.get("volume") if isinstance(s.get("volume"), dict) else {}
    ledger = {x.get("slug"): {d.get("t"): d.get("usd") for d in x.get("days") or []} for x in vol.get("venues") or []}
    spot_vals = {i: x.get("volume_24h_usd") for i, x in rows.items()
                 if x.get("kind") != "Perpetuals" and x.get("volume_24h_usd")}
    total = v.get("spot_volume_24h_usd")
    shares: dict[str, float | None] = {}
    other: list[str] = []  # pages of another tick: not compared this run
    for venue in VENUES:
        slug, name, rid = venue["slug"], venue["name"], venue["rows"][0]
        row = rows.get(rid)
        if not row or row.get("status") not in LIVE or slug not in (s.get("pages") or []):
            continue  # no page written this tick: the coverage check's (a venue down keeps its last page)
        d = s["overview"].get(slug)
        where = f"venues/{slug}/index.html, the Overview"
        if d is None or "_unreadable" in d:
            mt = (s.get("page_mtime") or {}).get(slug)
            if f"overview:{slug}" in failed or "overview" in failed:
                continue  # the collector's own field says so (the collector check)
            if d is not None or (mt is not None and t is not None and mt >= t):
                r.add(f"overview:missing:{slug}", f"The Overview on {name}'s page",
                      "missing" if d is None else d["_unreadable"], "on every venue page", where,
                      hold_s=COLLECTOR_HOLD_S)
            continue
        r.count("in_overview")
        if d.get("t") != t:  # held by the publish guard, or another tick's page: not compared, and said so
            pt = d.get("t")
            other.append(f"{name} ({_stamp(pt) if isinstance(pt, int | float) else 'no time'})")
            continue
        sp = d.get("spot")
        if sp is not None:
            r.count("compared", 3)
            want = row.get("volume_24h_usd")
            if not _same(sp.get("volume_24h"), want):
                a, b = money_pair(sp.get("volume_24h"), want)
                r.add(f"overview:volume_24h:{slug}", f"{name}'s 24h volume in its Overview", a,
                      f"{b}, its row in the venue table of the same tick", where)
            share = want / total if want and total else None
            # no share and no place while a venue not read may hold more than it (gaps.hides, as the pages do)
            hidden = gaps.hides((s.get("venues") or {}).get("not_read"), rid, "volume", t, want)
            if hidden:
                share = None
            shares[slug] = sp.get("share")
            if not _same(sp.get("share"), share, 1e-9, 1e-9):
                r.add(f"overview:share:{slug}", f"{name}'s share of spot volume in its Overview",
                      "nothing" if sp.get("share") is None else f"{sp['share']:.2%}",
                      "nothing" if share is None else f"{share:.2%}, its 24h volume over the spot total",
                      where)
            if want and spot_vals:
                rank = None if hidden else 1 + sum(x >= want for i, x in spot_vals.items() if i != rid)
                if (sp.get("share_rank"), sp.get("share_n")) != (rank, len(spot_vals)):
                    r.add(f"overview:share_rank:{slug}", f"{name}'s rank by spot volume in its Overview",
                          f"#{sp.get('share_rank')} of {sp.get('share_n')}", f"#{rank} of {len(spot_vals)}", where)
            if depths is not None:
                depth, n, k1, whole = depths
                r.count("compared", 2)
                if not _same(sp.get("depth_1pct"), depth.get(rid) or None, 1e-6, 0.05):
                    a, b = money_pair(sp.get("depth_1pct"), depth.get(rid))
                    r.add(f"overview:depth:{slug}", f"{name}'s depth within 1% of mid in its Overview", a,
                          f"{b}, from the books in pools.json and the pools in lp.json", where)
                if (sp.get("markets_1k"), sp.get("markets")) != ((k1.get(rid), n.get(rid)) if n.get(rid) else (None, None)):
                    r.add(f"overview:markets_1k:{slug}", f"{name}'s markets with $1K or more in its Overview",
                          f"{sp.get('markets_1k')} of {sp.get('markets')}", f"{k1.get(rid)} of {n.get(rid)}", where)
                split = d.get("split")
                if split is not None:
                    r.count("compared", 2)
                    parts = sum((split.get("parts") or {}).values())
                    if not _close(parts, split.get("total") or 0, 1e-9, 0.011):
                        a, b = money_pair(split.get("total"), parts)
                        r.add(f"overview:split_sum:{slug}", f"{name}'s liquidity by token", a,
                              f"{b}, the sum of its parts", where)
                    if not _close(split.get("total") or 0, whole.get(rid) or 0, 1e-6, 0.05):
                        a, b = money_pair(split.get("total"), whole.get(rid))
                        r.add(f"overview:split_total:{slug}", f"{name}'s liquidity by token, its total", a,
                              f"{b}, its books' depth and its pools' liquidity as published", where)
                    shown = [float(x.rstrip("%")) for x in (split.get("shown") or {}).values()]
                    if shown and abs(sum(shown) - 100) > 0.05 * len(shown) + 1e-9:
                        r.add(f"overview:split_shares:{slug}", f"{name}'s liquidity by token, the shares printed",
                              f"{sum(shown):.1f}% in all", "100%, each share rounded", where)
            _seven_days(sp, slug, name, where, vol, ledger, t, r)
        pp = d.get("perps")
        if pp is not None and perps is not None:
            pid = next((i for i in venue["rows"] if (rows.get(i) or {}).get("kind") == "Perpetuals"), None)
            ms = [x for x in perps.get("markets") or [] if x.get("venue") == pid]
            vols = [x["turnover_24h_usd"] for x in ms if x.get("turnover_24h_usd") is not None]
            if (rows.get(pid) or {}).get("volume_doubt"):  # what is counted for the venue, its markets listed now or not
                vols = [x for x in [rows[pid].get("volume_24h_usd")] if x is not None]
            ois = [x["open_interest_usd"] for x in ms if x.get("open_interest_usd") is not None]
            r.count("compared", 2)
            if not _same(pp.get("volume_24h"), sum(vols) if vols else None):
                a, b = money_pair(pp.get("volume_24h"), sum(vols) if vols else None)
                r.add(f"overview:perp_volume:{slug}", f"{name}'s 24h perps volume in its Overview", a,
                      f"{b}, its markets in perps.json", where)
            if not _same(pp.get("open_interest"), sum(ois) if ois else None):
                a, b = money_pair(pp.get("open_interest"), sum(ois) if ois else None)
                r.add(f"overview:open_interest:{slug}", f"{name}'s open interest in its Overview", a,
                      f"{b}, its markets in perps.json", where)
    led_t = _t(vol) if vol.get("by_day") else None
    if led_t is not None and t is not None and t - led_t > LEDGER_MAX_AGE_S:
        r.add("overview:ledger_age", "The volume ledger every venue page's 7 days and daily bars come from",
              f"written {_stamp(led_t)}", "rewritten after each UTC day closes (weekly.py, 00:20 and 06:20 UTC)",
              "api/v1/volume.json")
    if other:
        # no finding about the Overview can be judged without the page it is about, and the shares need
        # every page: what stood before this run stands, none is told as cleared (8 Dec 2026: 3 of 21
        # hourly runs compared 49 figures instead of 61 and said nothing)
        r.count("not_compared", len(other))
        r.skip(f"the Overview of {', '.join(other)} is not of the venue table's tick ({_stamp(t)}): not compared",
               "overview:")
    with_volume = {venue["slug"] for venue in VENUES if venue["rows"][0] in spot_vals}
    if shares and with_volume <= set(shares) and all(shares[x] is not None for x in with_volume):
        r.count("compared")
        added = sum(shares[x] for x in with_volume)
        if abs(added - 1) > 1e-6:
            r.add("overview:shares", "The venue pages' shares of spot volume", f"{added:.4%} in all",
                  "100%: every spot venue with a 24h figure, each its volume over the total",
                  "venues/*/index.html, the Overview")
    return r


# === 3. recompute ================================================================================
# Written from the venues' formulas, as the 30 Nov 2026 audit's recompute.py and recompute2.py were:
# nothing here imports model.py or cantonvenues. Decimal at 40 digits in a context of its own.

CTX = Context(prec=40)


def _D(x) -> Decimal:
    return Decimal(str(x))


def amm_out(formula: str | None, rin: Decimal, rout: Decimal, amount: Decimal, fee: Decimal) -> Decimal | None:
    """A constant-product pool's output. Cantex and the plain pools take the fee off what goes in, ``fee_out``
    off what comes out;
    Tradecraft charges half its fee on each leg (SOURCES.md, its engine matched to ~1e-16)."""
    if rin <= 0 or rout <= 0 or amount <= 0:
        return None
    if formula in ("cantex", "cp"):
        n = CTX.multiply(amount, 1 - fee)
        return CTX.divide(CTX.multiply(rout, n), rin + n)
    if formula == "fee_out":
        return CTX.multiply(CTX.divide(CTX.multiply(rout, amount), rin + amount), 1 - fee)
    if formula == "tradecraft":
        leg = 1 - fee / 2
        n = CTX.multiply(amount, leg)
        return CTX.divide(CTX.multiply(leg * rout, n), rin + n)
    return None


def walk_sell(bids: list, qty: Decimal, fee: Decimal) -> Decimal | None:
    """Sell ``qty`` of the base into the bids, as listed: quote received after the taker fee, None
    when the book runs out."""
    got, left = Decimal(0), qty
    for price, size in bids:
        price, size = _D(price), _D(size)
        take = min(left, size)
        got = CTX.add(got, CTX.multiply(take, price))
        left = CTX.subtract(left, take)
        if left <= 0:
            return CTX.multiply(got, 1 - fee)
    return None


def walk_buy(asks: list, spend: Decimal, fee: Decimal) -> Decimal | None:
    """Spend ``spend`` of the quote on the asks, as listed: base received after the taker fee."""
    got, left = Decimal(0), spend
    for price, size in asks:
        price, size = _D(price), _D(size)
        take = min(left, CTX.multiply(size, price))
        got = CTX.add(got, CTX.divide(take, price))
        left = CTX.subtract(left, take)
        if left <= 0:
            return CTX.multiply(got, 1 - fee)
    return None


# Tradecraft's V7 pools (26 Dec 2026): liquidity that differs by price range. Worked out here as one
# constant-product pool per range (virtual reserves L/s and L*s), where the site adds up square roots.

def _cl_segments(o: dict, sell_a: bool) -> list[tuple[Decimal, Decimal, Decimal]]:
    """The way the price moves when ``sell_a`` goes in: per range (virtual reserve in, virtual reserve out,
    the most it takes after fees), nearest the price first."""
    s0 = _D(o["sqrt_price"])
    base = CTX.sqrt(Decimal("1.0001"))
    ticks = sorted((int(t), _D(n)) for t, n in o["ticks"])
    segs, active = [], Decimal(0)
    for (t, net), (t2, _) in zip(ticks, ticks[1:]):
        active = CTX.add(active, net)
        lo, hi = CTX.power(base, t), CTX.power(base, t2)
        if active <= 0 or (hi <= s0 if not sell_a else lo >= s0):
            continue
        s = max(lo, min(hi, s0))
        x, y = CTX.divide(active, s), CTX.multiply(active, s)
        end = lo if sell_a else hi
        segs.append((x, y, CTX.subtract(CTX.divide(active, end), x)) if sell_a
                    else (y, x, CTX.subtract(CTX.multiply(active, end), y)))
    return segs[::-1] if sell_a else segs


def _cl_fees(o: dict, sell_a: bool) -> tuple[Decimal, Decimal]:
    """(what is kept of the input, what is kept of the output): the swap fee is on the input, the extra
    fee on whichever side its token is."""
    extra = 1 - _D(o.get("extra_fee") or 0)
    on_input = o.get("extra_fee_in") == (o["a"] if sell_a else o["b"])
    return CTX.multiply(1 - _D(o["fee"]), extra if on_input else 1), Decimal(1) if on_input else extra


def cl_take(o: dict, frm: str, amount: Decimal) -> tuple[Decimal, Decimal]:
    """(how much of ``amount`` the pool takes, what comes out)."""
    sell_a = frm == o["a"]
    keep_in, keep_out = _cl_fees(o, sell_a)
    left, got = CTX.multiply(amount, keep_in), Decimal(0)
    for rin, rout, most in _cl_segments(o, sell_a):
        n = min(left, most)
        got = CTX.add(got, CTX.divide(CTX.multiply(rout, n), CTX.add(rin, n)))
        left = CTX.subtract(left, n)
        if left <= 0:
            return amount, CTX.multiply(got, keep_out)
    # filled in part: the extra fee is charged on top of what went in, not inside it
    used = CTX.divide(CTX.subtract(CTX.multiply(amount, keep_in), left), 1 - _D(o["fee"]))
    on_top = 1 + _D(o.get("extra_fee") or 0) if keep_out == 1 else Decimal(1)
    return CTX.multiply(used, on_top), CTX.multiply(got, keep_out)


def cl_needs(o: dict, frm: str, out: Decimal) -> Decimal | None:
    """What the pool needs from ``frm`` to give ``out``; None when it cannot."""
    sell_a = frm == o["a"]
    keep_in, keep_out = _cl_fees(o, sell_a)
    left, need = CTX.divide(out, keep_out), Decimal(0)
    for rin, rout, most in _cl_segments(o, sell_a):
        gives = CTX.divide(CTX.multiply(rout, most), CTX.add(rin, most))
        if left <= gives:
            need = CTX.add(need, CTX.divide(CTX.multiply(left, rin), CTX.subtract(rout, left)))
            return CTX.divide(need, keep_in)
        left, need = CTX.subtract(left, gives), CTX.add(need, most)
    return None


def cl_depth_1pct(o: dict, b_usd: float | None = None) -> float:
    """Dollars such a pool trades within 1% of its price, both ways: what is paid in to move it that far,
    token a at the pool's own price. ``b_usd`` prices token b; without it, ``usd`` over what it holds."""
    s0 = float(o["sqrt_price"])
    paid = 0.0
    for sell_a in (True, False):
        stop = math.sqrt(1.01) * (1 / s0 if sell_a else s0)  # the root of the price of what comes out, 1% up
        for rin, rout, most in _cl_segments(o, sell_a):
            liq = math.sqrt(float(rin) * float(rout))
            at = float(rin) / liq
            paid += liq * max(0.0, min(at + float(most) / liq, stop) - at) * (s0 * s0 if sell_a else 1.0)
    if b_usd:
        return paid * float(b_usd)
    held = float(o["holds_a"]) * s0 * s0 + float(o["holds_b"])
    return paid * float(o["usd"]) / held if held else 0.0


def swap(m: dict, frm: str, amount: Decimal) -> Decimal | None:
    """One market, from ``frm`` to its other token."""
    if m["kind"] == "cl":
        took, got = cl_take(m["pool"], frm, amount)
        return got if took >= amount else None
    if m["kind"] == "book":
        b, fee = m["book"], _D(m["book"].get("fee") or 0)
        return walk_sell(b.get("bids") or [], amount, fee) if frm == m["a"] else walk_buy(b.get("asks") or [], amount, fee)
    ra, rb = _D(m["ra"]), _D(m["rb"])
    rin, rout = (ra, rb) if frm == m["a"] else (rb, ra)
    return amm_out(_fee_side(m.get("formula"), frm), rin, rout, amount, _D(m.get("fee") or 0))


def _fee_side(formula: str | None, frm: str) -> str | None:
    """Supanova's pools take the fee on the CC side: off what goes in when CC is sold, else off what comes out."""
    return formula if formula != "cp_cc" else "cp" if frm == "CC" else "fee_out"


def _hop(markets: list[dict], a: str, b: str) -> list[dict]:
    return [m for m in markets if {m["a"], m["b"]} == {a, b}]


def _twice(combo) -> bool:
    """One order book taken for both hops: a USDC book is listed in USDC and in USDCx, and in and out of
    it is no trade."""
    names = [m["name"] for m in combo if m.get("kind") == "book"]
    return len(names) != len(set(names))


def path_outs(markets: list[dict], tokens: list[str], amount: Decimal) -> list[Decimal | None] | None:
    """Every output along ``tokens`` on one venue's markets, one per way of picking a market for each
    hop (a venue can hold two markets of one pair: Rocky's CBTC in USDCx and in USDC.B); None for an
    output that cannot fill. None when a hop has no market in pools.json at all."""
    hops = [_hop(markets, a, b) for a, b in zip(tokens, tokens[1:])]
    if not all(hops):
        return None
    outs: list[Decimal | None] = []
    for combo in itertools.product(*hops):
        if _twice(combo):
            continue
        x: Decimal | None = amount
        for frm, m in zip(tokens, combo):
            x = swap(m, frm, x)
            if x is None or x <= 0:
                x = None
                break
        outs.append(x)
    return outs


# 30 Nov 2026: best execution publishes, for a venue that cannot fill a size, what it does fill
# (``partial`` in a row). Worked out again here with walks that stop where a book does and, where a later
# market of a two-swap route runs out first, the exact inverse of the earlier market's walk or formula
# (the site finds that input by bisection: a different method on purpose).

def fill_sell(bids: list, qty: Decimal, fee: Decimal) -> tuple[Decimal, Decimal]:
    """``walk_sell`` that stops where the bids do: (base taken, quote received after the taker fee)."""
    got, took = Decimal(0), Decimal(0)
    for price, size in bids:
        price, size = _D(price), _D(size)
        take = min(CTX.subtract(qty, took), size)
        got = CTX.add(got, CTX.multiply(take, price))
        took = CTX.add(took, take)
        if took >= qty:
            break
    return took, CTX.multiply(got, 1 - fee)


def fill_buy(asks: list, spend: Decimal, fee: Decimal) -> tuple[Decimal, Decimal]:
    """``walk_buy`` that stops where the asks do: (quote spent, base received after the taker fee)."""
    got, spent = Decimal(0), Decimal(0)
    for price, size in asks:
        price, size = _D(price), _D(size)
        take = min(CTX.subtract(spend, spent), CTX.multiply(size, price))
        got = CTX.add(got, CTX.divide(take, price))
        spent = CTX.add(spent, take)
        if spent >= spend:
            break
    return spent, CTX.multiply(got, 1 - fee)


def take(m: dict, frm: str, amount: Decimal) -> tuple[Decimal, Decimal | None]:
    """(how much of ``amount`` one market takes from ``frm``, what comes out): a V4 pool takes all of it."""
    if m["kind"] == "cl":
        return cl_take(m["pool"], frm, amount)
    if m["kind"] == "book":
        b, fee = m["book"], _D(m["book"].get("fee") or 0)
        return fill_sell(b.get("bids") or [], amount, fee) if frm == m["a"] else fill_buy(b.get("asks") or [], amount, fee)
    return amount, swap(m, frm, amount)


def needs(m: dict, frm: str, out: Decimal) -> Decimal | None:
    """What one market needs from ``frm`` to give exactly ``out``: its walk or formula inverted. None
    when it cannot give that much."""
    if m["kind"] == "cl":
        return cl_needs(m["pool"], frm, out)
    if m["kind"] == "book":
        b, fee = m["book"], _D(m["book"].get("fee") or 0)
        gross, acc, need = CTX.divide(out, 1 - fee), Decimal(0), Decimal(0)
        for price, size in (b.get("bids") if frm == m["a"] else b.get("asks")) or []:
            price, size = _D(price), _D(size)
            if frm == m["a"]:  # selling the base: the quote comes from the bids
                if CTX.add(acc, CTX.multiply(price, size)) >= gross:
                    return CTX.add(need, CTX.divide(CTX.subtract(gross, acc), price))
                acc, need = CTX.add(acc, CTX.multiply(price, size)), CTX.add(need, size)
            else:  # buying the base: it comes from the asks
                if CTX.add(acc, size) >= gross:
                    return CTX.add(need, CTX.multiply(CTX.subtract(gross, acc), price))
                acc, need = CTX.add(acc, size), CTX.add(need, CTX.multiply(size, price))
        return None
    ra, rb, fee = _D(m["ra"]), _D(m["rb"]), _D(m.get("fee") or 0)
    rin, rout = (ra, rb) if frm == m["a"] else (rb, ra)
    formula = _fee_side(m.get("formula"), frm)
    leg = {"cantex": 1 - fee, "cp": 1 - fee, "tradecraft": 1 - fee / 2, "fee_out": Decimal(1)}.get(formula)
    if leg is None:
        return None
    # Tradecraft: fee on the output too; ``fee_out``: on the output alone
    o = CTX.divide(out, {"tradecraft": leg, "fee_out": 1 - fee}[formula]) if formula in ("tradecraft", "fee_out") else out
    if o >= rout:
        return None
    return CTX.divide(CTX.divide(CTX.multiply(o, rin), CTX.subtract(rout, o)), leg)


def path_most(markets: list[dict], tokens: list[str], amount: Decimal) -> list[tuple[Decimal, Decimal] | None] | None:
    """For every way along ``tokens`` (one market a hop, as ``path_outs``): (the most of ``amount`` it
    takes, what comes out of that), limited by whichever market runs out first; None for a way that
    takes nothing. None when a hop has no market in pools.json at all."""
    hops = [_hop(markets, a, b) for a, b in zip(tokens, tokens[1:])]
    if not all(hops):
        return None
    outs: list[tuple[Decimal, Decimal] | None] = []
    for combo in itertools.product(*hops):
        took, out = take(combo[0], tokens[0], amount)
        if len(combo) == 2 and out:
            took2, out2 = take(combo[1], tokens[1], out)
            if took2 < out:  # the second market runs out first: the input that brings exactly what it takes
                took = needs(combo[0], tokens[0], took2)
            out = out2
        outs.append((took, out) if took and out and took > 0 and out > 0 else None)
    return outs


def _unit_fair(p: dict, row: dict, cc: Decimal | None) -> tuple[Decimal | None, Decimal | None]:
    """(dollars one unit out is worth, what the market price returns per unit in) for a row, as best
    execution measures cost: a CC pair at its ``market_mid``, a dollar pair at the token's price."""
    side, mid = row.get("side"), p.get("market_mid")
    if p.get("kind") == "cc":
        if not (cc and mid):
            return None, None
        mid = _D(mid)
        return (CTX.divide(cc, mid), mid) if side == "sell" else (cc, CTX.divide(1, mid))
    price = next((CTX.divide(_D(x["size_usd"]), _D(x["amount_in"])) for x in p.get("rows") or []
                  if x.get("side") == "sell" and x.get("amount_in")), None)
    if price is None:
        return None, None
    return (price, CTX.divide(1, price)) if side == "buy" else (Decimal(1), price)


def _fee_point_usd(e: dict, v: str, cc: Decimal) -> Decimal | None:
    """A venue's network fee per swap in dollars, its point in the published fee table."""
    f = (e.get("network_fee") or {}).get(v) or {}
    if f.get("point") is None:
        return None
    return _D(f["point"]) * (cc if f.get("unit") == "cc" else 1)


def _recompute_partials(e: dict, p: dict, markets: dict, usdcx: Decimal, cc: Decimal, r: Result) -> None:
    """Each published partial fill against the ways along its route (``swaps``, ``via``) in pools.json:
    what it takes (``amount_in``) and returns (``out``) must be one of them. A venue published as
    filling nothing whose one market takes part of the size, worth more than its network fee, is a
    finding too: its partial is missing."""
    key, kind = p.get("key"), p.get("kind")
    token = p.get("token") or key
    bad: dict[str, str] = {}
    for row in p.get("rows") or []:
        unit, _ = _unit_fair(p, row, cc)
        for v, pub in (row.get("out") or {}).items():
            if pub is not None or v in bad:
                continue
            ms = markets.get(v) or []
            ends = _ends(kind, key, token, row, ms, usdcx)
            # a dollar buy publishes what it takes in dollars; the ways spend the dollar token
            scale_in = usdcx if kind == "usd" and row.get("side") == "buy" else Decimal(1)
            part = (row.get("partial") or {}).get(v)
            label = f"${row['size_usd']:,} {row['side']}"
            if part is None:
                fee = _fee_point_usd(e, v, cc)
                ways = [(w[0] * scale_in, w[1] * scale) for frm, to, start, scale in ends
                        for w in path_most(ms, [frm, to], start) or [] if w]
                # a way that takes the whole size is the full-fill recompute's (a fill its fee ate)
                ways = [w for w in ways if float(w[0]) < row["amount_in"] * (1 - 1e-9)]
                if unit and fee is not None and ways:
                    r.count("recomputed")
                    took, out = max(ways, key=lambda w: w[0])
                    if CTX.multiply(out, unit) - fee > Decimal("0.01"):
                        bad[v] = (f"{label}: none published, while its one market takes "
                                  f"{num(float(took))} of {num(row['amount_in'])}")
                continue
            swaps, via = part.get("swaps"), part.get("via")
            if swaps not in (1, 2) or (swaps == 2 and not via):
                r.count("skipped")
                continue
            ways = []
            for frm, to, start, scale in ends:
                ways += [(w[0] * scale_in, w[1] * scale) for w in
                         path_most(ms, [frm, to] if swaps == 1 else [frm, via, to], start) or [] if w]
            if not ways:
                r.count("skipped")
                continue
            r.count("recomputed")
            gap = min(max(abs(part["amount_in"] / float(t) - 1), abs(part["out"] / float(o) - 1)) for t, o in ways)
            if gap > RECOMPUTE_REL:
                t, o = min(ways, key=lambda w: abs(part["out"] / float(w[1]) - 1))
                bad[v] = (f"{label}: takes {num(part['amount_in'])} for {num(part['out'])}, recomputed "
                          f"{num(float(t))} for {num(float(o))}")
    for v, what in bad.items():
        r.add(f"recompute:execution_partial:{key}:{v}", f"{v.capitalize()}'s partial fills on {p.get('symbol', key)}"
              f"{' against dollars' if kind == 'usd' else ''} in best execution", what,
              "what its markets take of a size it cannot fill, recomputed from its published reserves and books",
              "api/v1/execution.json against api/v1/pools.json")


def check_recompute(s: dict) -> Result:
    r = Result()
    e, pools, tokens = s.get("execution"), s.get("pools"), s.get("tokens")
    if not all(isinstance(x, dict) for x in (e, pools, tokens)) or not (_t(e) == _t(pools) == _t(tokens)):
        r.skip("execution, pools and tokens are not from one tick: nothing recomputed", "recompute:")
        return r
    markets = _markets(pools)
    usdcx = _D(next((x["price_usd"] for x in tokens.get("tokens") or [] if x.get("key") == "USDCX"), 1) or 1)
    for p in e.get("pairs") or []:
        _recompute_pair(p, markets, usdcx, r)
        _recompute_partials(e, p, markets, usdcx, _D(pools.get("cc_usd") or 0), r)  # 30 Nov 2026
    ex = s.get("exit")
    if isinstance(ex, dict) and _t(ex) == _t(pools):
        _recompute_exit(ex, e, pools, tokens, r)
    else:
        r.skip("exit.json is not from this tick: its ladder is not recomputed", "recompute:exit")
    _recompute_liquidity(pools, s.get("lp"), r)
    return r


def _ends(kind: str, key: str, token: str, row: dict, ms: list[dict], usdcx: Decimal) -> list[tuple]:
    """(from, to, amount in, what one unit out is worth) for a row's trade on one venue. A CC pair
    trades CC and the token; a dollar pair spends or receives a dollar token valued at USDCx's price:
    USDCx, or USDC.B where the venue has a market in it (collect._dollar_routes)."""
    side, amount = row.get("side"), row.get("amount_in")
    if kind == "cc":
        return [("CC", key, _D(amount), Decimal(1)) if side == "sell" else (key, "CC", _D(amount), Decimal(1))]
    out = []
    for d in DOLLARS + tuple(x for x in DOLLAR_ALSO if any(x in (m["a"], m["b"]) for m in ms)):
        if side == "buy":
            out.append((d, token, CTX.divide(_D(row["size_usd"]), usdcx), Decimal(1)))
        else:
            out.append((token, d, _D(amount), usdcx))
    return out


def _recompute_pair(p: dict, markets: dict, usdcx: Decimal, r: Result) -> None:
    """Each venue's output on the route the row names (``swaps``, ``via``), along that route's markets
    in pools.json. Where a hop has two markets, or a dollar trade could start in USDC.B, the published
    figure must be one of the ways; a venue that cannot fill must have no single market that fills."""
    key, kind = p.get("key"), p.get("kind")
    token = p.get("token") or key
    worst: dict[str, tuple] = {}
    for row in p.get("rows") or []:
        if row.get("amount_in") is None:
            continue
        for v, pub in (row.get("out") or {}).items():
            ms = markets.get(v) or []
            ends = _ends(kind, key, token, row, ms, usdcx)
            if pub is None:
                fills = [o * scale for frm, to, start, scale in ends
                         for o in path_outs(ms, [frm, to], start) or [] if o is not None]
                r.count("recomputed")
                if fills:
                    worst.setdefault(v, (row, None, max(fills), 1.0))
                continue
            swaps, via = (row.get("swaps") or {}).get(v), (row.get("via") or {}).get(v)
            if swaps not in (1, 2) or (swaps == 2 and not via):
                r.count("skipped")
                continue
            ways, found = [], False
            for frm, to, start, scale in ends:
                outs = path_outs(ms, [frm, to] if swaps == 1 else [frm, via, to], start)
                if outs is not None:
                    found = True
                    ways += [None if o is None else o * scale for o in outs]
            if not found:
                r.count("skipped")  # a market of its route is not in pools.json
                continue
            r.count("recomputed")
            gaps = [(math.inf if o is None else abs(pub / float(o) - 1), o) for o in ways]
            gap, mine = min(gaps, key=lambda g: g[0])
            if gap > RECOMPUTE_REL and gap > (worst.get(v) or (0, 0, 0, 0))[3]:
                worst[v] = (row, pub, mine, gap)
    for v, (row, pub, mine, gap) in worst.items():
        unit = ("token" if row["side"] == "buy" else "USD") if kind == "usd" else (
            "CC" if row["side"] == "buy" else p.get("symbol", key))
        what = f"{v.capitalize()}'s ${row['size_usd']:,} {row['side']} on {p.get('symbol', key)}" + (
            " against dollars" if kind == "usd" else "")
        r.add(f"recompute:execution:{key}:{v}", f"{what} in best execution",
              num(pub) + f" {unit}" if pub is not None else "cannot fill",
              (f"{num(float(mine))} {unit}, recomputed from its published reserves and books"
               if mine is not None else "cannot fill, recomputed from its published book")
              + (f" ({gap * 1e4:,.2f} bp apart)" if pub is not None and mine is not None else ""),
              "api/v1/execution.json against api/v1/pools.json")


def _fee_usd(e: dict, key: str, v: str, swaps: int = 1, via: str | None = None) -> float | None:
    """A venue's network fee in dollars for selling ``key`` for USDCx on the route of ``swaps`` swaps
    through ``via``, as best execution published it on that pair's sell rows (the same at every size)."""
    for p in e.get("pairs") or []:
        if p.get("key") != key:
            continue
        for row in p.get("rows") or []:
            if (row.get("side") == "sell" and (row.get("swaps") or {}).get(v) == swaps
                    and (row.get("via") or {}).get(v) == via and v in (row.get("fee_usd") or {})):
                return row["fee_usd"][v]
    return None


def _recompute_exit(ex: dict, e: dict, pools: dict, tokens: dict, r: Result) -> None:
    """The share a sale keeps on a venue with one way only to USDCx (one market, or one route of two
    swaps through one market each): (USDCx out at its price, less the network fee best execution names
    for that route) over the sale. A venue with two ways, or a route best execution names no fee for,
    is skipped: the exit table does not say which way it took."""
    markets = _markets(pools, exit_view=True)
    usdcx = _D(next((x["price_usd"] for x in tokens.get("tokens") or [] if x.get("key") == "USDCX"), 1) or 1)
    for row in ex.get("tokens") or []:
        k, price = row.get("key"), row.get("price_usd")
        if not price:
            continue
        pair = "USDCX" if k == "CC" else f"{k}:USD"
        for v in row.get("venues") or []:
            ms = markets.get(v) or []
            mids = {x for m in ms for x in (m["a"], m["b"]) if k in (m["a"], m["b"]) and x != k} - {"USDCX"}
            ways = [([k, "USDCX"], 1, None)] * len(_hop(ms, k, "USDCX")) + [
                ([k, x, "USDCX"], 2, x) for x in sorted(mids) for two in itertools.product(_hop(ms, k, x), _hop(ms, x, "USDCX"))
                if not _twice(two)]
            # a USDC book's second way, on through the venue's USDC/USDCx book: with no network fee on the
            # venue the table's figure is the better of the two
            round_way = [w for w in ways if w[2] == "USDC"]
            ways = [w for w in ways if w[2] != "USDC"] or ways
            # a dollar pair's route may end in USDC.B where the venue has a market in it, with another
            # network fee (Cantex's CC/USDC.B 1.399 CC against CC/USDCx 2.0 CC); the exit table sells for
            # USDCx only: the fee is then not the one named (30 Nov 2026, $0.044 on a $1K CBTC sale)
            other_dollar = k != "CC" and any(x in (m["a"], m["b"]) for m in ms for x in DOLLAR_ALSO)
            fee = _fee_usd(e, pair, v, *ways[0][1:]) if len(ways) == 1 and not other_dollar else None
            if fee is None or (fee and round_way and round_way != ways):
                r.count("skipped", len(row.get("ladder") or []))
                continue
            for step in row.get("ladder") or []:
                usd = _D(step["usd"])
                got = max((o for w in [ways[0], *round_way[:1]] for o in path_outs(ms, w[0], CTX.divide(usd, _D(price))) or []
                           if o is not None), default=None)
                pub = (step.get("by_venue") or {}).get(v)
                r.count("recomputed")
                mine = None if got is None else max(CTX.subtract(CTX.multiply(got, usdcx), _D(fee)), Decimal(0)) / usd
                if (mine is None) != (pub is None) or (mine is not None and abs(float(mine) - pub) > EXIT_ABS):
                    r.add(f"recompute:exit:{k}:{v}", f"What a ${step['usd']:,} sale of {row.get('symbol', k)} on "
                          f"{v.capitalize()} keeps (the exit table)",
                          "cannot fill" if pub is None else f"{pub:.4%}",
                          ("cannot fill" if mine is None else f"{float(mine):.4%}")
                          + ", recomputed from its published markets and network fee",
                          "api/v1/exit.json against api/v1/pools.json")
                    break


def _recompute_liquidity(pools: dict, lp: dict | None, r: Result) -> None:
    """A CC pool's liquidity: twice its CC reserve at the CC price."""
    if not isinstance(lp, dict) or _t(lp) != _t(pools):
        return
    cc = _D(pools.get("cc_usd") or 0)
    have = {(x.get("venue"), x.get("pair")): x.get("tvl_usd") for x in lp.get("pools") or []}
    off = []
    for vs in (pools.get("pools") or {}).values():
        for v, p in vs.items():
            pub = have.get((v, f"CC/{p.get('token')}"))
            if pub is None:
                continue
            r.count("recomputed")
            mine = float(2 * _D(p.get("cc_reserve") or 0) * cc)
            if not _close(pub, mine, 1e-9, 0.011):
                off.append(f"{v} CC/{p.get('token')} {money(pub, True)} against {money(mine, True)}")
    if off:
        r.add("recompute:liquidity", "Pool liquidity in the pools table", "; ".join(off[:4]) + (" and more" if len(off) > 4 else ""),
              "twice each pool's CC reserve at the CC price, recomputed from pools.json", "api/v1/lp.json")


# === 4. consistency ==============================================================================

# fields that are amounts, prices or shares: never below zero (a premium, a change, a cost or a funding
# rate can be); a field whose values are per venue is named by its parent (``out.cantex``)
POSITIVE = ("price_usd", "liquidity_usd", "depth_1pct_usd", "tvl_usd", "total_usd", "volume_24h_usd",
            "spot_volume_24h_usd", "perp_volume_24h_usd", "turnover_24h_usd", "open_interest_usd", "usd",
            "cc_usd", "volume_30d_usd", "amount_in", "size_usd", "share", "daily", "by_day", "spark_7d",
            "market_mid", "all_venues", "best", "volume_usd", "volume_cc")
POSITIVE_PARENT = ("out", "out_net", "fee_usd", "route_usd", "by_venue", "markets_24h_usd", "mid")
CHECKED_FILES = ("summary", "venues", "tokens", "execution", "exit", "pools", "lp", "perps", "premium", "weekly", "volume")


def _walk(x, path: str, out: list) -> None:
    if isinstance(x, dict):
        for k, v in x.items():
            _walk(v, f"{path}.{k}", out)
    elif isinstance(x, list):
        for i, v in enumerate(x):
            _walk(v, f"{path}[{i}]", out)
    elif isinstance(x, float):
        out.append((path, x))


def _positive(path: str) -> bool:
    names = [x for x in re.split(r"[.\[\]]+", path) if x and not x.isdigit()]
    return names[-1] in POSITIVE or (len(names) > 1 and names[-2] in POSITIVE_PARENT)


def check_consistency(s: dict) -> Result:
    r = Result()
    sm = s.get("summary")
    if isinstance(sm, dict):
        failed = set(sm.get("sections_failed") or [])
        for name in TICK_FILES[1:]:
            d = s.get(name)
            if not isinstance(d, dict) or _t(d) is None:
                continue
            r.count("files")
            if _t(d) != _t(sm) and SECTION_FILES.get(name) not in failed:
                r.add(f"consistency:t:{name}", f"{name}.json's time", _stamp(_t(d)),
                      f"{_stamp(_t(sm))}, the tick summary.json is from (a failed section would be named there)",
                      f"api/v1/{name}.json")
        h = s.get("history")
        if isinstance(h, dict) and h.get("t") and h["t"][-1] != _t(sm):
            r.add("consistency:t:history", "The price history's last point", _stamp(h["t"][-1]),
                  f"{_stamp(_t(sm))}, the tick summary.json is from", "api/v1/history.json")
    for name in CHECKED_FILES:
        d = s.get(name)
        if not isinstance(d, dict):
            continue
        nums: list = []
        _walk(d, name, nums)
        bad = [p for p, x in nums if not math.isfinite(x)]
        neg = [p for p, x in nums if math.isfinite(x) and x < 0 and _positive(p)]
        if bad:
            r.add(f"consistency:nan:{name}", f"Numbers in {name}.json", f"not numbers at {', '.join(bad[:3])}",
                  "a number, or null where it is unknown", f"api/v1/{name}.json")
        if neg:
            r.add(f"consistency:negative:{name}", f"Amounts in {name}.json", f"below zero at {', '.join(neg[:3])}",
                  "zero or more", f"api/v1/{name}.json")
    _zeros(s, r)
    e = s.get("execution")
    pools = s.get("pools")
    if isinstance(e, dict):
        cc = (pools or {}).get("cc_usd") if isinstance(pools, dict) and _t(pools) == _t(e) else None
        for p in e.get("pairs") or []:
            _rows_consistent(p, cc, r)
            _partials_consistent(p, cc, r)  # 30 Nov 2026
    ex = s.get("exit")
    if isinstance(ex, dict):
        for row in ex.get("tokens") or []:
            _exit_consistent(row, r)
    if isinstance(pools, dict):
        _books_sorted(pools, r)
    return r


def _stamp(t) -> str:
    return "none" if t is None else datetime.fromtimestamp(t, UTC).strftime("%-d %b %H:%M:%S UTC")


def _zeros(s: dict, r: Result) -> None:
    """0 where the figure is unknown reads as "nothing traded" or "free": it must be null (Pool Party's
    frozen feed showed $0.00 traded for four weeks, to 30 Nov 2026)."""
    v = s.get("venues")
    if isinstance(v, dict):
        for x in v.get("venues") or []:
            if x.get("status") in LIVE and x.get("kind") != "Perpetuals" and x.get("volume_24h_usd") == 0:
                r.add(f"consistency:zero:venues:{x.get('id')}", f"{x.get('name')}'s 24h volume", "$0.00",
                      "null (unknown) unless the venue really traded nothing: a live venue at exactly $0 is a "
                      "counter that was not read", "api/v1/venues.json")
    t = s.get("tokens")
    if isinstance(t, dict):
        zero = [x.get("symbol") for x in t.get("tokens") or [] if x.get("price_usd") == 0]
        if zero:
            r.add("consistency:zero:tokens", "Token prices", f"$0 for {', '.join(zero[:5])}", "a price, or null",
                  "api/v1/tokens.json")
    e = s.get("execution")
    if isinstance(e, dict):
        zero = sorted({p.get("key") for p in e.get("pairs") or [] for row in p.get("rows") or []
                       for o in (row.get("out") or {}).values() if o == 0})
        if zero:
            r.add("consistency:zero:execution", "Best execution outputs", f"0 on {', '.join(zero[:5])}",
                  "null where a venue cannot fill", "api/v1/execution.json")
    w = s.get("weekly")
    if isinstance(w, dict):
        # a day marked still had no trade: the venue's own zero, and its pools never moved (weekly.stood_still)
        zero = [x.get("name") for x in w.get("venues") or []
                if sum(d == 0 for d in x.get("daily") or []) > len(x.get("still_days") or [])]
        if zero:
            r.add("consistency:zero:weekly", "Days on the weekly card", f"$0 for {', '.join(zero)}",
                  "a figure, or the venue left out (a zero counts as missing)", "api/v1/weekly.json",
                  "weekly", _t(w))
    vol = s.get("volume")
    if isinstance(vol, dict):
        zero = [x.get("name") for x in vol.get("venues") or [] if any(d.get("usd") == 0 and not d.get("still") for d in x.get("days") or [])]
        if zero:
            r.add("consistency:zero:volume", "Days in the volume ledger", f"$0 for {', '.join(zero)}",
                  "a figure, or null when the day has no record", "api/v1/volume.json")


# past a 10% loss against the market no venue is named best (the page's NO_FILL_BP; the API from 3 Dec
# 2026). Its own copy, as every figure here is checked by code that is not the pricing's
NO_BEST_PAST_BPS = 1000


def _net_cost_bps(row: dict, v: str) -> float | None:
    c, o, n = (row.get("cost_bps") or {}).get(v), (row.get("out") or {}).get(v), (row.get("out_net") or {}).get(v)
    return c if c is None or not o or n is None else (1 - (1 - c / 10_000) * n / o) * 10_000


def _argmax_ok(values: dict, named, cost=None) -> bool:
    """``named`` returns the most of ``values``; with ``cost`` (bps of a venue), it is None exactly where
    the one that returns the most would lose more than ``NO_BEST_PAST_BPS``."""
    filled = {k: x for k, x in values.items() if x is not None}
    if not filled:
        return named is None
    if cost is not None:
        top = max(filled, key=filled.get)
        ruin = (cost(top) or 0) > NO_BEST_PAST_BPS
        if named is None or ruin:
            return named is None and ruin
    return named in filled and filled[named] >= max(filled.values()) * (1 - 1e-12)


def _rows_consistent(p: dict, cc: float | None, r: Result) -> None:
    key, kind = p.get("key"), p.get("kind")
    rows = p.get("rows") or []
    mid = p.get("market_mid")
    price = next((x["size_usd"] / x["amount_in"] for x in rows if x.get("side") == "sell" and x.get("amount_in")), None)
    bad: list[str] = []
    for row in rows:
        r.count("rows")
        out, net = row.get("out") or {}, row.get("out_net") or {}
        label = f"${row.get('size_usd'):,} {row.get('side')}"
        if not _argmax_ok(out, row.get("best"), lambda v: (row.get("cost_bps") or {}).get(v)):
            bad.append(f"{label}: best {row.get('best')} does not return the most, or names a venue past a 10% loss")
        if net and not _argmax_ok(net, row.get("best_net"), lambda v: _net_cost_bps(row, v)):
            bad.append(f"{label}: best after fees {row.get('best_net')} does not return the most after fees, "
                       "or names a venue past a 10% loss")
        unnamed = row.get("best") is None or ("out_net" in row and row.get("best_net") is None)
        if unnamed and any(x is not None for x in out.values()) and not row.get("no_best"):
            bad.append(f"{label}: no best venue named and no no_best saying why")
        if any(out.get(v) is None for v in net):
            bad.append(f"{label}: a figure after fees for a venue that cannot fill")
        side = row.get("side")
        unit = fair = None
        if kind == "cc" and cc and mid:
            unit = cc / mid if side == "sell" else cc
            fair = row["amount_in"] * mid if side == "sell" else row["amount_in"] / mid
        elif kind == "usd" and price:
            unit = price if side == "buy" else 1.0
            fair = row["size_usd"] / price if side == "buy" else row["size_usd"]
        for v, o in out.items():
            if o is None:
                continue
            fee = (row.get("fee_usd") or {}).get(v)
            if unit and fee is not None and v in net and not _close(net[v], o - fee / unit, 1e-6, 1e-12):
                bad.append(f"{label}: {v}'s figure after fees is not its output less its fee")
            cost = (row.get("cost_bps") or {}).get(v)
            if fair and cost is not None:
                tol = COST_BPS + (1e4 * 1e-12 / mid if kind == "cc" and mid else 0)
                if abs((1 - o / fair) * 1e4 - cost) > tol:
                    bad.append(f"{label}: {v}'s cost {cost:.2f} bp is not its output against the market price")
    # a venue that cannot fill a size cannot fill a larger one; on one market, a larger size never costs less
    for side in ("sell", "buy"):
        seq = sorted((x for x in rows if x.get("side") == side), key=lambda x: x.get("size_usd") or 0)
        for a, b in zip(seq, seq[1:]):
            for v in set(a.get("out") or {}) & set(b.get("out") or {}):
                if a["out"][v] is None and b["out"][v] is not None:
                    bad.append(f"{side}: {v} cannot fill ${a['size_usd']:,} but fills ${b['size_usd']:,}")
                sa, sb = (a.get("swaps") or {}).get(v), (b.get("swaps") or {}).get(v)
                ca, cb = (a.get("cost_bps") or {}).get(v), (b.get("cost_bps") or {}).get(v)
                if sa == sb == 1 and ca is not None and cb is not None and cb < ca - COST_BPS - 0.01:
                    bad.append(f"{side}: {v} costs less at ${b['size_usd']:,} ({cb:.2f} bp) than at "
                               f"${a['size_usd']:,} ({ca:.2f} bp) on one market")
    if bad:
        r.add(f"consistency:execution:{key}", f"Best execution's {p.get('symbol', key)}"
              f"{' against dollars' if kind == 'usd' else ''} rows",
              "; ".join(bad[:3]) + (f"; {len(bad) - 3} more" if len(bad) > 3 else ""),
              "each row's best venue returning the most, fees and costs following from its outputs",
              "api/v1/execution.json")


def _partials_consistent(p: dict, cc: float | None, r: Result) -> None:
    """A row's partial fills (``partial``, from 30 Nov 2026) follow from the row: only for a venue whose
    ``out`` is null, part of the size and no more, ``filled_share`` that part over the size and
    ``amount_in`` that share of the row's, the figure after fees its output less its fee, its cost its
    output against the market price of the part taken. Across sizes, a venue that fills part of one
    fills no larger one whole, and takes the same at every size it cannot fill (all its markets hold)."""
    key, kind, mid = p.get("key"), p.get("kind"), p.get("market_mid")
    rows = p.get("rows") or []
    price = next((x["size_usd"] / x["amount_in"] for x in rows if x.get("side") == "sell" and x.get("amount_in")), None)
    bad: list[str] = []
    for row in rows:
        side, size = row.get("side"), row.get("size_usd") or 0
        label = f"${size:,} {side}"
        unit = per_in = None  # dollars one unit out is worth; what the market price returns per unit in
        if kind == "cc" and cc and mid:
            unit, per_in = (cc / mid, mid) if side == "sell" else (cc, 1 / mid)
        elif kind == "usd" and price:
            unit, per_in = (price, 1 / price) if side == "buy" else (1.0, price)
        for v, x in (row.get("partial") or {}).items():
            r.count("partials")
            if (row.get("out") or {}).get(v) is not None:
                bad.append(f"{label}: {v} fills the size and has a partial fill too")
                continue
            fu, share, a_in, o = (x.get(k) for k in ("filled_usd", "filled_share", "amount_in", "out"))
            if not all(isinstance(y, int | float) and math.isfinite(y) and y > 0 for y in (fu, share, a_in, o)):
                bad.append(f"{label}: {v}'s partial fill lacks a positive filled_usd, filled_share, amount_in or out")
                continue
            if fu >= size:
                bad.append(f"{label}: {v}'s partial fill of {money(fu)} is not part of the size")
            if not _close(share, fu / size, 1e-9, 1e-12):
                bad.append(f"{label}: {v}'s filled_share {share:.6f} is not {money(fu)} over the size")
            if row.get("amount_in") and not _close(a_in / row["amount_in"], share, 1e-9, 1e-12):
                bad.append(f"{label}: {v} takes {num(a_in)}, not its filled_share of {num(row['amount_in'])}")
            net, fee = x.get("out_net"), x.get("fee_usd")
            if net is not None and net <= 0:
                bad.append(f"{label}: {v}'s partial fill keeps nothing after its network fee")
            if unit and fee is not None and net is not None and not _close(net, o - fee / unit, 1e-6, 1e-12):
                bad.append(f"{label}: {v}'s partial fill after fees is not its output less its fee")
            if per_in and x.get("cost_bps") is not None:
                tol = COST_BPS + (1e4 * 1e-12 / mid if kind == "cc" and mid else 0)
                if abs((1 - o / (a_in * per_in)) * 1e4 - x["cost_bps"]) > tol:
                    bad.append(f"{label}: {v}'s partial cost {x['cost_bps']:.2f} bp is not its output against "
                               "the market price of the part it takes")
    for side in ("sell", "buy"):
        seq = sorted((x for x in rows if x.get("side") == side), key=lambda x: x.get("size_usd") or 0)
        for i, a in enumerate(seq):
            for v, x in (a.get("partial") or {}).items():
                for b in seq[i + 1:]:
                    if (b.get("out") or {}).get(v) is not None:
                        bad.append(f"{side}: {v} fills part of ${a['size_usd']:,} but all of ${b['size_usd']:,}")
                        break
                    y = (b.get("partial") or {}).get(v)
                    if y and isinstance(y.get("amount_in"), int | float) and isinstance(x.get("amount_in"), int | float) \
                            and not _close(y["amount_in"], x["amount_in"], 1e-9, 1e-12):
                        bad.append(f"{side}: {v} takes {num(x['amount_in'])} of ${a['size_usd']:,} but "
                                   f"{num(y['amount_in'])} of ${b['size_usd']:,}, both past what its markets hold")
                        break
    if bad:
        r.add(f"consistency:execution_partial:{key}", f"Best execution's partial fills on {p.get('symbol', key)}"
              f"{' against dollars' if kind == 'usd' else ''}",
              "; ".join(bad[:3]) + (f"; {len(bad) - 3} more" if len(bad) > 3 else ""),
              "a partial fill only where a venue cannot fill the size, less than the size, its share, fee and "
              "cost following from it, and the same at every larger size", "api/v1/execution.json")


def _exit_consistent(row: dict, r: Result) -> None:
    bad = []
    ladder = sorted(row.get("ladder") or [], key=lambda x: x.get("usd") or 0)
    for step in ladder:
        r.count("rows")
        by = step.get("by_venue") or {}
        kept = [x for x in by.values() if x is not None]
        if not _argmax_ok(by, step.get("best_venue"), lambda v: (1 - (by.get(v) or 0)) * 10_000) or (
                step.get("best_venue") and not _close(step.get("best") or 0, by.get(step["best_venue"]) or 0, 0, 1e-9)) or (
                kept and not _close(step.get("best") or 0, max(kept), 0, 1e-9)):
            bad.append(f"${step.get('usd'):,}: the best venue does not keep the most, or is named past a 10% loss")
        if kept and step.get("best_venue") is None and not step.get("no_best"):
            bad.append(f"${step.get('usd'):,}: no best venue named and no no_best saying why")
    for a, b in zip(ladder, ladder[1:]):
        for v in set(a.get("by_venue") or {}) & set(b.get("by_venue") or {}):
            if a["by_venue"][v] is None and b["by_venue"][v] is not None:
                bad.append(f"{v} cannot sell ${a['usd']:,} but sells ${b['usd']:,}")
    cap = row.get("capacity_usd") or {}
    bands = sorted(cap, key=lambda b: int(re.sub(r"\D", "", b) or 0))
    for lo, hi in zip(bands, bands[1:]):
        for v, x in (cap[lo].get("by_venue") or {}).items():
            y = (cap[hi].get("by_venue") or {}).get(v)
            if y is not None and x > y + 0.01:
                bad.append(f"{v} sells more within {lo} than within {hi}")
    for b in bands:
        by = cap[b].get("by_venue") or {}
        if not _close(sum(by.values()), cap[b].get("all_venues") or 0, 0, 0.01 * max(len(by), 1)):
            bad.append(f"the {b} total is not the sum of its venues")
        # past a venue's capacity (a ladder size on the capacity grid), the share is under the band
        floor = 1 - int(re.sub(r"\D", "", b) or 0) / 100
        for v, c in by.items():
            if (cap[b].get("limited_by") or {}).get(v) == "grid":
                continue
            for step in ladder:
                s_ = (step.get("by_venue") or {}).get(v)
                if step["usd"] in (1_000, 10_000, 100_000, 1_000_000) and step["usd"] > c * 1.001 and s_ is not None \
                        and s_ > floor + 1e-6:
                    bad.append(f"{v} keeps {s_:.2%} of ${step['usd']:,}, past its {b} capacity of {money(c)}")
    if bad:
        r.add(f"consistency:exit:{row.get('key')}", f"{row.get('symbol', row.get('key'))}'s exit row",
              "; ".join(bad[:3]) + (f"; {len(bad) - 3} more" if len(bad) > 3 else ""),
              "the best venue keeping the most, larger sales keeping no more past a venue's capacity",
              "api/v1/exit.json")


def _books_sorted(pools: dict, r: Result) -> None:
    for k, books in [*(pools.get("books") or {}).items(), *(pools.get("pegged_books") or {}).items()]:
        for name, b in books.items():
            try:
                bids = [float(p) for p, _ in b.get("bids") or []]
                asks = [float(p) for p, _ in b.get("asks") or []]
            except (TypeError, ValueError):
                bids, asks = [math.nan], []
            r.count("books")
            if bids != sorted(bids, reverse=True) or asks != sorted(asks) or (bids and asks and bids[0] > asks[0]):
                r.add(f"consistency:book:{b.get('venue')}:{name}", f"{b.get('venue', '?').capitalize()}'s {name} book",
                      "out of order or crossed", "bids high to low, asks low to high, the best bid under the best ask",
                      "api/v1/pools.json books")


# === 5. the collector's own failure fields ========================================================

def check_collector(s: dict) -> Result:
    r = Result()
    sm = _doc(s, "summary", r, "collector:")
    if sm is None:
        return r
    e = s.get("execution") if isinstance(s.get("execution"), dict) else {}
    errors = {x.get("key"): x.get("error") for x in e.get("pairs_failed") or []}
    for key in sm.get("pairs_failed") or []:
        r.add(f"collector:pairs_failed:{key}", f"The {key} pair in best execution", "left out: it failed to compute"
              + (f" ({errors[key]})" if errors.get(key) else ""), "computed every tick", "api/v1/summary.json pairs_failed",
              hold_s=COLLECTOR_HOLD_S)
    for section in sm.get("sections_failed") or []:
        r.add(f"collector:sections_failed:{section}", f"The collector's {section} section", "failed: left out, or its "
              "file kept from an earlier tick", "built every tick", "api/v1/summary.json sections_failed",
              hold_s=COLLECTOR_HOLD_S)
    # a venue read on no tick (down, or out) cannot say whether its feed is still frozen: kept as it was
    down = set(sm.get("down_since") or {}) | set(sm.get("optional_down") or {})
    stale = sm.get("stale_feeds") or {}
    for v in down:
        if v not in {k.partition(":")[0] for k in stale}:
            r.keep.add(f"collector:stale_feeds:{v}")
    names = {x.get("id"): x.get("name") for x in (s.get("venues") or {}).get("venues") or []} \
        if isinstance(s.get("venues"), dict) else {}
    named = {x.get("venue") for x in sm.get("not_read") or [] if x.get("missing") in ("all", "books")}
    r.unread |= {x.get("venue") for x in sm.get("not_read") or [] if x.get("missing") == "all"}
    r.unread |= {f"collector:stale_feeds:{v}" for v in named}
    for feed, as_of in sorted(stale.items()):
        venue, _, market = feed.partition(":")
        if not market and venue in named:  # out, and said so beside every figure (``_gaps_said`` holds the pages
            continue                       # to it): no figure is wrong. That a venue is out is the watchdog's to tell
        who = names.get(venue) or venue.capitalize()
        r.add(f"collector:stale_feeds:{feed}", f"{who}'s {market} book" if market else f"{who}'s feed",
              f"left out: its own time says {_stamp(as_of)}", "data from the last few minutes",
              "api/v1/summary.json stale_feeds", since=as_of if isinstance(as_of, int | float) else None,
              hold_s=COLLECTOR_HOLD_S)
    v = s.get("venues")
    if isinstance(v, dict):
        for x in v.get("venues") or []:
            if x.get("volume_partial") and _unheard(x):  # what is in doubt is the watchdog's to tell
                miss = ", ".join(x.get("volume_missing_markets") or []) or "some markets"
                r.add(f"collector:volume_partial:{x.get('id')}", f"{x.get('name')}'s 24h volume",
                      f"{money(x.get('volume_24h_usd'))}, without {miss}", "every market it lists",
                      "api/v1/venues.json volume_partial", hold_s=COLLECTOR_HOLD_S)
    _gaps_said(s, sm, r)
    r.count("fields", 4)
    return r


# the files whose figures compare or add up venues: each says what it leaves out (gaps.py)
GAP_FILES = ("venues", "tokens", "execution", "premium", "pools", "exit", "lp")


def _unheard(row: dict) -> bool:
    """Whether a partial row lacks more than the markets whose volume is in doubt."""
    lacks = row.get("volume_missing_markets") or []
    return not lacks or bool(set(lacks) - set((row.get("volume_doubt") or {}).get("markets") or ()))


def _gaps_said(s: dict, sm: dict, r: Result) -> None:
    """Every venue, volume or book the collector did not read is named in ``not_read``, in every file and on
    every venue page written this tick (F, 29 Dec 2026: what we could not read is always said, no figure
    passes for whole). Worked out here from the raw fields, not from the list itself."""
    said = sm.get("not_read")
    hold = {"hold_s": COLLECTOR_HOLD_S}
    if not isinstance(said, list):
        r.add("collector:not_read:absent", "The list of what the figures leave out", "not in summary.json", "there every tick",
              "api/v1/summary.json not_read", **hold)
        return
    have = {(x.get("venue"), x.get("missing")) for x in said}
    rows = (s.get("venues") or {}).get("venues") or [] if isinstance(s.get("venues"), dict) else []
    want: dict[tuple, str] = {}
    kept = _kept_books(s["pools"]) if isinstance(s.get("pools"), dict) and _t(s["pools"]) == _t(sm) else {}
    named: dict[str, set] = {}  # read, and left out for what it said: a gap of its own (``odd`` below), not a book not read
    for x in sm.get("odd") or []:
        if gaps.SAID.get(x.get("kind")) in gaps.ONE_MARKET:
            named.setdefault(x["venue"], set()).update(x.get("names") or ())
    known = {v: have | named.get(v, set()) for v, have in kept.items()}
    for x in rows:
        v, name = x.get("id"), x.get("name")
        if x.get("status") == "down":
            if not (v == "rocky_perp" and ("rocky", "all") in have):
                want[(v, "all")] = f"{name} was not read"
        elif x.get("status") in ("priced", "volume") and x.get("kind") != "Perpetuals":
            if x.get("volume_24h_usd") is None and v not in gaps.NO_VOLUME:
                if not x.get("volume_doubt"):  # else it is read, in doubt, and said as that (``odd`` below)
                    want[(v, "volume")] = f"{name}'s 24h volume was not read"
            elif x.get("volume_partial") and _unheard(x) or x.get("volume_scope"):
                want[(v, "volume_part")] = f"{name}'s 24h volume is without some markets"
            if v == "temple" and sm.get("temple_priced") is False and not sm.get("temple_cc_book") and v not in named:
                want[(v, "books")] = f"{name}'s order books were not read"
            elif v in (sm.get("halted") or {}):
                want[(v, "books")] = f"every market of {name} is halted"
            elif v == "temple" and sm.get("temple_unread"):
                want[(v, "markets")] = f"some of {name}'s order books were not read"
            elif _unread_usd(x, known):
                want[(v, "markets")] = f"some of {name}'s order books that trade are in no figure"
    down = {x.get("id") for x in rows if x.get("status") == "down"}
    for x in sm.get("odd") or []:  # what a venue answered that cannot be so (guards.py)
        if x.get("kind") in gaps.SAID and x.get("venue") not in down:
            want[(x["venue"], gaps.SAID[x["kind"]])] = f"{x['venue']}: its {x['kind']} was held or doubted"
    if _t(s.get("venues")) == _t(sm):
        for key, what in want.items():
            if key not in have:
                r.add(f"collector:not_read:{key[0]}:{key[1]}", what, "not said", "named in what the figures leave out",
                      "api/v1/summary.json not_read", **hold)
    for x in said:  # and nothing is called unread that our figures do use (CC's book on Kora, for one tick on 29 Dec 2026)
        if x.get("missing") in ("markets", *gaps.ONE_MARKET) and (used := set(x.get("markets") or ()) & kept.get(x.get("venue"), set())):
            r.add(f"collector:not_read:used:{x['venue']}", f"{x.get('name')}'s {', '.join(sorted(used))}", "said to be not read",
                  "read: it is in this tick's figures", "api/v1/summary.json not_read against pools.json", **hold)
    for name in GAP_FILES:
        doc = s.get(name)
        if not isinstance(doc, dict) or _t(doc) != _t(sm):
            continue
        r.count("files_say_gaps")
        there = {(x.get("venue"), x.get("missing")) for x in doc.get("not_read") or []}
        lost = [x for x in said if "perps" != "".join(x.get("affects") or [])
                and (name in ("venues", "tokens") or "prices" in (x.get("affects") or []))
                and (x.get("venue"), x.get("missing")) not in there]
        if lost or "not_read" not in doc:
            r.add(f"collector:not_read:file:{name}", f"{name}.json's list of what it leaves out",
                  "missing" if "not_read" not in doc else f"without {', '.join(x.get('short', '') for x in lost)}",
                  "the same list as summary.json", f"api/v1/{name}.json not_read", **hold)
    slug_of = {i: v["slug"] for v in gaps_venues() for i in v["rows"]}
    spot = {slug_of.get(x.get("id")) for x in rows if x.get("kind") != "Perpetuals" and x.get("status") != "down"}
    for slug, st in (s.get("page_state") or {}).items():
        if slug not in spot or (s.get("page_mtime") or {}).get(slug, 0) < (_t(sm) or 0) or not st:
            continue  # a page kept from an earlier tick says what held then
        r.count("pages_say_gaps")
        lost = [x["name"] for x in said if x.get("name") and slug_of.get(x.get("venue")) != slug
                and {"prices", "volume"} & set(x.get("affects") or []) and x["name"] not in (st.get("gaps") or "")]
        if lost:
            r.add(f"collector:not_read:page:{slug}", f"The {slug} page", f"does not say {', '.join(lost)} is left out",
                  "named under its headline", f"/venues/{slug}/", **hold)


def gaps_venues() -> list[dict]:
    from venue_pages import VENUES  # the list of pages only
    return VENUES


# === running =====================================================================================

CHECKS: tuple[tuple[str, Callable[[dict], Result]], ...] = (
    ("totals", check_totals), ("coverage", check_coverage), ("overview", check_overview),
    ("recompute", check_recompute), ("consistency", check_consistency), ("collector", check_collector))


def run_checks(snap: dict, checks=CHECKS) -> dict[str, Result]:
    """Every check; one that crashes is itself a finding, its earlier findings kept, the rest run."""
    out = {}
    for name, fn in checks:
        try:
            out[name] = fn(snap)
        except Exception as exc:  # noqa: BLE001 - the checker must not die silently
            log.exception("check %s crashed", name)
            res = Result(keep={f"{name}:"})
            res.add(f"crash:{name}", f"The {name} check", f"it stopped: {type(exc).__name__}: {str(exc)[:200]}",
                    "it runs to the end", "selfcheck.py (the other checks ran)")
            out[name] = res
    return out


def _esc(text: str) -> str:
    return html.escape(str(text), quote=False)  # Telegram's HTML: <, > and & only


def _line(f: dict) -> str:
    return (f"• {_esc(f['figure'])}: published {_esc(f['published'])}, expected "
            f"{_esc(f['expected'])}. Where: {_esc(f['where'])}.")


def _ago(seconds: float) -> str:
    return f"{seconds / 60:.0f} min" if seconds < 7200 else f"{seconds / 3600:.1f} h" if seconds < 2 * DAY \
        else f"{seconds / DAY:.1f} days"


# the closing lines of a message about the weekly X draft alone: no visitor sees a draft (31 Dec 2026)
DRAFT_ONLY = ("The channel's Monday post and the X cards do not use this draft and do not wait for it.",
              "It is made only while the X posts that make themselves are off; you would then get a venue's card in its "
              "place. What to do: tell the next Canton session.")


def new_text(found: list[dict]) -> str:
    n = len(found)
    drafts = [f for f in found if f.get("about") == DRAFT]
    head = f"<b>cantonvenues.com self-check: {n} published figure{'s' if n > 1 else ''} wrong or missing</b>"
    if len(drafts) == n:
        head = "<b>cantonvenues.com self-check: the weekly X draft is not right</b>"
    lines = [_line(f) for f in found[:MAX_LINES]]
    if n > MAX_LINES:
        lines.append(f"and {n - MAX_LINES} more, listed in selfcheck.json in the state directory.")
    if any(f.get("about") == "weekly" for f in found):
        lines.append("While this stands the Monday posts (the channel's and the X draft) leave this weekly card out.")
    if len(drafts) == n:
        return "\n".join([head, *lines, *DRAFT_ONLY])
    return "\n".join([head, *lines]) + ACT


def cleared_text(gone: list[dict], now: float, unread: list[dict] | None = None) -> str:
    """``gone``: figures that agree again. ``unread``: figures no longer published, their venue named as
    not read. On 29 Dec 2026 the owner read "right again: Pool Party's feed", which had only been left out."""
    parts = []
    if gone:
        lines = [f"• {_esc(f['figure'])}, after {_ago(now - f.get('since', now))}." for f in gone[:MAX_LINES]]
        if len(gone) > MAX_LINES:
            lines.append(f"and {len(gone) - MAX_LINES} more.")
        parts.append("<b>cantonvenues.com self-check: right again</b>\n" + "\n".join(lines))
    if unread:
        lines = [f"• {_esc(f['figure'])}" for f in unread[:MAX_LINES]]
        if len(unread) > MAX_LINES:
            lines.append(f"and {len(unread) - MAX_LINES} more.")
        parts.append("<b>cantonvenues.com self-check: still not read, now left out</b>\n" + "\n".join(lines)
                     + "\nThe venue does not give it, and the site says so beside the figures. Nothing for you to do.")
    return "\n\n".join(parts)


def daily_text(state: dict, now: float) -> str:
    runs = [x for x in state.get("runs") or [] if now - x.get("t", 0) <= DAY + 600]
    still = [f for f in (state.get("findings") or {}).values() if f.get("told")]
    n = len(runs)
    head = "<b>cantonvenues.com self-check</b>: "
    if still:
        items = "; ".join(f"{f['figure']} (since {_ago(now - f.get('since', now))})" for f in still[:MAX_LINES])
        more = f" and {len(still) - MAX_LINES} more" if len(still) > MAX_LINES else ""
        return head + _esc(f"still open after the last 24 h ({n} run{'s' if n != 1 else ''}): {items}{more}.")
    tot = {k: sum((x.get("counts") or {}).get(k, 0) for x in runs) for k in ("recomputed", "venues", "compared", "rows")}
    hit = sum(1 for x in runs if x.get("open"))
    if hit:
        return head + (f"all checks pass now; in the last 24 h {hit} of {n} runs found something, since cleared.")
    short = f" (of {round(DAY / 3600)} expected)" if n < 23 else ""
    return head + (f"All checks passed in the last 24 h: {n} run{'s' if n != 1 else ''}{short}, {tot['recomputed']:,} figures recomputed "
                   f"from the published reserves and books, {tot['venues']:,} venue entries checked across the "
                   f"derived outputs, {tot['compared']:,} totals and prices compared, {tot['rows']:,} rows checked "
                   "for consistency.")


def daily_on(env: Mapping[str, str] = os.environ) -> bool:
    return env.get(DAILY_ENV, "1").strip().lower() not in ("0", "off", "no", "false")


def evaluate(results: dict[str, Result], state: dict, now: float,
             env: Mapping[str, str] = os.environ) -> tuple[list[tuple[str, str, list[str]]], dict]:
    """The messages to send as (kind, text, keys) and the state to keep. ``kind``: "new", "cleared",
    "daily". A finding is told once it has stood ``hold_s``; told once; one message when it clears; a
    check that could not judge a key keeps it as it was."""
    prev = dict(state.get("findings") or {})
    keep = {p for res in results.values() for p in res.keep}
    unread = {p for res in results.values() for p in res.unread}
    cur: dict[str, dict] = {}
    for res in results.values():
        for f in res.findings:
            p = prev.get(f.key) or {}
            cur[f.key] = {"figure": f.figure, "published": f.published, "expected": f.expected, "where": f.where,
                          "about": f.about, "source_t": f.source_t, "hold_s": f.hold_s,
                          "since": p.get("since", f.since if f.since is not None else now), "seen": now,
                          "told": p.get("told")}
    fresh = [k for k, f in cur.items() if not f["told"] and now - f["since"] >= f["hold_s"] - HOLD_SLACK_S]
    findings = dict(cur)
    gone = []
    for k, f in prev.items():
        if k in cur:
            continue
        if any(k.startswith(p) for p in keep):
            findings[k] = f  # not judged this run: stands as it was
        elif f.get("told"):
            gone.append(k)
    messages = []
    if fresh:
        messages.append(("new", new_text([cur[k] for k in fresh]), fresh))
    if gone:
        out = [k for k in gone if k in unread or unread & set(k.split(":"))]
        messages.append(("cleared", cleared_text([prev[k] for k in gone if k not in out], now,
                                                 [prev[k] for k in out]), gone))
    for k in fresh:
        findings[k]["told"] = now
    history = list(state.get("history") or [])
    history += [{"t": now, "key": k, "event": "new"} for k in fresh]
    history += [{"t": now, "key": k, "event": "cleared"} for k in gone]
    counts: dict[str, int] = {}
    for name, res in results.items():
        for k, n in res.counts.items():
            key = "venues" if k.startswith("in_") else k
            counts[key] = counts.get(key, 0) + n
    run = {"t": now, "open": sum(1 for f in findings.values() if f.get("told")), "new": len(fresh),
           "counts": counts}
    new_state = {
        "t": now,
        "checks": {name: {"status": "crashed" if any(f.key.startswith("crash:") for f in res.findings)
                          else "fail" if res.findings else "pass",
                          "counts": res.counts, "skipped": res.skipped, "findings": len(res.findings)}
                   for name, res in results.items()},
        "findings": findings,
        "history": history[-KEEP_HISTORY:],
        "runs": (list(state.get("runs") or []) + [run])[-KEEP_RUNS:],
        "daily": state.get("daily"),
    }
    today = datetime.fromtimestamp(now, UTC)
    if daily_on(env) and today.hour >= DAILY_HOUR_UTC and state.get("daily") != today.date().isoformat():
        messages.append(("daily", daily_text(new_state, now), []))
        new_state["daily"] = today.date().isoformat()
    return messages, new_state


def run(api: Path, state_path: Path, out: Path | None = None, now: float | None = None,
        deliver: Callable[[str], bool] | None = None, env: Mapping[str, str] = os.environ,
        sleep: Callable[[float], None] = time.sleep) -> list[tuple[str, str, list[str]]]:
    """One run: read, check, tell, keep. A message that is not delivered leaves its part of the state
    as it was, so the next run tells it again. Returns the messages sent."""
    now = time.time() if now is None else now
    if deliver is None:
        from crosscheck import send as deliver
    try:
        state = json.loads(state_path.read_text())
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    results = run_checks(load(api, out, sleep))
    messages, new_state = evaluate(results, state, now, env)
    sent = []
    for kind, text, keys in messages:
        if deliver(text):
            log.info("sent: %s", text.splitlines()[0])
            sent.append((kind, text, keys))
            continue
        log.warning("not sent, will retry next run: %s", text.splitlines()[0])
        new_state["history"] = [e for e in new_state["history"]
                                if not (e["t"] == now and e["event"] == kind and e["key"] in keys)]
        if kind == "new":
            for k in keys:
                new_state["findings"][k]["told"] = None
        elif kind == "cleared":
            for k in keys:
                new_state["findings"][k] = state["findings"][k]
        else:
            new_state["daily"] = state.get("daily")
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(new_state, separators=(",", ":")))
    tmp.replace(state_path)
    for name, c in new_state["checks"].items():
        log.info("%s: %s, %s%s", name, c["status"], json.dumps(c["counts"]),
                 f", skipped: {'; '.join(c['skipped'])}" if c["skipped"] else "")
    return sent


# === the post-holding seam ========================================================================

CROSSCHECK_LATE_S = 26 * 3600  # it runs daily at 07:00 UTC


def held(state_dir: Path, about: str, doc: dict | None) -> str | None:
    """Why a post built from ``doc`` should wait: an open finding about ``about`` ("weekly", or ``DRAFT``, the X
    draft's own words, which hold nothing but that draft) computed on this same file (its ``t``). None to post,
    and None when the self-check has no record: a missing or broken selfcheck.json holds nothing (the
    self-check tells its own trouble)."""
    t = _t(doc)
    if t is None:
        return None
    try:  # the daily cross-check's volumes that a second route of the venue does not bear out, until it does (crosscheck.open_gaps)
        told = json.loads((state_dir / "crosscheck.json").read_text()).get("disagree") or {}
        if about == "weekly" and told.get("figures"):
            # a stopped timer is no failed job, so nobody else would say that nothing is left to end it
            late = time.time() - (last := told.get("t") or 0) > CROSSCHECK_LATE_S
            return told["figures"][0] + (f". The daily cross-check, which alone can end this, has not run since {_day(last)}: open a Canton "
                                         "session so it gets looked at" if late else "")
    except (OSError, ValueError, AttributeError, KeyError, TypeError, IndexError):
        pass
    try:
        st = json.loads((state_dir / STATE_FILE).read_text())
    except (OSError, ValueError):
        return None
    for f in ((st or {}).get("findings") or {}).values() if isinstance(st, dict) else []:
        if isinstance(f, dict) and f.get("about") == about and f.get("source_t") == t:
            return f"{f.get('figure')}: published {f.get('published')}, expected {f.get('expected')}"
    return None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", type=Path, help="the web root (its api/v1, venue pages); default: none")
    ap.add_argument("--api", type=Path, help="the API files (default: <out>/api/v1)")
    ap.add_argument("--state", type=Path, help="the state directory, for selfcheck.json (default: <out>-state)")
    ap.add_argument("--dry-run", action="store_true", help="print what would be sent; send and keep nothing")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.api is None and args.out is None:
        ap.error("--out or --api is needed")
    api = args.api or args.out / "api" / "v1"
    state_dir = args.state or (args.out.with_name(args.out.name + "-state") if args.out else None)
    if args.dry_run:
        try:
            state = json.loads((state_dir / STATE_FILE).read_text()) if state_dir else {}
        except (OSError, ValueError):
            state = {}
        now = time.time()
        results = run_checks(load(api, args.out))
        messages, new_state = evaluate(results, state, now)
        for name, c in new_state["checks"].items():
            print(f"{name}: {c['status']}, {json.dumps(c['counts'])}"
                  + (f"\n  skipped: {'; '.join(c['skipped'])}" if c["skipped"] else ""))
        if daily_on() and not any(k == "daily" for k, _, _ in messages):  # shown whatever the hour
            messages.append(("daily", daily_text(new_state, now), []))
        for kind, text, _ in messages:
            print(f"\n--- {kind} ---\n{text}")
        if not any(k == "new" for k, _, _ in messages):
            print("\n--- new ---\nnothing new")
        return
    if state_dir is None:
        ap.error("--state or --out is needed to keep the state")
    run(api, state_dir / STATE_FILE, args.out)


if __name__ == "__main__":
    main()
