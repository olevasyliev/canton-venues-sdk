"""Watchdog: tell the owner when cantonvenues.com stops refreshing, and again when it is back.

Every ten minutes (canton-venues-watchdog.timer) this reads the live ``summary.json`` through the
public URL, so a dead collector, a stopped nginx and an expired certificate all show the same way:
no fresh snapshot. The collector writes a snapshot every five minutes and stamps it with ``t``; a
tick that fails keeps the old snapshot and records ``error`` and ``error_t`` in the same file.

- snapshot older than ``STALE_S`` (30 min), or the URL does not answer: ONE Telegram message to the
  owner's chat, with the collector's last error when there is one;
- still stale: a reminder every ``REMIND_S`` (6 h), not on every run;
- fresh again: one message saying how long the site was stale.

A core venue (Cantex, Tradecraft) that stops answering no longer stops the collector: it is left
out and ``summary.json`` names it in ``down_since``. Left out for over ``STALE_S`` is told the same
way (one message, reminders, one message when it is back); a new trouble is told at once. Since
2026-10-14 the same goes for: any other priced venue out (``optional_down``), Temple's keyed books
not read (``temple_priced``), an outside source past its age limit (``sources``: CoinGecko 30 min,
candles and Tradecraft or Temple volume 1 h, DefiLlama 6 h), and a tick that fails on two runs in a
row (``status: error`` with a fresh ``t``: summary.json is the tick's last write). Since 2026-10-15:
Temple's CC/USDCx book unread for 30 min, three failed ticks in an hour, a fresh snapshot without a
CC price or tokens; a trouble that clears while others stay sends nothing, and "whole again" waits for
a second clear run. Since 2026-10-30: a Temple market that traded in 24h with no book of it read
(``temple_unread``), so a new listing is told the day it trades, not found by hand 11 days later.

Since 2026-11-10 the owner is told only what he can act on. Eleven days of Pool Party's API being out
(30 Oct to 10 Nov) sent him a reminder every six hours with nothing to do about it. Now a trouble the
site runs without (another priced venue out, an outside source old: ``MINOR``) is told once, after it
has lasted ``MINOR_S`` (a day), and never reminded; a Temple market we do not read is told once, at
once. Reminders are for what visitors see broken: the site not refreshing, a core venue out, Temple's
books unread, failing ticks, an empty snapshot. Every message ends with what to do. All of it, minor
or not and from the first half hour, is in summary.json, which the maintainer's session-start report
reads.

Since 2026-11-30 it also looks at the box it runs on (audit C-6), four checks summary.json cannot show,
each its own incident: one message when it starts, ending with what to do, one when it clears, no
reminders. Each is switched off by its env var set to 0 (``BOX``):

- free disk under 2 GB or 5% on the disk holding the state directory (``WATCHDOG_DISK``);
- the quote service (canton-venues-mcp) not answering a local quote on two runs in a row
  (``WATCHDOG_MCP``): /api/v1/quote, /api/v1/check and every MCP tool run on it;
- exit.json, execution.json, pools.json or tokens.json written over 30 min before a fresh snapshot
  (``WATCHDOG_FILES``): the tick writes them first, some inside a try/except that only logs;
- a canton-venues unit marked failed for over an hour (``WATCHDOG_UNITS``): an hourly job that
  failed once and passed its next run is not told.

Since 2026-12-31 a venue's 24h volume in doubt (guards.py) is an incident of its own (``doubts``): one message when it
has stood for ``ODD_S``, one a day while it lasts, one when it ends and how. Told once it used to end by itself.

A trading fee that a venue changed inside what a fee can be is taken by the site at once and told here once a change
(``fees``, from 2026-12-31): the site cannot tell a new price list from a slip, and either is in every price after fees.

Since 2026-12-02 every run ends by stamping its time in ``api/v1/alive.json`` (``ALIVE``). The outside check
(outside_check.py, on GitHub's machines every 30 min) reads it: while it is fresh the box speaks for itself;
when it goes old the box, or this watchdog, can no longer tell anyone, and the outside check tells the owner.

The bot and chat are the pair contact.py and crosscheck.py use (TELEGRAM_BOT_TOKEN, CONTACT_CHAT_ID
from the server's .env). What was last sent lives in ``--state`` (off the web root; the box's
incidents under ``box``), so a restart never repeats an alert. Written after the 13–14 Oct outage: a
new empty Cantex pool failed every tick for 22 hours and nothing told us.

    python watchdog.py --state /var/www/canton-venues-state/watchdog.json
    python watchdog.py --state ... --dry-run      # print, send nothing, keep the state
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

import gaps
from crosscheck import send

log = logging.getLogger("watchdog")

URL = "https://cantonvenues.com/api/v1/summary.json"
STALE_S = 30 * 60      # six missed five-minute ticks
REMIND_S = 6 * 3600    # while still stale, one reminder per six hours
MINOR_S = 24 * 3600    # a trouble the site runs without is told once it has lasted this long
ODD_S = 10 * 60        # an answer that cannot be so is told once it has stood three readings
SETTLES = (":size", ":still", ":depth")  # an "odd:" that ends by itself, or is the market's own doing: nothing to fix here
MINOR = ("venue:", "source:", "unread:", "odd:", "route:")  # trouble keys the site runs without: told once, no reminders
ACT = "\nVisitors see this. What to do: open a Canton session so it gets looked at."
NO_ACT = ("\nNothing for you to do: the site runs without it. No reminders, one message when it is back; "
          "it is on the next Canton session's start report.")
# an outside source read longer ago than this is a trouble (summary.json ``sources``: last good read)
SOURCE_MAX_AGE_S = {"gecko": 30 * 60, "candles": 3600, "tc_volume": 3600, "tc_v7_volume": 3600, "temple_volume": 3600, "temple_tickers": 3600,
                    "oneswap_volume": 3600, "supanova_volume": 3600, "cardiv_volume": 3600,
                    "llama": 6 * 3600, "temple_cc_book": 30 * 60}
SOURCE_NAME = {"gecko": "CoinGecko prices", "candles": "Cantex candles", "tc_volume": "Tradecraft volume",
               "tc_v7_volume": "Tradecraft's V7 volume (its total is V4 alone without it)",
               "temple_volume": "Temple settled volume", "temple_tickers": "Temple's public market list",
               "oneswap_volume": "OneSwap's volume", "supanova_volume": "Supanova's volume",
               "cardiv_volume": "Cardiv's volume",
               "llama": "DefiLlama TVL",
               "temple_cc_book": "Temple's CC book (CC is priced by the pools alone without it)"}
# this many failed ticks in an hour (of about 12) is a trouble: the watchdog sees every other tick at
# most, so a tick failing every third time never failed "on two runs in a row" (2026-10-15 replay)
FLAKY_TICKS_1H = 3
UNREAD_NAMED = 3  # up to this many unread Temple markets each have their own line
# trouble keys that are not a venue (a core venue's key is its bare id)
NOT_VENUE = ("temple_book", "error", "flaky", "empty", "unreadable")
NAMES = {"poolparty": "Pool Party", "oneswap": "OneSwap", "supanova": "Supanova", "cardiv": "Cardiv", "rocky_perp": "Rocky perps"}

# --- the box itself (30 Nov 2026, audit C-6) ------------------------------------------------------
API_DIR = Path("/var/www/canton-venues/api/v1")
# the disk is shared with other projects (38 GB, 79% used on 30 Nov 2026); a full one stops the
# collector at its next write and can tear the market archive mid-append
DISK_MIN_FREE = 2 * 1024**3
DISK_MIN_SHARE = 0.05
# The founder declined "watch /mcp" on 3 Nov 2026: a probe of the public endpoint. This is not that:
# one GET on 127.0.0.1, never through nginx (so in no access log), of the paid quote path's own code,
# the process behind /api/v1/quote, /api/v1/check and every MCP tool. One failure is a restart (every
# deploy restarts it); two runs in a row (ten minutes apart) is an incident.
MCP_URL = "http://127.0.0.1:8097/quote?sell=CC&buy=USDCx&amount_usd=1000"
# written by every tick before summary.json, exit.json inside a try/except that only logs (collect.py):
# a fresh snapshot with one of these this much older means its write failed and only the journal knows
WATCHED_FILES = ("exit.json", "execution.json", "pools.json", "tokens.json")
FILE_BEHIND_S = 30 * 60
# a oneshot stays "failed" until its next run: an hour and more is a job that failed twice in a row
# (hourly: quote check, Arkiv) or a daily one that failed; one hourly failure is not worth a message
UNIT_HOLD_S = 65 * 60
UNIT_NAMES = {"canton-venues.service": "the collector", "canton-venues-mcp.service": "the quote and MCP server",
              "canton-venues-contact.service": "the contact form",
              "canton-venues-quotecheck.service": "the hourly quote check, which the channel's alerts wait on",
              "canton-venues-arkiv.service": "the hourly Arkiv log", "canton-venues-crosscheck.service":
              "the daily cross-check", "canton-venues-weekly.service": "the weekly card",
              "canton-venues-study.service": "the daily spread study",
              "canton-venues-selfcheck.service": "the hourly self-check of the published figures"}
# check -> (env var that turns it off when 0, runs in a row before it is an incident, seconds held)
BOX = {"disk": ("WATCHDOG_DISK", 1, 0), "mcp": ("WATCHDOG_MCP", 2, 0),
       "files": ("WATCHDOG_FILES", 1, 0), "units": ("WATCHDOG_UNITS", 1, UNIT_HOLD_S)}
BOX_ACT = "\nWhat to do: open a Canton session so it gets looked at."
# stamped at the end of every run, whatever was sent; outside_check.py reads it through the public URL
ALIVE = API_DIR / "alive.json"


def _name(v: str) -> str:
    return NAMES.get(v, v.capitalize())


def _when(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%d %b %H:%M UTC").lstrip("0")


def _ago(seconds: float) -> str:
    return f"{seconds / 60:.0f} min" if seconds < 7200 else f"{seconds / 3600:.1f} h"


def fetch(url: str = URL, now: datetime | None = None) -> tuple[dict | None, str | None]:
    """The live summary, or None and the reason it could not be read."""
    now = now or datetime.now(UTC)
    try:
        # ?t= skips any cache between us and the file, as the site's own polling does
        # a name of its own: Cloudflare's browser check refuses Python's default one (403, seen 29 Dec 2026)
        req = urllib.request.Request(f"{url}?t={int(now.timestamp())}", headers={"User-Agent": "canton-venues-watchdog"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read()), None
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {getattr(exc, 'code', '') or exc}"[:200]


def troubles(summary: dict, now_s: float, error_seen: bool) -> dict[str, tuple[float, str]]:
    """What is wrong on a fresh snapshot, held past its limit: key -> (since, line). A core venue's key
    is its id; others are prefixed (``venue:``, ``source:``) or ``temple_book``, ``error``, ``flaky``,
    ``empty``, ``unreadable``. A summary of the wrong shape is a trouble, never a crash."""
    try:
        return _troubles(summary, now_s, error_seen)
    except Exception as exc:  # noqa: BLE001
        return {"unreadable": (now_s, f"The snapshot could not be read: {html.escape(type(exc).__name__)}.")}


def _funding_said(x: dict, names: str) -> str:
    if not (step := x.get("step")):
        return f"it states a funding rate of {x['stated']:.1%} an hour on {names}. Shown as unknown"
    also = f", and one of over 4% on {html.escape(', '.join(x['over'][:4]))}" if x.get("over") else ""
    return (f"its funding rate went from {gaps.rate_words(step['was'])} to {gaps.rate_words(step['now'])} an hour on "
            f"{html.escape(step['name'])} between two readings{also} (in all: {names}). That reads as a change of units. Shown as unknown "
            "until it is back near the last rate we took, or within a day of falling under 0.05% an hour")


def _odd_line(x: dict) -> str:
    if x["kind"] == "depth":  # a token's, over every venue
        return (f"{html.escape(x.get('name') or x['token'])}'s depth fell {gaps.depth_words(x)} at {_when(x['since'])}, over the venues we read, and has not "
                "come back. A maker may have taken the quotes away, or a venue renamed the token. The site shows what is there and says so.")
    name, names = _name(x["venue"]), html.escape(", ".join((x.get("names") or [])[:4]))
    what = {
        "fee": lambda: f"it states a fee of {x['stated']:.4%} on {names}, which cannot be right. The last good fee is used",
        "reserves": lambda: f"the reserves of {x['n']} of its {x['of']} pools all moved at once by {x['times']:,.3g} times. "
                            "The site leaves the venue out",
        "funding": lambda: _funding_said(x, names),
        "pool": lambda: f"the price of {names} jumped over three times and no other market agrees. Left out",
        "list": lambda: f"{x['gone']} of its {x['of']} {'live ' if x.get('live') else ''}markets {'is' if x['gone'] == 1 else 'are'} gone from its list ({names}). It may have "
                        f"renamed {'it' if x['gone'] == 1 else 'them'}, or moved {'it' if x['gone'] == 1 else 'them'} to a route we do not read",
        "levels": lambda: f"its order books come with {x['now']} levels instead of {x['was']}. Its depth reads low",
        "size": lambda: f"the size of {names} changed {gaps.size_words(x['times'])} in one reading. Left out. If somebody added or took out "
                        "liquidity, it is counted again by itself after an hour",
        "price": lambda: (f"the price of {names} is {gaps.jump_words(x['prices'])}" if len(x["prices"]) == 1 else
                          f"the prices of {names} are far from their last ones and from the other venues'") + ". Left out until back in line",
        "quote": lambda: f"{html.escape(next(iter(x['quotes'])))} trades at {gaps.price(next(iter(x['quotes'].values())))} there, which is no "
                         f"dollar. The books quoted in it ({names}) are left out",
        "still": lambda: f"{names} {'has' if len(x['names']) == 1 else 'have'} not changed while the price on other venues moved away. "
                         f"Left out until {'it moves' if len(x['names']) == 1 else 'they move'}",
    }.get(x["kind"], lambda: "it answered something that cannot be so")()
    return f"{name}, since {_when(x['since'])}: {what}. The site says so."


def _route_line(x: dict) -> str:
    """Books read by the venue's other route in place of the usual one (temple_routes.py), or, ``compare``, books our own
    comparison of the two routes failed on, or, ``unchecked``, an hour without one book by that other route."""
    name, error = _name(x["venue"]), f" ({x['error']})" if x.get("error") else ""
    if x["kind"] == "compare":
        return html.escape(f"{name}, since {_when(x['since'])}: we hold the order books read with our account key against its public "
                           f"ones, and the comparison itself fails ({gaps.listed(x['names'], 4)}: {x['error']}). The site shows these books "
                           "as our account key gives them, so nothing is missing. The fault is in our own code.", quote=False)
    if x["kind"] == "unchecked":
        return html.escape(f"{name}, since {_when(x['since'])}: its public route has given no order book we can use{error}. The site shows the "
                           "books as our account key gives them, so nothing is missing, and they are not being held against anything.", quote=False)
    return html.escape(f"{name}, since {_when(x['since'])}: {gaps.route_words(x)}{error}. The site reads the same books from {name}'s "
                       "public route instead, so no price or depth is missing, and a note beside them says so.", quote=False)


def _troubles(summary: dict, now_s: float, error_seen: bool) -> dict[str, tuple[float, str]]:
    out: dict[str, tuple[float, str]] = {}
    for v, since in sorted((summary.get("down_since") or {}).items()):
        if now_s - since > STALE_S:
            out[v] = (since, f"{_name(v)} has not answered since {_when(since)}, {_ago(now_s - since)} ago. "
                             "The site runs without its prices.")
    for v, since in sorted((summary.get("optional_down") or {}).items()):
        if now_s - since > STALE_S:
            still = (summary.get("stale_feeds") or {}).get(v)  # it answers, with the same data every time
            out[f"venue:{v}"] = (since, f"{_name(v)}'s public feed has not changed since {_when(still)}, "
                                        f"{_ago(now_s - still)} ago. The site leaves it out and says so."
                                 if still else
                                 f"{_name(v)} has not been read since {_when(since)}, {_ago(now_s - since)} ago.")
    for v, since in sorted((summary.get("halted") or {}).items()):  # the venue's own doing: nothing to fix here
        if now_s - since > STALE_S:
            out[f"venue:{v}"] = (since, f"{_name(v)} has halted every one of its markets, last seen open {_when(since)}, "
                                        f"{_ago(now_s - since)} ago. The site shows its volume only and says so.")
    sources = summary.get("sources") or {}
    book_t = sources.get("temple_book")
    if summary.get("temple_priced") is False and (book_t is None or now_s - book_t > STALE_S):
        left = any(x["venue"] == "temple" and x["kind"] in ("price", "quote", "still") for x in summary.get("odd") or [])
        why = summary.get("temple_error") or ("they answer, and each is left out for its price" if left else "its API or our key")
        out["temple_book"] = (book_t or now_s, f"Temple's order books are not read ({html.escape(str(why)[:200])}): "
                                               "Temple shows volume only"
                                               + (f", since {_when(book_t)}." if book_t else "."))
    for x in summary.get("odd") or []:  # what a venue answered that cannot be so (guards.py): it may need a fix here
        if x["kind"] in ("route", "compare", "unchecked"):  # nothing is missing on the site: a trouble of its own, with nothing to do about it
            if now_s - x["since"] > ODD_S:
                out[f"route:{x['venue']}{'' if x['kind'] == 'route' else ':' + x['kind']}"] = (x["since"], _route_line(x))
            continue
        if x["kind"] != "volume" and now_s - x["since"] > ODD_S:  # a volume in doubt: ``doubts``
            out[f"odd:{x.get('token') or x['venue']}:{x['kind']}"] = (x["since"], _odd_line(x))
    # a Temple market that trades while we read no book of it (BETH/USDCx, $30M over 11 days from 19 Oct
    # 2026, seen by hand): it is in Temple's volume only, in no price, depth, comparison or exit
    unread = sorted((summary.get("temple_unread") or {}).items())
    if len(unread) > UNREAD_NAMED:  # many at once is one event at Temple, told once (29 Dec 2026: every
        # pair moved from USDCx to USDC, sixteen lines in one message)
        out["unread"] = (now_s, f"{len(unread)} of Temple's markets traded in 24h and we read no order book of them, so "
                                f"prices, depth and exits come without them: {html.escape(', '.join(s for s, _ in unread[:12]))}"
                                f"{' and more' if len(unread) > 12 else ''}. Temple may have renamed or moved its pairs.")
        unread = []
    for sym, v in unread:
        much = "in 24h, how much in dollars we cannot tell" if v is None else f"${v:,.0f} in 24h"
        out[f"unread:{sym}"] = (now_s, f"Temple's {html.escape(sym)} traded {much}, a market "
                                       "we do not read: in no price, depth or exit.")
    for venue, markets in sorted((summary.get("unread_markets") or {}).items()):  # the same on Kora or Edel
        for sym, v in sorted(markets.items(), key=lambda kv: -kv[1])[:UNREAD_NAMED]:
            out[f"unread:{venue}:{sym}"] = (now_s, f"{_name(venue)}'s {html.escape(sym)} traded ${v:,.0f} in 24h, a market "
                                                   "we do not read: in no price, depth or exit.")
    for src, limit in SOURCE_MAX_AGE_S.items():
        if sources.get(src) is not None and now_s - sources[src] > limit:
            out[f"source:{src}"] = (sources[src], f"{SOURCE_NAME[src]} last read {_when(sources[src])}, "
                                                  f"{_ago(now_s - sources[src])} ago.")
    if summary.get("status") == "error" and error_seen:
        since = summary.get("error_t") or now_s
        out["error"] = (since, f"A tick failed on two runs in a row: {html.escape(str(summary.get('error'))[:300])}")
    elif (n := summary.get("failed_ticks_1h") or 0) >= FLAKY_TICKS_1H:
        last = summary.get("last_error") or {}
        out["flaky"] = (last.get("t") or now_s, f"{n} ticks failed in the last hour"
                        + (f", the last: {html.escape(str(last.get('error'))[:300])}" if last.get("error") else "."))
    # a fresh "ok" snapshot that carries nothing is not a working site
    if summary.get("status") == "ok" and (("cc_usd" in summary and not summary["cc_usd"])
                                           or ("tokens" in summary and not summary["tokens"])):
        out["empty"] = (now_s, "The snapshot is fresh but has no CC price or no tokens.")
    return out


DOUBT_REMIND_S = 24 * 3600
DOUBT_KEEP_S = 7 * 86400  # one that went without an end (a venue gone for good) is forgotten after this
ENDED = {"second": lambda x: f"By {x['source']} it is the same figure, {_dollars(x['now'])}, so it is real",
         "back": lambda x: f"The venue reports {_dollars(x['now'])} now, in line with the last figure we confirmed",
         "hand": lambda x: f"The figure it reports, {_dollars(x['now'])}, was accepted by hand"}


def _dollars(v: float) -> str:
    return gaps._usd(v) if v else "$0"


def _doubt_lines(x: dict) -> list[str]:
    """What the venue reports, what stands on the site instead, and what to do about it."""
    name, perps = _name(x["venue"]), x.get("perps")
    why, use = gaps.volume_words(name, x, _when, perps)
    total = "perps total" if perps else "volume total"
    if x.get("counted") is not None:
        use += f" That stands for an hour at most; then it is out of the {total} and of every figure made of it."
    return [html.escape(why, quote=False), html.escape(f"{use} The note beside the {total} says so.", quote=False)]


def doubts(summary: dict, state: dict, now_s: float) -> tuple[list[str], dict]:
    """The messages about volumes in doubt, and what was told: venue -> {since, told, seen}."""
    out, held = [], {v: dict(x) for v, x in state.items()}
    standing = {x["venue"]: x for x in summary.get("odd") or [] if x["kind"] == "volume"}
    ended = {(x["venue"], x["since"]): x for x in summary.get("volume_doubts_ended") or []}
    for v, told in list(held.items()):
        if end := ended.get((v, told["since"])):
            out.append(f"<b>{_name(v)}'s 24h volume is settled</b>\n{html.escape(ENDED[end['how']](end), quote=False)}. It was in doubt "
                       f"for {_ago(end['t'] - told['since'])}, since {_when(told['since'])}, and is counted again."
                       "\nNothing for you to do.")
            del held[v]
        elif v in standing and standing[v]["since"] != told["since"] or now_s - told["seen"] > DOUBT_KEEP_S:
            del held[v]
    for v, x in sorted(standing.items()):
        old = held.get(v)
        if old:
            old["seen"] = now_s
        if now_s - x["since"] <= ODD_S or old and now_s - old["told"] < DOUBT_REMIND_S:
            continue
        if old:
            do = ("What to do: it has lasted a day or more, so open a Canton session to look at it."
                  if x.get("asks") else f"What to do: look at {_name(v)}'s own site. If the figure there is real, open a Canton "
                  "session to accept it. If it is not, nothing: the site runs without it.")
            head = f"<b>{_name(v)}'s 24h volume is still in doubt</b>, since {_when(x['since'])}"
        else:
            do = ("Nothing for you to do: the site asks its second source again every five minutes and counts the figure as soon "
                  "as the two agree. I write when it ends, and once a day until then." if x.get("asks") else
                  f"What to do: look at {_name(v)}'s own site. If the figure there is real, open a Canton session to accept it. If it "
                  "is not, nothing: the site runs without it. I write when it ends, and once a day until then.")
            head = f"<b>{_name(v)}'s 24h volume is in doubt</b>, since {_when(x['since'])}"
        out.append("\n".join([head, *_doubt_lines(x), do]))
        held[v] = {"since": x["since"], "told": now_s, "seen": now_s}
    return out, held


def fees(summary: dict, state: dict, now_s: float) -> tuple[list[str], dict]:
    """One message a venue about the fees it changed (summary.json ``fee_changes``), each change once, and what was told."""
    told = {k: t for k, t in state.items() if now_s - t < DOUBT_KEEP_S}
    new: dict[str, list[dict]] = {}
    for x in summary.get("fee_changes") or []:
        key = f"{x['venue']}:{x['name']}:{x['now']}:{x['t']}"
        if key not in told:
            new.setdefault(x["venue"], []).append(x)
            told[key] = now_s
    out = []
    for v, xs in sorted(new.items()):
        steps: dict[tuple, list[str]] = {}
        for x in xs:
            steps.setdefault((x["was"], x["now"]), []).append(gaps._market(x["name"]))
        lines = [f"{gaps.rate_words(was)} is now {gaps.rate_words(fee)} on {len(ms)} market{'' if len(ms) == 1 else 's'}: {gaps.listed(sorted(ms), 6)}."
                 for (was, fee), ms in sorted(steps.items(), key=lambda s: -len(s[1]))]
        out.append("\n".join([
            f"<b>{_name(v)} changed its trading fee</b>, {_when(min(x['t'] for x in xs))}", *(html.escape(x, quote=False) for x in lines),
            "The site took it at once: every price after fees there has the new fee in it.",
            f"What to do: check the fee on {_name(v)}'s own site. If it says the same, nothing. If it does not, open a Canton session."]))
    return out, told


def check(summary: dict | None, state: dict, now: datetime,
          fetch_error: str | None = None) -> tuple[str | None, dict]:
    """The message to send (None for none) and the state to keep."""
    told, fees_told = state.get("doubts") or {}, state.get("fees") or {}
    text, new = _check_site(summary, {k: v for k, v in state.items() if k not in ("doubts", "fees")}, now, fetch_error)
    t = (summary or {}).get("t")
    if t is not None and now.timestamp() - t <= STALE_S:
        try:
            more, told = doubts(summary, told, now.timestamp())
            text = "\n\n".join([*([text] if text else []), *more]) or None
        except Exception as exc:  # noqa: BLE001 - as ``troubles``: a summary of the wrong shape is no crash
            log.warning("volumes in doubt could not be read: %s", type(exc).__name__)
        try:
            more, fees_told = fees(summary, fees_told, now.timestamp())
            text = "\n\n".join([*([text] if text else []), *more]) or None
        except Exception as exc:  # noqa: BLE001
            log.warning("changed fees could not be read: %s", type(exc).__name__)
    return text, new | ({"doubts": told} if told else {}) | ({"fees": fees_told} if fees_told else {})


def _check_site(summary: dict | None, state: dict, now: datetime,
                fetch_error: str | None = None) -> tuple[str | None, dict]:
    now_s = now.timestamp()
    t = (summary or {}).get("t")
    fresh = t is not None and now_s - t <= STALE_S
    # a tick that failed on this run and the last one is a trouble even on a fresh snapshot
    erring = fresh and (summary or {}).get("status") == "error"
    down = troubles(summary or {}, now_s, bool(state.get("error_seen"))) if fresh else {}
    # a trouble the site runs without waits a day before it is told (a new Temple market: told at once)
    down = {k: v for k, v in down.items()
            if not k.startswith(MINOR) or k.startswith(("unread:", "odd:", "route:")) or now_s - v[0] > MINOR_S}
    seen = {"error_seen": now_s} if erring else {}
    if fresh and not down:
        if not state.get("alerted"):
            return None, seen
        # what was told of Temple's two routes is not over while none of its books is read: that is told by itself, after
        # half an hour, and "fine again" ten minutes into it would be the opposite of what happens
        if summary.get("temple_priced") is False and any(k.startswith("route:temple") for k in state.get("venues", [])):
            return None, {k: v for k, v in state.items() if k != "clear_seen"} | seen
        if state.get("kind") == "venues" and not state.get("clear_seen"):
            # clear once is not back: one more clear run first (a venue read once between two
            # 30-minute gaps paged "missing", "whole again", "missing" within 20 min)
            return None, {**state, "clear_seen": now_s, **seen}
        if state.get("kind") == "venues":
            keys = state.get("venues", [])
            if all(":" not in k and k not in NOT_VENUE for k in keys):
                names = ", ".join(_name(v) for v in keys)
                return (f"<b>cantonvenues.com has every venue again</b>\n{names} answering again, "
                        f"out for {_ago(now_s - state['since'])}."), seen
            return (f"<b>cantonvenues.com is whole again</b>\nEverything told since {_when(state['since'])} "
                    f"is fine again ({_ago(now_s - state['since'])})."), seen
        last = state.get("last_t")
        gap = f"no fresh snapshot for {_ago(t - last)} (since {_when(last)})" if last else \
            "the site had not answered"
        return f"<b>cantonvenues.com is fresh again</b>\nSnapshot {_when(t)}; {gap}.", {}

    kind = "venues" if fresh else "stale"
    alerted = state.get("alerted")
    # A reminder only for troubles already told; a new one (the site stops, another venue goes) is told
    # now. One that clears while others stay is not a message (it re-announced the rest as new).
    prev = state.get("venues", []) if state.get("kind", "stale") == kind else None
    same = prev is not None and set(down) <= set(prev)
    minor = fresh and all(k.startswith(MINOR) for k in down)
    if alerted and same and (minor or now_s - alerted < REMIND_S):
        return None, ({k: v for k, v in state.items() if k != "clear_seen"} | {"venues": list(down)}
                      if fresh else state)
    still = "still " if alerted and same else ""
    if fresh:
        venue = any(":" not in k and k not in NOT_VENUE or k.startswith("venue:") for k in down)
        head = ("is {still}missing a venue" if venue else "is {still}failing a tick" if "error" in down
                else "{still}cannot compare its two routes to order books" if all(k.endswith((":compare", ":unchecked")) for k in down)
                else "{still}reads order books by another route" if all(k.startswith("route:") for k in down)
                else "is {still}short of data").format(still=still)
        lines = [f"<b>cantonvenues.com {head}</b>"] + [line for _, line in down.values()]
        return "\n".join(lines) + (NO_ACT if minor and not any(k.startswith("odd:") and not k.endswith(SETTLES) for k in down) else ACT), {"alerted": now_s, "kind": "venues", "venues": list(down),
                                  "since": min(since for since, _ in down.values()), **seen}
    last = t if t is not None else state.get("last_t")
    lines = [f"<b>cantonvenues.com {'still not' if still else 'is not'} refreshing</b>"]
    if t is None:
        lines.append(f"The site did not answer: {html.escape(fetch_error or 'no snapshot time')}.")
    if last:
        lines.append(f"Last snapshot {_when(last)}, {_ago(now_s - last)} ago.")
    if summary and summary.get("status") == "error" and summary.get("error"):
        at = f" at {_when(summary['error_t'])}" if summary.get("error_t") else ""
        lines.append(f"Collector error{at}: {html.escape(str(summary['error'])[:300])}")
    return "\n".join(lines) + ACT, {"alerted": now_s, "kind": "stale", "last_t": last}


# --- the box itself (30 Nov 2026) -----------------------------------------------------------------
# Each check gives its troubles (key -> line), {} when all is well, or None when it could not look
# (no such directory, no systemctl): an incident already told then stands as it was, never "cleared".

def disk_trouble(path: Path) -> dict[str, str] | None:
    try:
        u = shutil.disk_usage(path)
    except OSError:
        return None
    if u.free >= DISK_MIN_FREE and u.free >= DISK_MIN_SHARE * u.total:
        return {}
    return {"disk": f"{u.free / 1024**3:.1f} GB free of {u.total / 1024**3:.0f} GB ({u.free / u.total:.0%}) "
                    "on the disk holding the site's records."}


def mcp_trouble(url: str = MCP_URL) -> dict[str, str]:
    # no proxy, whatever the environment says: this is the service on this box
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=10) as r:
            if r.status == 200:
                return {}
            why = f"HTTP {r.status}"
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode(errors="replace")[:200]
        except Exception:  # noqa: BLE001
            body = ""
        why = f"HTTP {exc.code}" + (f" {body}" if body else "")
    except Exception as exc:  # noqa: BLE001
        why = f"{type(exc).__name__}: {getattr(exc, 'reason', '') or exc}"
    return {"mcp": f"A quote asked on the box itself failed: {html.escape(why[:300])}."}


def files_trouble(api: Path, summary: dict | None, now_s: float) -> dict[str, str] | None:
    t = (summary or {}).get("t")
    if not isinstance(t, int | float) or now_s - t > STALE_S or not api.is_dir():
        return None  # the snapshot is old itself (told above), or this box has no API files
    out = {}
    for name in WATCHED_FILES:
        try:
            written = (api / name).stat().st_mtime
        except OSError:
            out[f"files:{name}"] = f"{name} is missing."
            continue
        if t - written > FILE_BEHIND_S:
            out[f"files:{name}"] = f"{name} last written {_when(written)}, {_ago(t - written)} before the snapshot."
    return out


def units_trouble(run_cmd: Callable = subprocess.run) -> dict[str, str] | None:
    try:
        r = run_cmd(["systemctl", "--failed", "--no-legend", "--plain", "--no-pager", "canton-venues*"],
                    capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None  # no systemctl here (a laptop, a container): nothing known
    if r.returncode != 0:
        return None
    out = {}
    for line in r.stdout.splitlines():
        unit = (line.replace("●", " ").split() or [""])[0]
        if unit.startswith("canton-venues"):
            what = UNIT_NAMES.get(unit)
            out[f"units:{unit}"] = html.escape(unit) + (f" ({what})" if what else "") + " is marked failed."
    return out


def check_on(name: str, env: Mapping[str, str] = os.environ) -> bool:
    return env.get(BOX[name][0], "1").strip().lower() not in ("0", "off", "no", "false")


def probe_box(summary: dict | None, now: datetime, state_dir: Path, api: Path = API_DIR,
              mcp_url: str = MCP_URL, env: Mapping[str, str] = os.environ,
              run_cmd: Callable = subprocess.run) -> dict[str, dict[str, str] | None]:
    """What each check that is on finds now (a check switched off is left out)."""
    found: dict[str, dict[str, str] | None] = {}
    if check_on("disk", env):
        found["disk"] = disk_trouble(state_dir)
    if check_on("mcp", env):
        found["mcp"] = mcp_trouble(mcp_url)
    if check_on("files", env):
        found["files"] = files_trouble(api, summary, now.timestamp())
    if check_on("units", env):
        found["units"] = units_trouble(run_cmd)
    return found


def _box_text(check: str, lines: list[str]) -> str:
    body = "\n".join(lines)
    if check == "disk":
        return (f"<b>cantonvenues.com: the server's disk is nearly full</b>\n{body}\nA full disk stops the "
                "collector at its next write; the box's other projects share this disk." + BOX_ACT)
    if check == "mcp":
        return (f"<b>cantonvenues.com: the quote service is not answering</b>\n{body}\n/api/v1/quote, "
                "/api/v1/check and the MCP tools (Claude, ChatGPT) run on it." + ACT)
    if check == "files":
        return (f"<b>cantonvenues.com: part of the data is not refreshing</b>\n{body}\nThe snapshot is fresh, "
                "so the site looks live while these files are old." + ACT)
    return f"<b>cantonvenues.com: a background job failed</b>\n{body}" + BOX_ACT


def _box_clear(check: str, keys: list[str], since: float, now_s: float) -> str:
    took = _ago(now_s - since)
    if check == "disk":
        return f"<b>cantonvenues.com: disk space is fine again</b>\nOver 2 GB and 5% free; short for {took}."
    if check == "mcp":
        return f"<b>cantonvenues.com: the quote service answers again</b>\nOut for {took}."
    names = ", ".join(html.escape(k.partition(":")[2]) for k in keys)
    if check == "files":
        return f"<b>cantonvenues.com: the data is whole again</b>\n{names} written again, after {took}."
    return f"<b>cantonvenues.com: no failed job now</b>\n{names} ran again, {took} after it was first seen failed."


def box_check(prev: dict, found: dict[str, dict[str, str] | None], now_s: float
              ) -> tuple[list[tuple[str, dict]], dict]:
    """The box's incidents: the messages to send, each with the state entries to put back if it is not
    delivered (so the next run tries again), and the state to keep. An entry is ``{"since", "n"}``
    (first seen, runs in a row) and ``told`` once its message went out."""
    new = {k: v for k, v in prev.items() if found.get(k.partition(":")[0]) is None}  # checks that did not look
    messages: list[tuple[str, dict]] = []
    for check, troubles in found.items():
        if troubles is None:
            continue
        _, runs, hold = BOX[check]
        told: list[str] = []
        undo: dict = {}
        for key, line in sorted(troubles.items()):
            p = prev.get(key) or {}
            e = {"since": p.get("since", now_s), "n": p.get("n", 0) + 1}
            if p.get("told"):
                e["told"] = p["told"]
            elif e["n"] >= runs and now_s - e["since"] >= hold:
                undo[key] = dict(e)
                e["told"] = now_s
                told.append(line)
            new[key] = e
        if told:
            messages.append((_box_text(check, told), undo))
        gone = sorted(k for k, p in prev.items() if k.partition(":")[0] == check and k not in troubles)
        cleared = [k for k in gone if prev[k].get("told")]  # never told: a blip, dropped without a word
        if cleared:
            since = min(prev[k].get("since", now_s) for k in cleared)
            messages.append((_box_clear(check, cleared, since, now_s), {k: prev[k] for k in cleared}))
    return messages, new


def run(state_path: Path, now: datetime | None = None,
        get: Callable[[], tuple[dict | None, str | None]] = fetch,
        deliver: Callable[[str], bool] = send,
        box: Callable[[dict | None, datetime], dict] | None = None,
        alive: Path | None = None) -> str | None:
    """One check; sends at most one message about the site (and one per incident of the box when ``box``
    looks at it) and keeps the state for the next run. Returns the site's message when it was sent.
    Stamps the run's time in ``alive`` at the end, for the outside check."""
    now = now or datetime.now(UTC)
    try:
        state = json.loads(state_path.read_text())
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    held = state.get("box") if isinstance(state.get("box"), dict) else {}
    site = {k: v for k, v in state.items() if k != "box"}
    summary, error = get()
    text, new_site = check(summary, site, now, error)
    sent = None
    if text is None:
        log.info("nothing to send: %s", "fresh" if not new_site else "stale, already reported")
    elif deliver(text):
        log.info("sent: %s", text.splitlines()[0])
        sent = text
    else:
        # not delivered: keep the old state, so the next run tries again
        log.warning("not sent, will retry next run: %s", text.splitlines()[0])
        new_site = site
    new_box = held
    if box is not None:
        messages, new_box = box_check(held, box(summary, now), now.timestamp())
        for msg, undo in messages:
            if deliver(msg):
                log.info("sent: %s", msg.splitlines()[0])
            else:
                log.warning("not sent, will retry next run: %s", msg.splitlines()[0])
                new_box.update(undo)
    new_state = new_site | ({"box": new_box} if new_box else {})
    if new_state != state:
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(new_state))
        tmp.replace(state_path)
    if alive is not None:
        stamp(alive, now)
    return sent


def stamp(path: Path, now: datetime) -> None:
    """Write the run's time where the outside check reads it. A failed write is only logged: the outside
    check then tells the owner the box is silent, which is right, something on it is wrong."""
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"t": int(now.timestamp())}))
        tmp.replace(path)
    except OSError as exc:
        log.warning("alive.json not written: %s", type(exc).__name__)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--state", type=Path, required=True, help="what was last sent, kept between runs")
    ap.add_argument("--url", default=URL, help="the live summary.json")
    ap.add_argument("--api", type=Path, default=API_DIR, help="the API files on this box (their age)")
    ap.add_argument("--mcp-url", default=MCP_URL, help="a quote from the local MCP server")
    ap.add_argument("--alive", type=Path, default=ALIVE, help="stamped with the run's time, for the outside check")
    ap.add_argument("--dry-run", action="store_true", help="print the message, send nothing")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    def box(summary: dict | None, now: datetime) -> dict:
        return probe_box(summary, now, args.state.parent, args.api, args.mcp_url)

    if args.dry_run:
        try:
            state = json.loads(args.state.read_text())
        except (OSError, ValueError):
            state = {}
        summary, error = fetch(args.url)
        now = datetime.now(UTC)
        text, _ = check(summary, {k: v for k, v in state.items() if k != "box"}, now, error)
        print(text if text is not None else f"nothing to send; snapshot {_when((summary or {}).get('t', 0))}")
        found = box(summary, now)
        print("box:", json.dumps(found))
        held = state.get("box") if isinstance(state.get("box"), dict) else {}
        for msg, _ in box_check(held, found, now.timestamp())[0]:
            print(msg)
        return
    run(args.state, get=lambda: fetch(args.url), box=box, alive=args.alive)


if __name__ == "__main__":
    main()
