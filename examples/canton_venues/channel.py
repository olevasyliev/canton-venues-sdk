"""The Telegram channel's morning post: a different kind each weekday, built from our own records.

    Mon  the weekly card (weekly.py) with its total and venue shares
    Tue  one venue's share card and headline, venues in turn
    Wed  where a CC trade got the best price over the week, net of each venue's network fee
    Thu  the next venue's card
    Fri  stablecoins and world-price premiums over the week
    Sat, Sun  nothing

Each builder returns a ``Post`` or None when its data is not there (a held weekly card, a week of
history not yet recorded); a day with nothing to say stays quiet rather than falling back to a
template. No DefiLlama figure appears in any post.
"""

from __future__ import annotations

import html
import json
import logging
import math
import statistics
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import gaps
import repairs
from model import REFERENCES, STABLES, fee_known, idle
from venue_pages import VENUES

log = logging.getLogger("venues.channel")

SITE = "https://cantonvenues.com"
SEND_HOUR_UTC = 9
# weekday() -> kind; Saturday and Sunday are left out
SCHEDULE = {0: "weekly", 1: "venue", 2: "execution", 3: "venue", 4: "pegs"}
# F 2026-10-15: a price claim in the channel (a best price, a spread, a peg, a premium) needs our quotes
# checked against the venues' own: the quote check (quotecheck.py, hourly) must have passed for
# Tradecraft and Cantex within ``CHECK_MAX_AGE_S``, and a claim may name only a venue whose prices are
# checked: the AMMs whose quote engines our math matched in that check (Tradecraft, Cantex, OneSwap
# with our SDK key) and the order books (Temple, Rocky, Kora: the book is the venue's own data). Pool Party
# publishes no quote to check against, so no claim names it. Without a passing check the channel says only what a venue's API confirms (volume,
# liquidity, depth, counts): no execution or pegs post, no price-headline card, no loud alert.
# F 2026-12-14: a core venue that does not answer is in none of our prices, so its check is not waited for
# (Tradecraft's outage of 13 Dec kept every price claim back); a check that finds a gap still stops them all.
CHECK_MAX_AGE_S = 3 * 3600
# Edel (15 Dec 2026) is not here yet: its network fee is our assumption, so a price claim does not
# name it, as it names no Pool Party price
BOOK_VENUES = {"temple", "rocky", "kora"}
PRICE_KINDS = {"execution", "pegs"}
# the hourly best-execution samples a post may count start here: Tradecraft's frozen pool, Cantex's
# network fee four times too low and phantom routes are in the samples before (re-audit, 15.10)
EXEC_SINCE = 1792069200  # 2026-10-15 13:00 UTC
CHECKABLE_LEADS = {"spot_volume", "kind_volume", "perp_volume", "tvl", "tokens", "pool_count", "perp_markets",
                   "largest_pool", "pool_tvl", "token_depth", "unique_token", "pair_volume", "pools", "read"}
MIN_LIQUIDITY_USD = 100_000   # a stablecoin or token below this is not news for the channel
PEG_BAND = 0.005
HELD_SAMPLES = 6              # five-minute readings: a peg gap counts once it holds 30 minutes
TICK_S = 300                  # the collector's reading interval
# 30 Nov 2026: a coin's share went out as "last 7 days" from as few as 100 readings (9 hours) when its
# premium was unreadable the rest of the week; a coin read on fewer of the window's ticks is left out
PEG_MIN_COVER = 0.8
WEEK_S = 7 * 86400
MIN_EXEC_HOURS = 24           # less history than this and the execution post waits
# Temple's pairs moved from USDCx to USDC on 29 Dec 2026: from 13:23 UTC until its USDC books were read the
# hours said Temple was read while no book of it was compared. Left out like any hour it was not read in
TEMPLE_UNREAD = (1798550334, 1798550334 + 6 * 3600)
EXEC_PAIR = "USDCX"           # CC against USDCx, the pair every CC venue quotes
EXEC_SIZES = (1_000, 10_000, 50_000)
# 30 Nov 2026: an hour missing a venue that normally competes (Temple's book unread, Rocky down) was
# counted as a win for whoever was left. The deep set is the venues compared in this share of the
# week's hours; an hour without one of them is not counted, and the method line says how many were.
DEEP_SHARE = 0.9
# 30 Nov 2026: Temple unread for the first 40 hours of a week read as "Temple joined the comparison on
# 16 Nov". A venue is new only when it was absent from every sample for this long before it appeared.
JOINED_MIN_S = 3 * 86400
# 30 Nov 2026: checks won by a venue outside ``checked`` were dropped and the rest scaled back to 100%
# (Pool Party best in half the $1K checks made Temple's 25% read 50%). Shares are now over every check;
# the unchecked winners are one remainder, "other venues", never named. Past ``OTHER_MAX_PCT`` the named
# shares themselves rest on quotes nobody checked (a wrong unchecked quote moves them by more than
# that), so the size's row is not built; a post with no row left is not built either.
OTHER = "other"
OTHER_MAX_PCT = 5.0
# 30 Nov 2026: published.json keeps a venue's last accepted headline while it is down or held, so a
# days-old "$4.3M traded in the last 24 hours" (Rocky, down 18-20 Oct) could be posted as current. A
# card drawn longer ago than this is not posted.
# 10 Dec 2026: the caption was the headline accepted on the last tick and the photo the card drawn up to
# three ticks before, so "The deepest cSOL book, $384K" went out on a card that said "The deepest CBTC
# order books, $475K". The caption is now the card's own headline (``card`` in published.json), and a
# card file whose time is further than ``CARD_LAG_S`` from that record's was drawn without one.
HEAD_MAX_AGE_S = 30 * 60
CARD_LAG_S = 4 * TICK_S
PRICE_HEADS = {"best_count", "best_quote"}  # headlines about this hour's prices, net of network fees
NAMES = {"cantex": "Cantex", "tradecraft": "Tradecraft", "rocky": "Rocky", "temple": "Temple",
         "oneswap": "OneSwap", "poolparty": "Pool Party", "supanova": "Supanova", "cardiv": "Cardiv", "ekiden": "Ekiden", "kora": "Kora", "edel": "Edel",
         OTHER: "other venues"}


@dataclass(frozen=True)
class Post:
    kind: str
    html: str                 # Telegram HTML; a photo's caption when ``photo`` is set
    photo: str | None = None  # an image URL Telegram fetches itself


def checked_venues(check: dict | None, now: float, down: set[str] | frozenset = frozenset()) -> set[str]:
    """The venues a price claim may name now: the order books, and the AMMs whose quotes our math
    matched in a quote check under ``CHECK_MAX_AGE_S`` old. Empty when Tradecraft's or Cantex's check
    did not pass: then no price claim at all. ``down``: the core venues not read now. Such a venue is in
    none of our prices, so the claims do not wait for its check, and none names it (founder, 14 Dec 2026)."""
    if not check or now - check.get("t", 0) > CHECK_MAX_AGE_S:
        return set()
    ok = {v for v, s in (check.get("venues") or {}).items() if s.get("status") == "ok"}
    if "tradecraft_v7" in (check.get("venues") or {}):  # one venue to a reader: both its kinds of pool must agree
        ok = ok - {"tradecraft_v7"} if "tradecraft_v7" in ok else ok - {"tradecraft"}
    return (ok | BOOK_VENUES) - set(down) if {"tradecraft", "cantex"} - set(down) <= ok else set()


def due(state: dict, now: datetime, checked: set[str] | None = None) -> str | None:
    """Today's kind, once, on the first tick at or after the send hour; None otherwise (a price post
    without a passing quote check: none)."""
    if now.hour < SEND_HOUR_UTC or state.get("date") == now.date().isoformat():
        return None
    kind = SCHEDULE.get(now.weekday())
    return None if kind in PRICE_KINDS and not checked else kind


def signed(f: float, d: int = 1) -> str:
    return f"{'+' if f > 0 else ''}{f * 100:.{d}f}%".replace("-", "−")


def money(v: float) -> str:
    if v >= 1e6:
        return f"${v / 1e6:.1f}M"
    if v >= 1e3:
        return f"${v / 1e3:.0f}K"
    return f"${v:.0f}"


def _day(t: int) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%-d %b %H:%M UTC")


def _span(seconds: float) -> str:
    days = round(seconds / 86400)
    return "last 7 days" if seconds >= 6.5 * 86400 else "last 24 hours" if days <= 1 else f"last {days} days"


def held_worst(pts: list[tuple[int, float]], n: int) -> tuple[int, float]:
    """The furthest from zero a reading stayed for ``n`` samples in a row (its start, its smallest
    size in that run): one odd five-minute reading is not a depeg. The run must be ``n`` readings in
    about as many ticks (30 Nov 2026: ``pts`` skips unreadable ticks, so six readings hours apart
    read as "held 30 min")."""
    best = (pts[0][0], 0.0)
    for i in range(len(pts) - n + 1):
        if pts[i + n - 1][0] - pts[i][0] > (n + 1) * TICK_S:
            continue
        run = [v for _, v in pts[i:i + n]]
        if all(v > 0 for v in run) or all(v < 0 for v in run):
            v = min(run, key=abs)
            if abs(v) > abs(best[1]):
                best = (pts[i][0], v)
    return best


# === Monday: the weekly card ===============================================

def weekly_post(w: dict | None, now: datetime) -> Post | None:
    """The card for the seven days that closed at midnight; None when it is not that week's (held)."""
    if not w or w.get("slug") != (now.date() - timedelta(days=1)).isoformat():
        return None
    lines = [f"📅 <b>{w['label']}</b>, {w['range']}", f"<b>{money(w['total_usd'])}</b>"
             + (f" ({signed(w['change'])} on the week before)" if w.get("change") is not None else "")]
    shown = w.get("shares_shown") or []
    # escaped: a share under 0.1% reads "<0.1%", which Telegram's HTML takes for a tag and refuses the post
    # (26 Oct 2026, Pool Party fourth once Rocky was left out)
    parts = [html.escape(f"{v['name']} {s}") for v, s in zip(w["venues"], shown)][:4]
    if parts:
        lines.append(", ".join(parts))
    if new := w.get("joined"):  # the first post that counts them: the total grew by them, not by trading
        lines.append(html.escape(f"Counted for the first time: {gaps.listed([v['name'] for v in new], 6)}, "
                                 f"{money(sum(v['total_usd'] for v in new))} of the total."))
    if w.get("left_out"):  # named here too, not only on the page: a share of the rest is not a share of Canton
        out = [v["name"] + (f" ({money(v['known_usd'])} on {v['known_days']} of 7 days)" if v.get("known_usd") else "")
               for v in w["left_out"]]
        lines.append(html.escape(f"Not counted, for missing days: {gaps.listed(out, 6)}."))
    lines += ["", f'🔗 <a href="{SITE}/weekly/{w["slug"]}/">The week, day by day</a>']
    return Post("weekly", "\n".join(lines), f"{SITE}/weekly/{w['slug']}/card.png?v={w['t']}")


# === Tuesday, Thursday: one venue ==========================================

def _stale_card(card: dict, file_t: int, now: float) -> str | None:
    """Why a venue's card is not current enough to post, or not the card its record describes
    (``HEAD_MAX_AGE_S``, ``CARD_LAG_S``), or None. ``file_t``: the card file's mtime."""
    t = card.get("t")
    if not isinstance(t, (int, float)):
        return "its card has no time"
    if now - t > HEAD_MAX_AGE_S:
        return f"its card was drawn {int((now - t) // 60)} min ago"
    if abs(file_t - t) > CARD_LAG_S:
        return f"its card file is {int(abs(file_t - t) // 60)} min apart from the headline recorded for it"
    return None


def pick_venue(published: dict, turn: int, card_v: dict[str, int],
               checked: set[str] | None = None, now: float | None = None) -> tuple[dict | None, int]:
    """The next venue, in the site's order, that has a current card (drawn within ``HEAD_MAX_AGE_S`` of
    ``now``, the clock by default), and the turn after it; a card whose headline is a price claim only
    for a venue whose prices are checked, and a best price only for a venue whose network fee is known.
    The venue as ``{"slug", "name", "head", "photo"}``, ``head`` the one drawn on that card, or None
    with the turn unchanged."""
    now = time.time() if now is None else now
    order = [v["slug"] for v in VENUES]
    heads = (published or {}).get("venues") or {}
    for i in range(len(order)):
        slug = order[(turn + i) % len(order)]
        card = (heads.get(slug) or {}).get("card") or {}
        head = card.get("head")
        if not head or slug not in card_v or (head.get("rule") not in CHECKABLE_LEADS
                                              and slug.replace("-", "") not in (checked or set())):
            continue
        # 30 Nov 2026: model.NETWORK_FEE allows a best-price claim only on a fee that is not assumed (measured,
        # documented, or since 1 Dec 2026 observed: Kora's and Rocky's none per trade); Pool Party's is assumed
        if head.get("rule") in PRICE_HEADS and not fee_known(slug.replace("-", "")):
            log.info("venue post: %s passed over, its best-price headline rests on an assumed network fee", slug)
            continue
        if why := _stale_card(card, card_v[slug], now):
            log.info("venue post: %s passed over, %s", slug, why)
            continue
        name = next(v["name"] for v in VENUES if v["slug"] == slug)
        return ({"slug": slug, "name": name, "head": head,
                 "photo": f"{SITE}/venues/{slug}/card.png?v={card_v[slug]}"}, (turn + i + 1) % len(order))
    return None, turn


def venue_post(published: dict, turn: int, card_v: dict[str, int],
               checked: set[str] | None = None, now: float | None = None) -> tuple[Post | None, int]:
    """The next venue's card and headline (``pick_venue``), and the turn after it."""
    v, turn = pick_venue(published, turn, card_v, checked, now)
    if v is None:
        return None, turn
    name, slug, head = v["name"], v["slug"], v["head"]
    html = "\n".join([f"🏛 <b>{name}</b>: {head['title']}", head["sub"], "",
                      f'🔗 <a href="{SITE}/venues/{slug}/">{name} on Canton Venues</a>'])
    return Post("venue", html, v["photo"]), turn


# === Wednesday: best execution over the week ===============================

def read_exec(directory: Path, now: int) -> list[dict]:
    """The hourly samples (exec_history.py) of the last seven days. A line that does not parse (a
    write cut short) is skipped and logged once: 30 Nov 2026, one such line raised here and stopped
    every X draft and Wednesday's post for as long as its file stayed in the window."""
    out, bad = [], []
    for k in range(8):
        path = directory / (datetime.fromtimestamp(now - k * 86400, UTC).strftime("%Y-%m-%d") + ".jsonl")
        if not path.exists():
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if not line.strip():
                continue
            try:
                s = json.loads(line)
                ok = isinstance(s, dict) and isinstance(s.get("t"), (int, float)) and isinstance(s.get("rows"), list)
            except ValueError:
                ok = False
            if not ok:
                bad.append(f"{path.name}:{n}")
            elif s["t"] >= now - WEEK_S:
                out.append(s)
    if bad:
        log.warning("exec history: %d unreadable line(s) skipped: %s", len(bad), ", ".join(bad[:5]))
    return sorted(out, key=lambda s: s["t"])


def _compared(s: dict) -> set[str]:
    return set((s.get("venues") or {}).get(EXEC_PAIR) or [])


def execution_stats(samples: list[dict], checked: set[str] | None = None) -> dict | None:
    """For a CC order at each size: which venue returned the most, net of network fees, how often.
    Samples from ``EXEC_SINCE`` on, and only the hours in which every venue of the deep set
    (``DEEP_SHARE``) was read. A share is over every check of its size; with ``checked``, the checks a
    venue outside it won are one remainder (``OTHER``), and a size where that remainder passes
    ``OTHER_MAX_PCT`` has no row. ``checked`` is today's set, applied to the whole week.
    ``{"span", "rows": [(size, [(venue, percent), ...], median edge in %)], "assumed": [names],
    "fee": the assumed fee or None, "joined", "hours": (counted, of), "named_today", "other"}``; None
    with too little history or no row."""
    samples = [s for s in samples if s["t"] >= EXEC_SINCE]
    if len(samples) < MIN_EXEC_HOURS:
        return None
    seen = Counter(v for s in samples for v in _compared(s))
    deep = {v for v, k in seen.items() if k >= DEEP_SHARE * len(samples)}

    def complete(s: dict) -> bool:
        # ``read`` (the venues read that tick, from 30 Nov 2026) where the sample has it: a venue read
        # but quoting nothing on the pair is a real absence, not a gap
        if repairs.any_standing(s["t"]):  # a venue's standing prices were compared as quotes
            return False
        got = set(s["read"]) if isinstance(s.get("read"), list) else _compared(s)
        if TEMPLE_UNREAD[0] <= s["t"] < TEMPLE_UNREAD[1] and "temple" not in _compared(s):
            got.discard("temple")
        return deep <= got

    kept = [s for s in samples if complete(s)]
    if len(kept) < len(samples):
        log.info("execution: %d of %d hours left out, a venue of %s not read", len(samples) - len(kept),
                 len(samples), ", ".join(sorted(deep)))
    if len(kept) < MIN_EXEC_HOURS:
        return None
    wins: dict[int, Counter] = defaultdict(Counter)
    edges: dict[int, list[float]] = defaultdict(list)
    for s in kept:
        for pair, _side, size, _best, _edge, best_net, edge_net in s["rows"]:
            if pair == EXEC_PAIR and size in EXEC_SIZES and best_net:
                named = checked is None or best_net in checked
                wins[size][best_net if named else OTHER] += 1
                if named:
                    edges[size].append(edge_net)
    rows = []
    for size in EXEC_SIZES:
        c = Counter(wins.get(size) or {})
        n = sum(c.values())
        if not n:
            continue
        other = c.pop(OTHER, 0) * 100 / n
        if other > OTHER_MAX_PCT or not c:
            log.info("execution: no $%d row, venues outside today's check won %.1f%% of its checks", size, other)
            continue
        ranked = sorted([(v, k * 100 / n) for v, k in c.items()] + ([(OTHER, other)] if other else []),
                        key=lambda x: (-x[1], x[0] == OTHER))
        rows.append((size, ranked, statistics.median(edges[size]) / 100))
    if not rows:
        return None
    # a venue first compared a day or more into the window: the week's share understates it (Kora, added
    # 23.11, showed 5% for the week and 24% over its own hours), so its share over those hours goes
    # alongside. New means absent from every sample for ``JOINED_MIN_S`` first, not back from an outage
    first: dict[str, int] = {}
    for s in samples:
        for v in _compared(s):
            first.setdefault(v, s["t"])
    joined = []
    for v, t0 in sorted(first.items(), key=lambda x: x[1]):
        if t0 - samples[0]["t"] < JOINED_MIN_S or (checked is not None and v not in checked):
            continue
        own = [s for s in kept if v in _compared(s)]
        won = []
        for size in EXEC_SIZES:
            c = Counter(bn for s in own for pair, _side, sz, _b, _e, bn, _en in s["rows"]
                        if pair == EXEC_PAIR and sz == size and bn)
            if c[v]:
                won.append((size, c[v] * 100 / sum(c.values())))
        if won:
            joined.append((v, t0, won))
    # the venues compared on the pair whose network fee is assumed, named in the closing line
    fees = samples[-1].get("network_fee") or {}
    compared = {v for s in samples for v in _compared(s)}
    assumed = sorted(NAMES.get(v, v) for v, f in fees.items()
                     if f.get("basis") == "assumed" and (v in compared or not compared))
    # a venue whose fee was assumed in some of the window's hours and is not now (Kora and Rocky, 1 Dec 2026:
    # an assumed 1.5 CC, then none per trade): its earlier hours carried the assumption, said with the date
    was: dict[str, int] = {}
    for s in kept:
        for v, f in (s.get("network_fee") or {}).items():
            if f.get("basis") == "assumed" and v in compared and (fees.get(v) or {}).get("basis") != "assumed":
                was[v] = max(was.get(v, 0), s["t"])
    until = [(NAMES.get(v, v), t) for v, t in sorted(was.items(), key=lambda x: NAMES.get(x[0], x[0]))]
    return {"span": _span(samples[-1]["t"] - samples[0]["t"]), "rows": rows, "assumed": assumed, "until": until,
            "fee": next((f for f in fees.values() if f.get("basis") == "assumed"), None) if assumed else None,
            "joined": joined, "hours": (len(kept), len(samples)), "named_today": checked is not None,
            "other": any(v == OTHER for _, ranked, _ in rows for v, _ in ranked)}


def share(pct: float) -> str:
    """A share of the checks, to the nearest percent, but a venue that won at least once never reads 0%
    and one that lost at least once never reads 100% (25.11: "Kora 0%" for 2 wins in 334)."""
    if 0 < pct < 1:
        return "under 1%"
    if 99 < pct < 100:
        return "99%"
    return f"{int(pct + 0.5)}%"


def peg_share(frac: float) -> str:
    """The share of readings within the band, never rounded up: 100% only when every reading was in
    (30 Nov 2026: six readings out of 2,016 read "100%" beside "furthest −1.20% held 30 min"), one
    decimal from 99% so a coin that held 99.7% and one that held 99.0% read apart."""
    pct = frac * 100
    if pct >= 100:
        return "100%"
    if pct >= 99:
        return f"{math.floor(pct * 10) / 10:.1f}%"
    return "under 1%" if 0 < pct < 1 else f"{math.floor(pct)}%"


def joined_note(st: dict, short: bool = False) -> list[str]:
    """One sentence per venue added during the window, with its share over the hours it was compared."""
    out = []
    for v, t0, won in st.get("joined") or []:
        day, name = datetime.fromtimestamp(t0, UTC).strftime("%-d %b"), NAMES.get(v, v)
        if short:
            out.append(f"{name} since {day}: " + ", ".join(f"{money(size)} {share(pct)}" for size, pct in won))
        else:
            parts = [f"at {money(size)} {share(pct)}" for size, pct in won]
            parts[0] += " of the time"
            out.append(f"{name} joined the comparison on {day}; since then it got the best price " + ", ".join(parts))
    return out


def assumed_fee_note(st: dict) -> str:
    """"; Rocky publishes no network fee, so its fee is assumed at 1.5 CC", or "" when none is assumed."""
    assumed, each = st["assumed"], st["fee"]
    out = ""
    if assumed:
        n = (", ".join(assumed[:-1]) + " and " + assumed[-1]) if len(assumed) > 1 else assumed[0]
        verb, own = ("publish", "theirs") if len(assumed) > 1 else ("publishes", "its fee")
        out = f"; {n} {verb} no network fee, so {own} is assumed at {each['point']:g} {each['unit'].upper()}"
    if until := st.get("until"):
        names = [x for x, _ in until]
        n = (", ".join(names[:-1]) + " and " + names[-1]) if len(names) > 1 else names[0]
        day = datetime.fromtimestamp(max(t for _, t in until), UTC).strftime("%-d %b")
        out += f"; {n}: network fee assumed at 1.5 CC until {day}, none since"
    return out


def execution_post(samples: list[dict], checked: set[str] | None = None) -> Post | None:
    """The week's best execution (``execution_stats``) for the channel."""
    st = execution_stats(samples, checked)
    if st is None:
        return None
    lines = [f"🏁 <b>Where a CC trade got the best price</b>, {st['span']}", ""]
    for size, ranked, edge in st["rows"]:
        top, pct = ranked[0]
        line = f"<b>{money(size)}</b>: {NAMES.get(top, top)} {share(pct)} of the time"
        if len(ranked) > 1:
            line += ", " + ", ".join(f"{NAMES.get(v, v)} {share(x)}" for v, x in ranked[1:3])
        line += f". The next venue returned a median {edge:.2f}% less"
        lines.append(line)
    if st.get("joined"):
        lines += [""] + [n + "." for n in joined_note(st)]
    note = ("Buys and sells of CC for USDCx, checked every hour" + hours_note(st)
            + ". Pool fees, price impact and each venue's network fee included") + assumed_fee_note(st)
    lines += ["", note + "." + named_note(st), f'🔗 <a href="{SITE}/#execution">Live best execution</a>']
    return Post("execution", "\n".join(lines))


def hours_note(st: dict) -> str:
    """"; 150 of 168 hours counted, the rest missed a venue's prices", or "" when every hour counts."""
    kept, of = st.get("hours") or (0, 0)
    return f"; {kept} of {of} hours counted, the rest missed a venue's prices" if kept < of else ""


def named_note(st: dict) -> str:
    """Who may be named, as of today (30 Nov 2026: the set applies to the whole week's hours)."""
    if not st.get("named_today"):
        return ""
    return (" Venues are named only when their quotes passed today's check"
            + ("; the rest are counted as other venues." if st.get("other") else "."))


# === Friday: pegs and premiums over the week ===============================

def pegs_stats(history: dict, tokens: list[dict], symbols: dict[str, str], now: int) -> dict | None:
    """Stablecoins: share of the week within 0.5% of $1 and the worst reading. Reference assets: the
    median premium to their outside price. Only tokens with ``MIN_LIQUIDITY_USD`` in pools today that
    traded $1K or more in the last 24h (a pool that barely trades only retells CC's moves). A premium is read
    only from its last method step on (history "steps"), and the line says since when.
    ``{"span", "stable": [(share inside, name, furthest held, its time)] best first,
    "ref": [(name, label, median premium)] furthest first}``; None with nothing to say."""
    ts = history.get("t") or []
    lo = next((i for i, t in enumerate(ts) if t >= now - WEEK_S), None)
    if lo is None or not ts or ts[-1] - ts[lo] < 3 * 86400:
        return None
    liq = {t["key"]: t.get("liquidity_usd") or 0 for t in tokens}
    quiet = idle(tokens)
    since: dict[str, int] = {}
    for s in history.get("steps") or []:
        if s.get("premium"):
            for k in s["keys"]:
                since[k] = max(since.get(k, 0), s["t"])
    span = _span(ts[-1] - ts[lo])
    stable, ref = [], []
    for key, col in (history.get("premium") or {}).items():
        ticks = [t for t in ts[lo:] if t >= since.get(key, 0)]
        pts = [(t, v) for t, v in zip(ts[lo:], col[lo:]) if v is not None and t >= since.get(key, 0)]
        if len(pts) < 100 or key in quiet:
            continue
        if len(pts) < PEG_MIN_COVER * len(ticks):
            log.info("pegs: %s left out, read on %d of %d ticks", key, len(pts), len(ticks))
            continue
        name = symbols.get(key, key)
        # a shorter run than the post's span, from its last method step: the line says since when
        after = (f" (since {datetime.fromtimestamp(since[key], UTC).strftime('%-d %b')})"
                 if since.get(key, 0) > ts[lo] + 86400 else "")
        if key in STABLES and liq.get(key, 0) >= MIN_LIQUIDITY_USD:
            inside = sum(abs(v) <= PEG_BAND for _, v in pts) / len(pts)
            worst_t, worst = held_worst(pts, HELD_SAMPLES)
            stable.append((inside, name + after, worst, worst_t))
        elif key in REFERENCES and (key == "CC" or liq.get(key, 0) >= MIN_LIQUIDITY_USD):
            ref.append((name, REFERENCES[key][1] + after, statistics.median(v for _, v in pts)))
    if not stable and not ref:
        return None
    return {"span": span, "stable": sorted(stable, key=lambda x: (-x[0], x[1])),
            "ref": sorted(ref, key=lambda x: -abs(x[2]))}


def pegs_post(history: dict, tokens: list[dict], symbols: dict[str, str], now: int) -> Post | None:
    """The week's stablecoins and premiums (``pegs_stats``) for the channel."""
    st = pegs_stats(history, tokens, symbols, now)
    if st is None:
        return None
    lines = [f"💵 <b>Stablecoins on Canton</b>, {st['span']}"]
    for inside, name, worst, worst_t in st["stable"]:
        line = f"{html.escape(name)}: within 0.5% of $1 {peg_share(inside)} of the time"  # Telegram HTML
        if abs(worst) > PEG_BAND:
            line += f", furthest {signed(worst, 2)} held 30 min ({_day(worst_t)})"
        lines.append(line)
    if st["ref"]:
        lines += ["", "🌍 <b>Against outside prices</b>, median"]
        lines += [f"{html.escape(name)} {signed(p, 2)} vs {html.escape(label)}" for name, label, p in st["ref"]]
    lines += ["", "Read every five minutes from Canton pools and order books.",
              f'🔗 <a href="{SITE}/#premium">Live premiums</a>']
    return Post("pegs", "\n".join(lines))


# === preview ===============================================================

def preview(api: Path, out: Path, state: Path, now: int) -> list[Post]:
    """Every kind built from today's data, whatever the weekday; the execution post with whatever
    history there is. For a look at the formats, never for the channel."""
    def load(p: Path, default):
        try:
            return json.loads(p.read_text())
        except (OSError, ValueError):
            return default

    tokens = load(api / "tokens.json", {}).get("tokens", [])
    w = load(api / "weekly.json", None)
    card_v = {p.parent.name: int(p.stat().st_mtime) for p in (out / "venues").glob("*/card.png")}
    published = load(out / "venues" / "published.json", {})
    posts = []
    if w:
        posts.append(weekly_post(w, datetime.fromisoformat(w["slug"]).replace(tzinfo=UTC) + timedelta(days=1)))
    turn = 0
    for _ in range(2):
        post, turn = venue_post(published, turn, card_v)
        posts.append(post)
    samples = read_exec(state / "exec", now)
    posts.append(execution_post(samples) if len(samples) >= MIN_EXEC_HOURS else
                 execution_post(samples * MIN_EXEC_HOURS) if samples else None)
    posts.append(pegs_post(load(api / "history.json", {}), tokens, {t["key"]: t["symbol"] for t in tokens}, now))
    return [p for p in posts if p]


def main() -> None:
    """Send ``preview`` to the founder's chat (CONTACT_CHAT_ID, the contact form's), not the channel.

        python channel.py --api /var/www/canton-venues/api/v1 --out /var/www/canton-venues
    """
    import argparse
    import os
    import time

    import tgapi

    ap = argparse.ArgumentParser(description="Send one of each channel post to the founder's chat.")
    ap.add_argument("--api", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--state", type=Path, help="default: <out>-state")
    args = ap.parse_args()
    state = args.state or args.out.with_name(args.out.name + "-state")
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("CONTACT_CHAT_ID")
    if not (token and chat):
        raise SystemExit("TELEGRAM_BOT_TOKEN and CONTACT_CHAT_ID are needed")
    for post in preview(args.api, args.out, state, int(time.time())):
        body = f"[preview: {post.kind}]\n\n{post.html}"
        # over IPv4 (tgapi); the request carries the bot token: print only the status
        if post.photo:
            status = tgapi.call(token, "sendPhoto", {"chat_id": chat, "photo": post.photo, "caption": body,
                                                     "parse_mode": "HTML"}, timeout=30)
        else:
            status = tgapi.call(token, "sendMessage", {"chat_id": chat, "text": body, "parse_mode": "HTML",
                                                       "disable_web_page_preview": "true"}, timeout=30)
        print(post.kind, status)


if __name__ == "__main__":
    main()
