"""Canton Venues MCP server: Canton DEX market data for AI agents.

Read-only. Every tool answers from the JSON the collector publishes, so the
numbers match https://cantonvenues.com exactly. Quotes for any amount are
priced from live pool reserves with each venue's own formula.

Two ways to run it:

    # remote, as hosted at https://cantonvenues.com/mcp
    python mcp_server.py --http --port 8097

    # local stdio, reading the public API over HTTPS
    python mcp_server.py

Data source: ``VENUES_API_DIR`` (the collector's output directory) when set,
otherwise ``VENUES_API_URL`` (default https://cantonvenues.com/api/v1). ``check_trade`` reads the
market archive under ``VENUES_STATE_DIR`` when set, otherwise the hosted ``/api/v1/check``.

Served over HTTP, the same answers are plain GET routes too: ``/quote`` (``quote``) and ``/check``
(``check_trade``), behind nginx as ``/api/v1/quote`` and ``/api/v1/check``.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import math
import os
import threading
import time
import unicodedata
from contextvars import ContextVar
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

import anyio
import gaps
import httpx
import model as m
import trade_check
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import Icon, ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

API_DIR = os.getenv("VENUES_API_DIR")
API_URL = os.getenv("VENUES_API_URL", "https://cantonvenues.com/api/v1").rstrip("/")
# the collector's state directory: its market archive (market_archive.py) answers check_trade; without
# it, check_trade asks the hosted server's /api/v1/check
STATE_DIR = os.getenv("VENUES_STATE_DIR")
CACHE_S = 30
SITE = "https://cantonvenues.com"
# data older than this is stale, as the web page says it (site/index.html: "Last good data" past 15
# minutes or when the collector's last tick failed)
STALE_S = 900

_cache: dict[str, tuple[float, object]] = {}
log = logging.getLogger("canton_venues.mcp")

# every tool only reads data the collector already published: nothing is executed, stored or sent
def read_only(title: str) -> ToolAnnotations:
    """The tool's annotations, its title included: the Claude directory reads the title from here."""
    return ToolAnnotations(title=title, read_only_hint=True, destructive_hint=False, idempotent_hint=True,
                           open_world_hint=False)
Symbol = Annotated[str, Field(description="Token symbol as Canton DEXes name it, e.g. CC (Canton Coin), CBTC, USDCx; "
                                          "list_tokens() gives every symbol")]

# one JSON line per tool call and per client handshake, in the state directory (never served): which tool,
# which client software, from where, when, and whether it answered. Arguments are not kept
# VENUES_CALL_LOG puts it in a directory of its own, the only place the service's user may write (25 Dec 2026)
CALL_LOG = (Path(os.environ["VENUES_CALL_LOG"]) if os.environ.get("VENUES_CALL_LOG")
            else Path(STATE_DIR) / "mcp-calls.jsonl" if STATE_DIR else None)
# 30 Nov 2026: a client name or tool name of any length went into the log, ~1 MB a request with no rate
# limit, so an anonymous client could fill the disk. Each is cut to LOG_FIELD_MAX characters, control
# characters out, and past LOG_MAX_BYTES the file moves to mcp-calls.jsonl.1 (the one before it goes)
LOG_FIELD_MAX = 80
LOG_MAX_BYTES = 20 * 1024 * 1024


def _field(x) -> str | None:
    """A client-supplied string as the log keeps it: control characters out, LOG_FIELD_MAX at most."""
    if x is None:
        return None
    s = str(x)[:4 * LOG_FIELD_MAX]  # what can survive the cut, before looking at every character
    return "".join(c for c in s if not unicodedata.category(c).startswith("C"))[:LOG_FIELD_MAX]


def _record_call(ctx, ok: bool) -> None:
    try:
        params = ctx.params or {}
        req = ctx.request
        client = getattr(req, "client", None)
        row = {"t": int(time.time()), "method": ctx.method, "ok": ok, "ip": client.host if client else None}
        if ctx.method == "tools/call":
            row["tool"] = _field(params.get("name"))
        else:
            info = params.get("clientInfo") or {}
            row["client"] = _field(f"{_field(info.get('name'))}/{_field(info.get('version'))}")
        try:
            if CALL_LOG.stat().st_size > LOG_MAX_BYTES:
                os.replace(CALL_LOG, CALL_LOG.with_name(CALL_LOG.name + ".1"))
        except FileNotFoundError:
            pass
        with CALL_LOG.open("a") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:  # the log never fails a call
        pass


# 29 Dec 2026: a check answers from the market archive, one trade at a time. Anyone may check any trade; past
# OLD_CHECKS a day per address, one older than OLD_DAYS (what the open history.json holds) is refused.
# 0, the default, is no limit: a copy of this server on its own archive. The hosted one sets it in
# deploy/canton-venues-mcp.service
OLD_DAYS = 8
OLD_CHECKS = int(os.getenv("VENUES_OLD_CHECKS", "0"))
OLD_CLIENTS_MAX = 50_000  # addresses remembered in a day; past it the count starts again
_old: dict = {"day": None, "n": {}}
_old_lock = threading.Lock()
_client: ContextVar[str | None] = ContextVar("client", default=None)


class OldChecksSpent(ToolError):
    """This address has used the day's checks of old trades."""


def _host(request) -> str | None:
    client = getattr(request, "client", None)
    return client.host if client else None


def _who(host: str | None) -> str:
    """Who a count is for, as nginx counts: an IPv4 address, or the /64 an IPv6 address sits in."""
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return host or "unknown"
    return str(ip) if ip.version == 4 else str(ipaddress.ip_network((ip, 64), strict=False))


def _count_old_check(when, host: str | None) -> None:
    """Count a check of a trade older than OLD_DAYS; raises OldChecksSpent past the day's OLD_CHECKS."""
    if not OLD_CHECKS:
        return
    try:
        t = trade_check.parse_time(when)
    except trade_check.CheckError:
        return  # check() says what is wrong with it
    now = time.time()
    if t >= now - OLD_DAYS * trade_check.DAY:
        return
    who, day = _who(host), int(now // trade_check.DAY)
    with _old_lock:
        if _old["day"] != day or len(_old["n"]) >= OLD_CLIENTS_MAX:
            _old.update(day=day, n={})
        n = _old["n"][who] = _old["n"].get(who, 0) + 1
    if n > OLD_CHECKS:
        raise OldChecksSpent(
            f"trades older than {OLD_DAYS} days: {OLD_CHECKS} checks a day per address, and today's are used "
            f"(they start again at midnight UTC). Newer trades are not counted. The whole archive as files is "
            f"part of Pro: {SITE}/pricing/")


async def log_calls(ctx, call_next):
    _client.set(_host(getattr(ctx, "request", None)))
    if CALL_LOG is None or ctx.method not in ("tools/call", "initialize"):
        return await call_next(ctx)
    ok = False
    try:
        result = await call_next(ctx)
        # a tool's own error comes back as a result marked isError, as a model or as a dict
        failed = result.get("isError") if isinstance(result, dict) else getattr(result, "is_error", False)
        ok = not failed
        return result
    finally:
        _record_call(ctx, ok)


def load(name: str):
    """One API file, cached for half a minute (the collector writes every five)."""
    hit = _cache.get(name)
    if hit and time.monotonic() - hit[0] < CACHE_S:
        return hit[1]
    if API_DIR:
        data = json.loads((Path(API_DIR) / f"{name}.json").read_text())
    else:
        data = httpx.get(f"{API_URL}/{name}.json", timeout=20).json()
    _cache[name] = (time.monotonic(), data)
    return data


def _r(x, n=6):
    return None if x is None else round(float(x), n)


def _books() -> tuple[dict, float]:
    raw = load("pools")
    books = {k: {v: m.pool_from_json(d) for v, d in vs.items()} for k, vs in raw["pools"].items()}
    return books, raw["cc_usd"]


def _token_row(key: str) -> dict | None:
    return next((t for t in load("tokens")["tokens"] if t["key"] == m.key(key)), None)


def _premium_row(key: str) -> dict | None:
    return next((a for a in load("premium")["assets"] if a["key"] == m.key(key) and a["status"] == "ok"), None)


def _fresh(as_of) -> dict:
    """How old an answer's data is, for every answer that carries ``as_of``: ``age_s``, seconds since
    it, and ``stale``, true past STALE_S or when the collector's last tick failed (summary.json status
    "error": the files stay at the last good tick). 30 Nov 2026: on 29 Nov the collector failed for
    50 minutes and a quote read as live; nothing is refused, the answer says how old it is."""
    try:
        age = max(0, int(time.time() - float(as_of)))
    except (TypeError, ValueError, OverflowError):
        age = None
    try:
        failed = (load("summary") or {}).get("status") == "error"
    except Exception:  # noqa: BLE001  the summary unread: the age alone says it
        log.warning("freshness: summary.json unread", exc_info=True)
        failed = False
    return {"age_s": age, "stale": failed or age is None or age > STALE_S}


def _stale_warning(fresh: dict) -> dict:
    """A plain sentence for an agent to pass on, only when the prices are stale."""
    if not fresh["stale"]:
        return {}
    if fresh["age_s"] is None:
        return {"warning": "The age of these prices is unknown; do not read them as live."}
    n = round(fresh["age_s"] / 60)
    return {"warning": f"These prices are {n} minute{'' if n == 1 else 's'} old and the collector has not "
                       "refreshed them; do not read them as live."}


def _said(as_of, entries: list[dict], lead: str = "Not in these figures:") -> dict:
    """The end of every answer that compares or adds up venues: how old it is, ``not_read`` (what it leaves
    out, one sentence each, empty when nothing) and one ``warning`` to pass on with both. 29 Dec 2026: with a
    venue out, an answer named the best of the rest and said nothing."""
    fresh = _fresh(as_of)
    words = " ".join(x for x in (_stale_warning(fresh).get("warning"), gaps.line(entries, lead)) if x)
    return {**fresh, "not_read": [x["text"] for x in entries], **({"warning": words} if words else {})}


def _gaps(name: str, *what: str) -> list[dict]:
    """One API file's ``not_read``, cut to ``what`` it bears on."""
    entries = load(name).get("not_read") or []
    return gaps.of(entries, *what) if what else entries


NOT_COMPARED = "Not in this comparison:"  # each entry says why: not read, or halted by the venue

server = MCPServer(
    "canton-venues",
    title="Canton Venues",
    description="Live market data for Canton Network DEXes (Temple, Cantex, Tradecraft, Rocky, Kora, Edel, OneSwap, Pool Party, Supanova, Ekiden): prices, "
                "premium to global markets, best execution, spreads, perps, alerts.",
    instructions=(
        "Market data for Canton Network DEXes, refreshed every five minutes. Prices are in USD. "
        "Tokens are named by symbol (CC is Canton Coin). Use quote() for any trade size: every venue "
        "is priced on its own markets (pools from live reserves, the Temple, Rocky, Kora and Edel order books), in one "
        "swap or two, as the site's best execution compares them; each venue's output comes before and "
        "after its per-trade network fee (network_fees). exit_cost() says what selling a token for dollars "
        "nets at any size and how much sells within 1%, 2% or 5%; check_trade() prices a trade you already "
        "made against every venue at that time. Nothing here executes a trade. Every answer with as_of "
        "(the unix time of its data) also carries age_s, its age in seconds, and stale: true when the "
        "data is over 15 minutes old or the collector's last refresh failed. Every answer that compares or "
        "adds up venues also carries not_read: the venues, order books or volumes it leaves out, most often because they "
        "could not be read, each with the reason. Pass its warning on whenever you name a best venue, a rank, a price or a total: "
        "without it the answer reads as if every venue had been compared."
    ),
    website_url=SITE,
    icons=[Icon(src=f"{SITE}/icon.png", mime_type="image/png", sizes=["640x640"])],
    version="1.0.1",
    middleware=[log_calls],
)


@server.tool(title="Canton DEX market overview", annotations=read_only("Canton DEX market overview"))
def market_overview() -> dict:
    """Canton DEX market right now: CC price and CC's own 24h volume on each DEX (null where a venue's
    volume could not be read), spot volume per venue we read, Canton's TVL for the day named, top movers, the
    largest premiums to global prices, and the latest alerts."""
    s = load("summary")
    v = load("venues")
    eco = s.get("ecosystem") or {}
    cc = s.get("cc_24h") or {}
    names = {x["id"]: x["name"] for x in v.get("venues", [])}
    toks = [t for t in load("tokens")["tokens"] if (t.get("liquidity_usd") or 0) >= 20_000
            and t["key"] not in m.STABLES and t.get("change_24h") is not None]
    toks.sort(key=lambda t: t["change_24h"], reverse=True)
    prem = [a for a in load("premium")["assets"] if a["status"] == "ok"]
    prem.sort(key=lambda a: -abs(a["premium"]))
    feed = load("alerts").get("feed", [])[-5:]
    return {
        "as_of": s["t"],
        "cc_usd": s["cc_usd"],
        "cc_change_24h": s.get("cc_change_24h"),
        "cc_global_usd": s.get("cc_global_usd"),
        # our own reading of every venue's last 24 hours, the same figures as venues.json
        "spot_volume_24h_usd": v.get("spot_volume_24h_usd"),
        "spot_volume_change_24h": v.get("spot_volume_change_24h"),
        "spot_volume_by_venue_24h_usd": {x["name"]: x["volume_24h_usd"] for x in v.get("venues", [])
                                         if x["kind"] != "Perpetuals" and x.get("volume_24h_usd")},
        "canton_defi_tvl_usd": eco.get("tvl"),
        "canton_defi_tvl_day": eco.get("tvl_day"),
        # CC's own volume: every pool or book with CC on one side (summary.json cc_24h); it replaced
        # Cantex's platform swap count here on 6 Nov 2026, as on the home page
        "cc_volume_24h_usd": cc.get("volume_usd"),
        "cc_volume_by_venue_24h_usd": {names.get(k, k): x for k, x in (cc.get("venues") or {}).items()},
        "top_gainers_24h": [{"symbol": t["symbol"], "change": t["change_24h"]} for t in toks[:5]],
        "top_losers_24h": [{"symbol": t["symbol"], "change": t["change_24h"]} for t in toks[::-1][:5]],
        "largest_premiums": [{"symbol": a["symbol"], "vs": a["reference"], "premium": a["premium"]} for a in prem[:5]],
        "latest_alerts": [a["text"] for a in feed],
        "source": SITE,
        "volume_leaves_out": [x["text"] for x in v.get("spot_volume_leaves_out") or []],
        **_said(s["t"], _gaps("summary")),
    }


@server.tool(title="List Canton DEX tokens", annotations=read_only("List Canton DEX tokens"))
def list_tokens(
    sort_by: Annotated[Literal["liquidity", "volume", "change_24h", "change_7d", "premium"], Field(
        description="Order of the list, largest first: liquidity (USD), volume (24h USD), change_24h, change_7d, "
                    "or premium (largest gap to the outside price, either sign)")] = "liquidity",
    limit: Annotated[int, Field(description="How many tokens to return, 1 to 100")] = 30,
) -> dict:
    """Every token on Canton DEXes with price, 24h/7d change, liquidity and volume.
    sort_by: liquidity, volume, change_24h, change_7d or premium."""
    keys = {"liquidity": "liquidity_usd", "volume": "volume_24h_usd", "change_24h": "change_24h",
            "change_7d": "change_7d", "premium": "premium"}
    if sort_by not in keys:
        raise ToolError(f"sort_by must be one of {sorted(keys)}")
    prem = {a["key"]: a["premium"] for a in load("premium")["assets"] if a["status"] == "ok"}
    rows = [{"symbol": t["symbol"], "price_usd": t["price_usd"], "change_24h": t["change_24h"],
             "change_7d": t["change_7d"], "liquidity_usd": t["liquidity_usd"],
             "volume_24h_usd": t["volume_24h_usd"], "venues": sorted(t["venues"]),
             "premium": prem.get(t["key"])} for t in load("tokens")["tokens"]]
    k = keys[sort_by]
    rows.sort(key=lambda r: (r[k] is None, -(abs(r[k]) if k == "premium" and r[k] is not None else (r[k] or 0))))
    as_of = load("tokens")["t"]
    return {"as_of": as_of, "tokens": rows[:max(1, min(limit, 100))],
            **_said(as_of, _gaps("tokens", "prices", "volume"))}


@server.tool(title="Token detail", annotations=read_only("Token detail"))
def token(symbol: Symbol) -> dict:
    """One token: price, changes, liquidity and volume, price on each venue, premium to its outside
    reference, its pools with fee APR, and hourly USD prices for the last 7 days. `supply` is the total
    its issuer's registry publishes (dated by `supply_as_of`), `issued_usd` that supply at our price and
    `turnover_24h` the 24h volume over it (null when the supply is over two days old). CC (Canton Coin)
    too: its price on each venue is its CC/USDCx market there, and its volume is every market with CC
    on one side (`note` says so)."""
    if m.key(symbol) == m.CC:
        t, as_of = _cc_row(), load("summary")["t"]
    else:
        t, as_of = _token_row(symbol), load("tokens")["t"]
    if t is None:
        raise ToolError(f"unknown token {symbol!r}; call list_tokens() for symbols")
    p = _premium_row(symbol)
    pair = m.key("CC/USDCx") if t["key"] == m.CC else m.key(f"CC/{t['symbol']}")
    pools = [x for x in load("lp")["pools"] if m.key(x["pair"]) == pair]
    # its pools against a token other than CC (11 Dec 2026), in the shape of the CC pools above plus the
    # token's price and depth in each: they count in its price, depth and liquidity
    pools += [{"venue": x["venue"], "pair": x["pair"], "tvl_usd": x["liquidity_usd"],
               "volume_24h_usd": x["volume_24h_usd"], "price_usd": x["price_usd"],
               "depth_1pct_usd": x["depth_1pct_usd"],
               **({"not_trading_since": x["not_trading_since"]} if x.get("not_trading_since") else {})}
              for x in t.get("other_pools") or []]
    return {
        "symbol": t["symbol"], "price_usd": t["price_usd"], "change_24h": t["change_24h"],
        "change_7d": t["change_7d"], "liquidity_usd": t["liquidity_usd"], "volume_24h_usd": t["volume_24h_usd"],
        "by_venue": t["venues"],
        "premium": None if p is None else {"vs": p["reference"], "premium": p["premium"],
                                           "by_venue": p.get("premium_by_venue"),
                                           "outside_price_usd": p.get("reference_usd")},
        "pools": pools,
        # how much exists by its issuer's registry, its value, and the 24h volume against it (4 Dec 2026)
        **{k: t.get(k) for k in ("supply", "supply_as_of", "issued_usd", "turnover_24h") if k in t},
        "price_history_7d": t.get("spark_7d"),
        "history_step": "1h",  # own five-minute samples are kept hourly too, so both cover 7 days
        "page": f"{SITE}/#t/{t['key']}" if t["key"] != m.CC else f"{SITE}/",
        **({"note": t["note"]} if t.get("note") else {}),
        "as_of": as_of,
        **_said(as_of, gaps.of(gaps.touching(load("summary").get("not_read"), t["key"]), "prices", "volume")),
    }


def _cc_row() -> dict:
    """CC in the shape of a tokens.json row, which tokens.json does not hold (every pool there is
    priced in CC). 30 Nov 2026: token("CC") answered "unknown token 'CC'" (production log). Price and
    24h change from summary.json; volume its cc_24h, every market with CC on one side; by venue each
    CC/USDCx market in pools.json (the markets CC's price is read from), its liquidity their sum; the
    7-day change and hourly prices from history.json's own five-minute samples. What has no data is
    null."""
    s, raw = load("summary"), load("pools")
    cc_usd = Decimal(str(raw["cc_usd"]))
    usdcx_usd = Decimal(str((_token_row("USDCx") or {}).get("price_usd") or 1))
    still = {x["venue"]: x.get("since") for x in raw.get("not_trading") or []
             if m.key(x.get("pair") or "") == m.key("CC/USDCx")}
    venues: dict[str, dict] = {}
    for v, d in (raw["pools"].get(m.key("USDCx")) or {}).items():
        p = m.pool_from_json(d)
        venues[v] = {"price_usd": _r(p.mid * usdcx_usd, 8), "liquidity_usd": _r(2 * p.cc_reserve * cc_usd, 2),
                     "depth_1pct_usd": _r(m.amm_depth_usd(p, cc_usd), 2),
                     **({"not_trading_since": still[v]} if v in still else {})}
    for d in ((raw.get("books") or {}).get(m.CC) or {}).values():
        try:
            b = m.book_from_json(d)
        except ValueError:  # a book that cannot be read is no market, as in model.venue_hops
            continue
        if not (b.bids and b.asks):
            continue
        book = m.CCBook(d["venue"], d.get("quote") or "USDCX", b)
        depth = book.depth_usd()
        # a book's liquidity is what rests within 1% of mid, as tokens.json counts a book
        venues[d["venue"]] = {"price_usd": _r(book.mid * b.quote_usd, 8), "liquidity_usd": _r(depth, 2),
                              "depth_1pct_usd": _r(depth, 2), "market": d["symbol"],
                              "spread_bps": _r((b.asks[0][0] / b.bids[0][0] - 1) * 10_000, 2)}
    spark, change_7d = _cc_week()
    return {"symbol": "CC", "key": m.CC, "price_usd": s.get("cc_usd"), "change_24h": s.get("cc_change_24h"),
            "change_7d": change_7d,
            "liquidity_usd": _r(sum(x["liquidity_usd"] or 0 for x in venues.values()), 2) if venues else None,
            "volume_24h_usd": (s.get("cc_24h") or {}).get("volume_usd"),
            "venues": venues, "spark_7d": spark,
            "note": "CC trades in every pool here. by_venue and liquidity_usd are its CC/USDCx markets (and "
                    "Temple's CC/USDC, the same dollar), the ones its price is read from; volume_24h_usd is every market with CC on one side, per "
                    "venue in market_overview(); pools() lists every CC pool."}


def _cc_week() -> tuple[list | None, float | None]:
    """CC's hourly prices over the last 7 days and its 7-day change, from history.json's five-minute
    samples (the last of each hour, as tokens.json keeps a token's own samples); (None, None) unread.
    Only this is kept between calls: history.json is ~1.2 MB, every token's series, and the service
    has MemoryMax=200M."""
    hit = _cache.get("cc_week")
    if hit and time.monotonic() - hit[0] < CACHE_S:
        return hit[1]
    try:
        h = load("history")
        pts = [(t, v) for t, v in zip(h["t"], h["usd"].get(m.CC) or []) if v is not None]
    except Exception:  # noqa: BLE001  the rest of the answer stands without it
        log.warning("token CC: history.json unread", exc_info=True)
        return None, None
    finally:
        _cache.pop("history", None)
    week: tuple[list | None, float | None] = (None, None)
    if pts:
        now = pts[-1][0]
        hourly: dict[int, float] = {}
        for t, v in pts:
            if t >= now - 7 * 86400:
                hourly[t // 3600] = v
        change = m.change([(t * 1000, v) for t, v in pts], now * 1000, 7 * 86400_000)
        week = ([round(v, 8) for v in hourly.values()][-168:], _r(change))
    _cache["cc_week"] = (time.monotonic(), week)
    return week


@server.tool(title="Quote a trade on Canton DEXes", annotations=read_only("Quote a trade on Canton DEXes"))
def quote(
    sell: Annotated[str, Field(description="Symbol of the token sold, e.g. CC")],
    buy: Annotated[str, Field(description="Symbol of the token bought, e.g. USDCx")],
    amount: Annotated[float | None, Field(
        description="How much of the sold token, in its own units. Give this or amount_usd, not both")] = None,
    amount_usd: Annotated[float | None, Field(
        description="Size of the sale in US dollars at our price of the sold token. Give this or amount, not both")] = None,
) -> dict:
    """Best execution for selling `amount` of token `sell` (or `amount_usd` worth) for token `buy`, on
    every venue that can make the trade on its own markets in one or two swaps: an AMM pool (Cantex,
    Tradecraft, OneSwap, Pool Party, Supanova), an order book (Temple, Rocky, Kora, Edel), or two of them in a row on the same
    venue (Temple: CC to USDC, then USDC to CBTC; Pool Party: CC to USDC.B, then USDC.B to CBTC). The
    same comparison as the site's best execution, at any size. A venue whose book is in USDC (Temple's,
    since 29 Dec 2026) also answers for USDCx, the same dollar, while the two trade within 1% of each other:
    it then carries `settles_in`: "USDC", the token really paid or received there. Pool fees, book fees and price impact are
    included; `after_network_fee` also takes off the venue's per-trade network fee on each swap (the fee
    table, with which fees are measured, documented or assumed, is in `network_fees`). A pool whose
    reserves have stood still while its price left the market is no market here (`not_trading`). A
    venue whose route takes an order book that shows more of a token than exists (a side larger than its
    registry's total supply) carries `book_shows_more_than_exists`: its price, not a size it can fill.
    A venue that cannot fill the whole amount has `amount_out` null, a `note` saying why, and, when it
    fills part of it, `partial`: `amount_in` it takes, `filled_share` of the amount, `filled_usd`,
    `amount_out` and `after_network_fee` for that part (the route's network fee charged whole), and
    `cost_bps`, pool and book fees and price impact against our prices of both tokens; a partial fill is
    never `best_venue`. Where even the venue that returns the most would lose more than 10% of the
    amount's value at our prices, `best_venue` and `amount_out` are null and `no_best` says why: the
    least bad of several ruinous quotes is no place to trade. `as_of` is when the prices were read, `age_s` their age in seconds, and `stale`
    is true past 15 minutes or after a failed refresh. `not_read` says which venues or books are not in the
    comparison because they could not be read, and `warning` puts both in a sentence: pass it on."""
    raw = load("pools")
    cc_usd = Decimal(str(raw["cc_usd"]))
    if (amount is None) == (amount_usd is None):
        raise ToolError("give exactly one of amount or amount_usd")
    # 30 Nov 2026: NaN and infinity raised decimal.InvalidOperation inside the pool math (HTTP 500), and
    # zero or a negative size came back as every venue "too thin" with HTTP 200
    given = ("amount", amount) if amount is not None else ("amount_usd", amount_usd)
    if not (math.isfinite(given[1]) and given[1] > 0):
        raise ToolError(f"{given[0]} must be a finite number above 0")
    s, b = m.key(sell), m.key(buy)
    if s == b:
        raise ToolError("sell and buy are the same token")

    def usd(k: str, name: str) -> Decimal | None:
        px = cc_usd if k == m.CC else (_token_row(name) or {}).get("price_usd")
        return Decimal(str(px)) if px else None

    if amount is None:
        price = usd(s, sell)
        if not price:
            raise ToolError(f"no USD price for {sell!r}; call list_tokens() for symbols")
        amount = float(Decimal(str(amount_usd)) / price)
        if not math.isfinite(amount):  # a dollar size past what a float holds in this token's units
            raise ToolError("amount_usd is too large for this token's price")
    names = {t["key"]: t["symbol"] for t in load("tokens")["tokens"]} | {m.CC: "CC"}
    out_usd = usd(b, buy)
    hops = m.venue_hops(raw)
    # each pair's own network fee where the venue's quotes name it, from the collector's fee table in
    # execution.json, so a quote here nets the same fees as the site
    with m.fees_from((load("execution") or {}).get("network_fee")):
        quotes = m.venue_quotes(raw, s, b, Decimal(str(amount)), out_usd, hops)
        # a venue that cannot fill the amount says what it does fill (30 Nov 2026, a trader's ask); it
        # never competes for best_venue
        thin = {v for v, (got, _, _) in quotes.items() if got <= 0}
        parts = m.venue_partials(raw, s, b, Decimal(str(amount)), out_usd, hops, thin) if thin else {}
        fee_table = m.fee_table_json()
    # order books with a side that shows more of a token than its registry says exists (supply.py): their
    # price is used, but what they can fill is unknown, so a quote through one says so
    over = {(d["venue"], name): d for vs in (raw.get("books") or {}).values() for name, d in vs.items()
            if d.get("over_supply")}
    by_venue = {}
    for v, (got, path, fee) in quotes.items():
        if got <= 0:
            part = {}
            if v in parts:
                p_path = parts[v][2]
                part = trade_check.partial_json(*parts[v], Decimal(str(amount)), usd(s, sell), out_usd, names, (s, b))
                if p_shown := [{"market": h.market, "sides": over[(v, h.market)]["over_supply"],
                                "supply": over[(v, h.market)].get("supply")} for h in p_path if (v, h.market) in over]:
                    part["book_shows_more_than_exists"] = p_shown
            by_venue[v] = {"amount_out": None, "note": trade_check.no_fill_note(hops.get(v), s, b),
                           **({"partial": part} if part else {})}
            continue
        via = m.via(path)
        shown = [{"market": h.market, "sides": over[(v, h.market)]["over_supply"],
                  "supply": over[(v, h.market)].get("supply")} for h in path if (v, h.market) in over]
        by_venue[v] = {"amount_out": _r(got, 10), "swaps": len(path),
                       **({"via": names.get(via, via)} if via else {}),
                       **({"settles_in": q} if (q := m.settles_in(path, s, b)) else {}),
                       "markets": [h.market or f"{names.get(h.a, h.a)}/{names.get(h.b, h.b)} pool" for h in path],
                       "after_network_fee": _r(got - fee, 10) if fee is not None else None,
                       **({"book_shows_more_than_exists": shown} if shown else {})}
    if not by_venue:
        raise ToolError(f"no venue trades {sell!r} for {buy!r} in one or two swaps; call list_tokens() for symbols")
    filled = {v: q for v, q in by_venue.items() if q["amount_out"]}
    key = (lambda v: filled[v]["after_network_fee"]) if out_usd else (lambda v: filled[v]["amount_out"])
    best = max(filled, key=key) if filled else None
    # past a 10% loss against our prices of both tokens no venue is best (3 Dec 2026, as the site and
    # execution.json): a $1M CC sale named Tradecraft's pool, which returned $222K. Without both prices
    # there is no measure, and the venue that returns the most stays named
    no_best = None
    sell_usd = usd(s, sell)
    if best and sell_usd and out_usd:
        back = filled[best]["after_network_fee"] if filled[best]["after_network_fee"] is not None \
            else filled[best]["amount_out"]
        loss = 1 - Decimal(str(back)) * out_usd / (Decimal(str(amount)) * sell_usd)
        if loss * 10_000 > m.NO_BEST_PAST_BPS:
            no_best = (f"No venue fills the whole amount within {m.NO_BEST_PAST_BPS // 100}% of its value at our "
                       f"prices: the most back is {best}'s, {float(loss) * 100:.1f}% under that value. by_venue has "
                       "what each would return, and `partial` what a venue fills of it.")
            best = None
    return {"sell": names.get(s, sell), "buy": names.get(b, buy), "amount_in": _r(amount, 10),
            "best_venue": best, "amount_out": filled[best]["amount_out"] if best else None,
            **({"no_best": no_best} if no_best else {}),
            "by_venue": by_venue, "as_of": raw["t"],
            "not_trading": raw.get("not_trading") or [],
            "network_fees": {"included": "after_network_fee, per swap", "per_trade": fee_table},
            **_said(raw["t"], gaps.touching(raw.get("not_read"), s, b), NOT_COMPARED)}


@server.tool(title="Canton premium to global prices", annotations=read_only("Canton premium to global prices"))
def premiums(
    kind: Annotated[Literal["all", "reference", "peg"], Field(
        description="reference: tokens priced against an outside market (CBTC vs BTC, cETH vs ETH, eXAU, eXAG, CC); "
                    "peg: stablecoins against $1; all: both")] = "all",
) -> dict:
    """How far Canton DEX prices sit from outside markets: CBTC vs BTC, cETH vs ETH, eXAU and eXAG vs
    gold and silver spot (while the spot market trades), CC vs global CC, and every stablecoin vs $1.
    kind: all, reference or peg."""
    rows = [a for a in load("premium")["assets"] if a["status"] == "ok" and (kind == "all" or a["kind"] == kind)]
    rows.sort(key=lambda a: -abs(a["premium"]))
    as_of = load("premium")["t"]
    return {"as_of": as_of, "assets": [
        {"symbol": a["symbol"], "kind": a["kind"], "vs": a["reference"], "premium": a["premium"],
         "canton_usd": a["canton_usd"], "outside_usd": a["reference_usd"], "by_venue": a.get("premium_by_venue")}
        for a in rows], **_said(as_of, [x for x in _gaps("premium", "prices") if x["missing"] != "pairs"])}


@server.tool(title="Cross-venue spreads", annotations=read_only("Cross-venue spreads"))
def spreads(limit: Annotated[int, Field(description="How many routes to return, best first, 1 to 50")] = 10) -> dict:
    """Buy-on-one-venue, sell-on-the-other round trips at their best size, after each venue's network
    fee: `cost_cc` per route, `swap_cost_cc` per venue (Cantex and OneSwap their own quotes, checked
    against our trades; Tradecraft, Temple, Kora, Rocky and Supanova none per trade; Pool Party and Edel assumed at 1.5 CC). A trip through an order book in dollars (via=usd) also
    pays the CC/USDCx leg of each pool side. `clears` is true when one nets at least $0.50."""
    s = load("scan")
    return {"as_of": s["t"], "swap_cost_cc": s.get("swap_cost_cc"), "routes": s["routes"][:max(1, min(limit, 50))],
            **_said(s["t"], [x for x in _gaps("pools") if x["missing"] != "pairs"], NOT_COMPARED)}


@server.tool(title="Recent alerts", annotations=read_only("Recent alerts"))
def alerts(limit: Annotated[int, Field(description="How many of the latest alerts to return, 1 to 300")] = 20) -> dict:
    """Alerts fired on Canton DEXes: stablecoin peg breaks, premiums over 1%, hourly moves over 5%,
    and spreads that clear their costs. Newest last."""
    feed = load("alerts").get("feed", [])
    return {"alerts": feed[-max(1, min(limit, 300)):], "channel": "https://t.me/cantonvenues"}


@server.tool(title="Liquidity pools", annotations=read_only("Liquidity pools"))
def pools(
    sort_by: Annotated[Literal["tvl", "volume", "apr"], Field(
        description="Order of the list, largest first: tvl (USD), volume (24h USD) or apr (LP fee APR)")] = "tvl",
    limit: Annotated[int, Field(description="How many pools to return, 1 to 60")] = 20,
) -> dict:
    """CC pools on every AMM (Cantex, Tradecraft, OneSwap, Pool Party, Supanova) with liquidity, 24h volume where
    the venue publishes it, fee and LP fee APR from the last 24 hours of volume; a pool whose reserves
    have stood still while its price left the market carries `not_trading_since`. sort_by: tvl, volume
    or apr."""
    k = {"tvl": "tvl_usd", "volume": "volume_24h_usd", "apr": "fee_apr"}.get(sort_by)
    if k is None:
        raise ToolError("sort_by must be tvl, volume or apr")
    rows = sorted(load("lp")["pools"], key=lambda r: -(r.get(k) or 0))
    as_of = load("lp")["t"]
    return {"as_of": as_of, "pools": rows[:max(1, min(limit, 60))],
            **_said(as_of, [x for x in _gaps("lp") if x["missing"] == "all"])}


@server.tool(title="Canton venues and coverage", annotations=read_only("Canton venues and coverage"))
def venues() -> dict:
    """Every Canton trading venue we know of: type, 24h volume, and whether we price it live,
    see its volume only, or cannot read it (key needed, testnet, no public API). Also the share of
    Canton spot DEX volume that these prices cover."""
    # the API files end with a line for bots that poll them (collect.BOT_NOTICE); not for an agent
    d = load("venues")
    out = {k: v for k, v in d.items() if k != "notice"}
    said = gaps.line(d.get("not_read") or [], "Not in these figures:")
    return {**out, **({"warning": said} if said else {})}


@server.tool(title="Perpetual futures", annotations=read_only("Perpetual futures"))
def perps(base: Annotated[str | None, Field(
        description="Only markets on this asset, e.g. BTC, ETH or CC; leave out for every market")] = None) -> dict:
    """Perp markets on Rocky, Ekiden and Canborsa: price, basis to the outside spot price, funding,
    spread, open interest and 24h volume where the venue publishes them. base filters by asset, e.g. BTC, ETH or CC."""
    d = load("perps")
    rows = [x for x in d["markets"] if base is None or x["base"].upper() == base.upper()]
    return {"as_of": d["t"], "markets": rows, **_said(d["t"], _gaps("perps"))}


@server.tool(title="Exit cost: what selling a token for dollars nets", annotations=read_only("Exit cost: what selling a token for dollars nets"))
def exit_cost(
    symbol: Symbol,
    amount_usd: Annotated[float | None, Field(
        description="Optional: one sale of this size in US dollars, priced now on every venue")] = None,
) -> dict:
    """What selling a token for dollars (USDCx) nets on Canton, as a share of its value at our price:
    a ladder from $1K to $2M per venue and at the best one (with across_venues when selling the token
    for CC on one venue and that CC for dollars on another keeps more; at a step where no venue keeps
    90% or more, `best_venue` is null, `no_best` says why, and `best` is the most any venue keeps), the largest sale each venue (and all of
    them together) takes within 1%, 2% and 5%, what limited each (the cost, or the end of a venue's
    visible order book), and the worst share at $10K and $50K since the record began. For lending,
    vault and risk tools: what collateral sells for on Canton, not only what it is quoted at. With
    amount_usd, also that exact sale priced now on every venue (as quote() would), with a `warning`
    when its prices are stale. `age_s` and `stale` say how old the figures are (stale: over 15
    minutes, or the last refresh failed). A ladder step where a venue cannot take the whole sale
    (`by_venue` null) carries `partial` for it when it takes part: `filled_usd`, `filled_share` of
    the size and `keeps`, the share of that part's value it keeps. `settles_in` names a venue that pays
    USDC, counted as USDCx while the two trade within 1% of each other. `one_book` names a venue with several order
    books of the token: every figure there is a sale through one of them, so splitting it can sell more."""
    d = load("exit")
    row = next((x for x in d["tokens"] if x["key"] == m.key(symbol)), None)
    if row is None:
        raise ToolError(f"no exit figures for {symbol!r}: no venue sells it for USDCx in one or two swaps")
    out = {"as_of": d["t"], "sell_for": d["sell_for"], "worst_since": d.get("worst_since"), **row,
           "not_trading": d.get("not_trading") or []}
    if amount_usd is not None:
        q = quote(symbol, "USDCx", amount_usd=amount_usd)
        usdcx = Decimal(str((_token_row("USDCX") or {}).get("price_usd") or 1))
        value = Decimal(str(amount_usd))
        out["this_sale"] = {"amount_usd": amount_usd, "best_venue": q["best_venue"], "by_venue": {
            v: {"usdcx_after_network_fee": x.get("after_network_fee"),
                "share_of_value": None if x.get("after_network_fee") is None
                else round(float(Decimal(str(x["after_network_fee"])) * usdcx / value), 6),
                **({"settles_in": x["settles_in"]} if x.get("settles_in") else {}),
                # a venue that cannot take the whole sale: what it takes, as quote() says it (30 Nov 2026)
                **({"partial": x["partial"]} if x.get("partial") else {})}
            for v, x in q["by_venue"].items()},
            **({"no_best": q["no_best"]} if q.get("no_best") else {}),
            **({"warning": q["warning"]} if q.get("warning") else {})}
    # exit.json is written inside its own try in the collector, so it can go stale while summary.json
    # stays fresh: its own time decides (30 Nov 2026)
    return {**out, **_said(d["t"], gaps.touching(d.get("not_read"), m.key(symbol)), NOT_COMPARED)}


@server.tool(title="Check a trade against every Canton venue at that time", annotations=read_only("Check a trade against every Canton venue at that time"))
def check_trade(
    sell: Annotated[str, Field(description="Symbol of the token sold, e.g. CC")],
    buy: Annotated[str, Field(description="Symbol of the token bought, e.g. USDCx")],
    amount_in: Annotated[float, Field(description="How much of the sold token went in, in its own units")],
    amount_out: Annotated[float, Field(description="How much of the bought token came back, in its own units")],
    time: Annotated[str, Field(
        description="When the trade ran: ISO 8601 such as 2026-10-27T18:05:00Z, or unix seconds; the archive "
                    "starts 27 Oct 2026 21:01 UTC")],
    venue: Annotated[str | None, Field(
        description="Optional: the venue it ran on, e.g. cantex, tradecraft, oneswap, temple, rocky, kora, edel, poolparty or supanova")] = None,
) -> dict:
    """Was a trade well executed? Give the token sold and bought, the amount sold, the amount received,
    the time (ISO such as 2026-10-27T18:05:00Z, or unix seconds) and optionally the venue. The trade
    is priced again on every venue from the pool reserves and order books read at the five-minute
    ticks either side of it (archive since 27 Oct 2026), by the same code as quote(), after network
    fees. Returns the venue that returned the most, how far the trade fell short of it in basis points
    (at the reading least favourable to that), and with venue given, how much of the gap was the
    choice of venue and how much the fill itself. `warning` names a venue that could not be read at that
    time, so was not compared; a reading's `not_read` is null before 29 Dec 2026, when that was not recorded. A venue that could not fill the whole amount at a
    reading says why (`note`) and, when it filled part, what (`partial`, as quote() gives it); only
    venues that fill it whole are compared. Nothing is executed or stored."""
    if STATE_DIR:
        _count_old_check(time, _client.get())
        try:
            return trade_check.check(Path(STATE_DIR) / "market", sell, buy, amount_in, amount_out, time, venue)
        except trade_check.CheckError as e:
            raise ToolError(str(e)) from None
    params = {"sell": sell, "buy": buy, "amount_in": amount_in, "amount_out": amount_out, "time": time}
    r = httpx.get(f"{API_URL}/check", params=params | ({"venue": venue} if venue else {}), timeout=30)
    if r.status_code != 200:
        raise ToolError((r.json() if r.headers.get("content-type", "").startswith("application/json")
                         else {}).get("error") or f"HTTP {r.status_code}")
    return r.json()


# === plain HTTP: the same answers as GET routes (behind nginx at /api/v1/quote and /api/v1/check) ===

def _json(fn, *args, **kw) -> JSONResponse:
    try:
        return JSONResponse(fn(*args, **kw), headers={"Cache-Control": "no-store"})
    except (ToolError, ValueError) as e:  # trade_check.CheckError is a ValueError
        return JSONResponse({"error": str(e)}, status_code=400)
    except (ArithmeticError, KeyError) as e:
        # 30 Nov 2026: these came back as HTTP 500 with a traceback (decimal.InvalidOperation from an
        # amount the pool math could not take, OverflowError from a time). Inputs are checked first
        # now, so one reaching here is the pricing's own fault: the caller gets a short 422, the
        # journal the whole traceback
        log.exception("%s: pricing failed", getattr(fn, "__name__", "request"))
        return JSONResponse({"error": f"this request could not be priced ({type(e).__name__})"}, status_code=422)


def _num(q, name: str) -> float | None:
    x = q.get(name)
    if x is None or x == "":
        return None
    try:
        return float(x)
    except ValueError:
        raise ToolError(f"{name} must be a number") from None  # NaN, infinity or <= 0: quote() refuses


@server.custom_route("/quote", methods=["GET"])
async def quote_route(request: Request) -> JSONResponse:
    q = request.query_params
    if not q.get("sell") or not q.get("buy"):
        return JSONResponse({"error": "give sell, buy and one of amount or amount_usd"}, status_code=400)
    return await anyio.to_thread.run_sync(
        lambda: _json(lambda: quote(q["sell"], q["buy"], amount=_num(q, "amount"), amount_usd=_num(q, "amount_usd"))))


@server.custom_route("/check", methods=["GET"])
async def check_route(request: Request) -> JSONResponse:
    q = request.query_params
    missing = [k for k in ("sell", "buy", "amount_in", "amount_out", "time") if not q.get(k)]
    if missing:
        return JSONResponse({"error": f"missing {', '.join(missing)}"}, status_code=400)
    if not STATE_DIR:
        return JSONResponse({"error": "this server has no market archive (VENUES_STATE_DIR)"}, status_code=503)
    try:
        _count_old_check(q["time"], _host(request))
    except OldChecksSpent as e:
        return JSONResponse({"error": str(e)}, status_code=429)
    return await anyio.to_thread.run_sync(lambda: _json(
        trade_check.check, Path(STATE_DIR) / "market", q["sell"], q["buy"], q["amount_in"], q["amount_out"],
        q["time"], q.get("venue")))


def main() -> None:
    ap = argparse.ArgumentParser(description="Canton Venues MCP server")
    ap.add_argument("--http", action="store_true", help="serve streamable HTTP instead of stdio")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8097)
    args = ap.parse_args()
    if not args.http:
        server.run()
        return
    server.run(
        "streamable-http", host=args.host, port=args.port, stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["cantonvenues.com", "www.cantonvenues.com", "127.0.0.1:*", "localhost:*"],
            allowed_origins=["https://cantonvenues.com", "https://www.cantonvenues.com",
                             "https://claude.ai", "http://localhost:*", "http://127.0.0.1:*"],
        ),
    )


if __name__ == "__main__":
    main()
