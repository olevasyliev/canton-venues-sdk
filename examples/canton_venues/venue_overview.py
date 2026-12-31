"""The Overview at the top of every venue page: the same five figures for every venue, what its
liquidity is made of, its daily volume and a card per market (the founder's mockup of 30 Nov 2026,
``temple-overview.html`` and ``tradecraft-overview.html``; the pool cards in colour, his change of the
same day).

Everything comes from what the collector already holds in the tick: pools.json's books and reserves,
lp.json, venues.json, perps.json, tokens.json, and the day records it keeps (weekly/days.json, the
venues' own; venue_history.json, ours). Nothing is fetched. Unknown is shown as unknown, never as 0.

- ``context`` works out once per build what the ranks need (every venue's depth) and the volume
  window: the closed UTC days up to the last one the venues' own day records reach.
- ``section`` builds one venue's Overview: (the section's html, its script). venue_pages.build calls it
  inside its own guard, timed: an Overview that fails leaves that page with the old stats row and is
  named (``overview:<slug>`` in summary.json ``sections_failed``); the page is still written.

The headline row, measured the same way on every spot venue: spot volume 24h (the venue's own figure),
spot volume over the last seven closed UTC days (the volume ledger's figure, volume_ledger.venue_days,
so it equals api/v1/volume.json), depth within 1% of mid (books: dollars resting within 1% of each
book's own mid, both sides; pools: what moves the price 1% either way, from the reserves, the same
measure), markets or pools with $1K or more, and the share of spot volume. Perps venues get the perps
row: volume, open interest, depth where a venue publishes its book, markets trading, share of perps.

Colour on a venue page means one thing: a token. Each token gets one slot of the chart palette the
mockup validated (``LIGHT``/``DARK``, the data-viz reference order); the dollar side (USDCx) is the
neutral ink. The split bar, the stacked chart, the card's colour mark and a pool card's reserves bar
all use the same slot for the same token. The machine-readable copy of the headline figures sits in
the page as ``<script type="application/json" id="ovdata">`` for the hourly self-check (selfcheck.py).
"""

from __future__ import annotations

import html
import json
import logging
import math
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import gaps
import model as m
import temple_routes
import volume_ledger

log = logging.getLogger("venues.overview")
e = html.escape

DAY = 86400
BAND, HALF = 0.01, 0.005
# a pool's dollars within 1% of mid per dollar of liquidity: twice a side times sqrt(1.01) - 1, side =
# half the liquidity (model.amm_depth_usd), so the same measure as a book's
AMM = math.sqrt(1 + BAND) - 1
FLOOR_USD = 1_000        # venue_pages.MIN_LIQUIDITY_USD: a market under it is thin
PERP_FLOOR_USD = 1_000   # venue_pages.MIN_PERP_TURNOVER_USD: a perp market trading
TRADE_USD = 1_000        # the trade every card prices
CARDS = 6                # cards per kind of market; the rest go in one compact table
SERIES = 7               # markets stacked in the daily chart; the rest are "other markets"
TOKENS_SHOWN = 7         # coloured tokens in the split; the rest are "other tokens"
MIN_STACK_DAYS = 7       # days split by market before the chart stacks by market
MIN_CHART_DAYS = 3       # venue_pages.MIN_DAILY_POINTS: fewer days draw no chart
# the categorical slots of the data-viz reference palette, validated by the mockup on the site's two
# surfaces (#fff light, #0d1421 dark): adjacent pairs clear the colour-blind gates in that order
LIGHT = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647")
DARK = ("#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263")
SLOTS = len(LIGHT)
NEUTRAL = {"USDCX", "USDC"}  # the dollar side of the books: the neutral ink, not a slot
OTHER = "Other markets"
# a pool's price against ours: quiet under this, coloured past it, bold past ``GAP_LOUD_BPS``
GAP_QUIET_BPS = 10
GAP_LOUD_BPS = 100
# the cost of a $1K trade on a quiet scale: green up to ``COST_CHEAP_BPS``, ink to ``COST_DEAR_BPS``,
# grey past it, so the eye finds the cheap markets without a red word anywhere
COST_CHEAP_BPS = 50
COST_DEAR_BPS = 150
# venues whose per-market day record is kept (weekly/days.json for Temple and Rocky, venue_history.json
# ``market_days`` for the rest): the others say their split by market is not kept
MARKET_RECORD = {"temple", "rocky", "kora", "edel", "tradecraft", "cantex", "oneswap", "supanova", "cardiv"}
LIVE = ("priced", "volume")
VOLUME_ONLY = {"cardiv"}  # venues whose 24h volume alone is read, their books never
# the venue's own day record under its daily chart, in a few words (volume_ledger.OWN_SOURCE has the
# ledger's longer version)
OWN_CHART = {"temple": "Temple's own settled volume per UTC day",
             "cantex": "Cantex's own CC volume per UTC day, at the mean of our CC price readings that day",
             "rocky": "Rocky's own daily candles over every spot book it lists or listed",
             "tradecraft": "Tradecraft's own hourly volume history, summed into UTC days; from 26 Dec 2026 with its V7 "
                           "pools, by their 24-hour figures read just after midnight UTC"}


# === numbers =================================================================

def _vp():
    import venue_pages  # imported here: venue_pages imports this module
    return venue_pages


def money(v) -> str:
    return _vp().short_money(v)


def _f(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def amount(v: float) -> str:
    """A token amount: 3.77M, 280.8K, 16.61, 0.8207."""
    a = abs(v)
    if a >= 999_950:
        return f"{v / 1e6:.2f}M"
    if a >= 9_999.5:
        return f"{v / 1e3:.1f}K"
    if a >= 100:
        return f"{v:,.0f}"
    if a >= 1:
        return f"{v:.2f}"
    return f"{v:.4g}"


def px(v: float) -> str:
    """A price in its quote token, with the digits it needs."""
    if v >= 1000:
        return f"{v:,.2f}"
    if v >= 10:
        return f"{v:,.3f}"
    if v >= 1:
        return f"{v:.4f}"
    return f"{v:.5f}"


def bp(v: float | None, d: int = 1) -> str:
    return "n/a" if v is None else f"{v:.{d}f} bp".replace("-", "−")


def signed(v: float, d: int = 1) -> str:
    """+99.7, −8.8: a true minus sign (no dashes in anything we publish)."""
    return f"{v:+.{d}f}".replace("-", "−")


def pct(v: float, d: int = 1) -> str:
    return f"{v * 100:.{d}f}%"


def day_short(t: int) -> str:
    d = datetime.fromtimestamp(t, UTC)
    return f"{d.day} {d:%b}"


def day_long(t: int) -> str:
    d = datetime.fromtimestamp(t, UTC)
    return f"{d.day} {d:%b %Y}"


def nice(v: float) -> tuple[float, list[float]]:
    """The lowest clean axis top at or above ``v`` in 3 to 6 equal steps of 1, 2, 2.5 or 5 x 10^k."""
    if not v or v <= 0:
        return 1, [0, 1]
    best = None
    mag = 10 ** math.floor(math.log10(v))
    for k in (0.1, 0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10):
        step = k * mag
        n = math.ceil(v / step - 1e-9)
        if 3 <= n <= 6 and (best is None or n * step < best[0]):
            best = (n * step, step, n)
    top, step, n = best
    return top, [i * step for i in range(n + 1)]


def tick(v: float) -> str:
    if v == 0:
        return "$0"
    for div, unit in ((1e6, "M"), (1e3, "K")):
        if v >= div:
            return "$" + f"{v / div:.1f}".rstrip("0").rstrip(".") + unit
    return f"${v:.0f}"


# === tokens and markets ======================================================

def tkey(sym: str) -> str:
    """A token's key as the API keys it: upper case, Rocky's USDCB as USDC.B."""
    k = str(sym).strip().upper()
    return {"USDCB": "USDC.B"}.get(k, k)


def split_market(symbol: str) -> tuple[str, str] | None:
    """(base key, quote key) of a market or pool name: "CBTC/USDCx", "CBTC-USDCX", "CC/tf-usdt"."""
    symbol = symbol.removesuffix(" V7")  # Tradecraft's V7 pool of a pair, listed beside its V4 pool
    for sep in ("/", "-"):
        if sep in symbol:
            a, b = symbol.rsplit(sep, 1) if sep == "-" else symbol.split(sep, 1)
            return tkey(a), tkey(b)
    return None


def colour_tokens(market: str) -> tuple[str, ...]:
    """The tokens that can lend a market its colour, the one it is about first: a book's base, a CC
    pool's other token, a two-token pool's first."""
    sides = split_market(market)
    if not sides:
        return ()
    a, b = sides
    return (b, a) if a == "CC" and b != "CC" else (a, b)


def assign_colours(series: list[str], token_order: list[str]) -> tuple[dict, dict]:
    """(token key -> slot, chart series -> slot). The chart's markets choose first, each by the token it
    is about; a market whose tokens are both taken gets a free slot of its own. Then the tokens in
    ``token_order`` (the caller puts the tokens its cards show first, so a card's mark is never the grey
    of "other"). USDCx stays neutral; past ``TOKENS_SHOWN`` tokens the rest are "other"."""
    tok: dict[str, int] = {}
    ser: dict[str, int] = {}
    free = list(range(1, SLOTS + 1))
    for s in series:
        if not free:
            break
        k = next((k for k in colour_tokens(s) if k not in NEUTRAL and k not in tok), None)
        slot = free.pop(0)
        ser[s] = slot
        if k is not None and len(tok) < TOKENS_SHOWN:
            tok[k] = slot
    for k in token_order:
        if k in NEUTRAL or k in tok:
            continue
        if not free or len(tok) >= TOKENS_SHOWN:
            break
        tok[k] = free.pop(0)
    return tok, ser


# === books ===================================================================

def book_stats(b: dict) -> dict | None:
    """One order book's figures, from pools.json: mid, best bid and ask, spread, dollars within 1% and
    0.5% of mid by side (a side that shows more of a token than exists is left out, as the collector
    leaves it out of depth: ``over_supply``), the cost of a $1K trade each way with the taker fee, and
    the cumulative depth out to 1% for the card's curve. None for a one-sided book."""
    try:
        bids = sorted(((float(p), float(q)) for p, q in b.get("bids") or []), reverse=True)
        asks = sorted((float(p), float(q)) for p, q in b.get("asks") or [])
    except (TypeError, ValueError):
        return None
    if not bids or not asks:
        return None
    over = set(b.get("over_supply") or [])
    q = _f(b.get("quote_usd")) or 1.0
    fee = _f(b.get("fee")) or 0.0
    bid, ask = bids[0][0], asks[0][0]
    mid = (bid + ask) / 2
    if mid <= 0:
        return None

    def side(levels, band, is_bid):
        if ("bids" if is_bid else "asks") in over:
            return 0.0
        lim = mid * (1 - band) if is_bid else mid * (1 + band)
        return sum(p * s for p, s in levels if (p >= lim if is_bid else p <= lim)) * q

    def walk(levels, buy: bool) -> float | None:
        """Average price paying $1K (buy) or selling $1K of the base at mid (sell)."""
        need = TRADE_USD / q
        got = spent = 0.0
        for p, s in levels:
            take = min(s, (need - spent) / p) if buy else min(s, need / mid - got)
            if take <= 0:
                break
            got += take
            spent += take * p
        if (buy and spent < need * (1 - 1e-9)) or (not buy and got < need / mid * (1 - 1e-9)) or got <= 0:
            return None
        return spent / got

    def profile(levels, is_bid):
        if ("bids" if is_bid else "asks") in over:
            return []
        out, cum = [], 0.0
        for p, s in levels:
            if (p < mid * (1 - BAND)) if is_bid else (p > mid * (1 + BAND)):
                break
            cum += p * s * q
            out.append((p / mid - 1, cum))
        return out

    buy, sell = walk(asks, True), walk(bids, False)
    base_quote = split_market(b.get("symbol") or "") or (tkey(b.get("symbol") or "?"), tkey(b.get("quote") or "?"))
    d1b, d1a = side(bids, BAND, True), side(asks, BAND, False)
    return {
        "symbol": b.get("symbol") or "?", "venue": b.get("venue"), "base": base_quote[0], "quote": base_quote[1],
        "quote_usd": q, "fee": fee, "bid": bid, "ask": ask, "mid": mid, "spread_bps": (ask - bid) / mid * 1e4,
        "depth1": d1b + d1a, "depth1_bids": d1b, "depth1_asks": d1a,
        "depth05": side(bids, HALF, True) + side(asks, HALF, False),
        "cost_buy_bps": None if buy is None else (buy / mid - 1) * 1e4 + fee * 1e4,
        "cost_sell_bps": None if sell is None else (1 - sell / mid) * 1e4 + fee * 1e4,
        "prof_b": profile(bids, True), "prof_a": profile(asks, False), "over": sorted(over),
    }


# === pools ===================================================================

def _pool_cost(out, r_in: float, r_out: float, usd_side: float) -> tuple[float | None, float | None]:
    """(price impact, cost) in bp of $1K sold into a side worth ``usd_side`` at the pool's own price,
    priced by the venue's own formula ``out(sell_first, amount)``."""
    if not usd_side or r_in <= 0 or r_out <= 0:
        return None, None
    a_in = TRADE_USD / usd_side * r_in
    got = float(out(True, Decimal(str(a_in))))
    mid = r_out / r_in
    return a_in / (r_in + a_in) * 1e4, (1 - got / (a_in * mid)) * 1e4


def pool_entry(kind: str, row: dict, found: tuple | None, price: dict, cc_usd: float | None) -> dict:
    """One pool's card figures: lp.json's row (liquidity, 24h volume, fee, not trading) and, when
    pools.json carries them, its reserves, its price against ours, price impact and cost of $1K."""
    a, _, b = row["pair"].removesuffix(" V7").partition("/")
    liq = float(row["tvl_usd"])
    p = {"pair": row["pair"], "a": a, "b": b, "ka": tkey(a), "kb": tkey(b), "kind": kind, "liq": liq,
         # a V7 pool's depth is its liquidity near the price, not a share of what it holds (lp.json says it)
         "depth1": liq * AMM if row.get("depth_1pct_usd") is None else float(row["depth_1pct_usd"]),
         "version": row.get("version"), "fee": _f(row.get("fee")), "vol24": _f(row.get("volume_24h_usd")),
         "since": row.get("not_trading_since"), "res": None, "gap_bps": None, "gap_ref": None,
         "impact_bps": None, "cost_sell_bps": None, "cost_buy_bps": None, "line": None, "sides_usd": None}
    if found is None and row.get("reserves"):
        # out of pools.json, which holds what a route can take: not trading, or a token of it has no name we know. Its
        # reserves are read all the same (lp.json); until 31 Dec 2026 its card said they were not published
        if row.get("version"):
            p["res"] = tuple(zip(row["reserves"], (a, b), strict=True))
            p["line"] = f"1 {a} = {amount(float(row['price']))} {b}" if row.get("price") else None
            ua, ub = (x * price[k] if price.get(k) else None for x, k in zip(row["reserves"], (p["ka"], p["kb"]), strict=True))
            p["sides_usd"] = (ua, ub, True) if ua and ub else (liq / 2, liq / 2, False)
            return p
        found = ("other", {"a": a, "b": b, "ra": row["reserves"][0], "rb": row["reserves"][1], "formula": row.get("formula"),
                           "fee": row.get("fee")})
    if found is None:
        return p
    fk, j = found
    if fk == "cc":
        ccr, tr = float(j["cc_reserve"]), float(j["token_reserve"])
        tok = j.get("token") or b
        if ccr <= 0 or tr <= 0 or not cc_usd:
            return p
        pool = m.pool_from_json({"lp_share": "0", **j})  # the LP share prices nothing here
        key = tkey(tok)
        side_usd = ccr * cc_usd
        p["fee"] = _f(j.get("fee")) if p["fee"] is None else p["fee"]
        p["res"] = ((ccr, "CC"), (tr, tok))
        p["impact_bps"], p["cost_sell_bps"] = _pool_cost(pool.out, ccr, tr, side_usd)
        _, p["cost_buy_bps"] = _pool_cost(lambda first, amt: pool.out(False, amt), tr, ccr, side_usd)
        mid = tr / ccr  # token per CC
        if key in m.STABLES:
            p["line"] = f"1 CC = {mid:.5f} {tok}"
            if price.get(key):
                p["gap_bps"], p["gap_ref"] = (mid * price[key] / cc_usd - 1) * 1e4, "our CC price"
        else:
            implied = cc_usd * ccr / tr
            # at our CC price, said so: the Tokens table below prices through the venue's own CC/USDCx pool, and
            # two "here" prices 22 bp apart on one page read as a mistake (Tradecraft's CBTC, 1 Dec 2026)
            p["line"] = f"1 {tok} = {amount(ccr / tr)} CC, ${px(implied)} at our CC price"
            if price.get(key):
                p["gap_bps"], p["gap_ref"] = (implied / price[key] - 1) * 1e4, f"our {tok} price"
        tok_usd = tr * price[key] if price.get(key) else None
        p["sides_usd"] = (side_usd, tok_usd if tok_usd else side_usd, tok_usd is not None)
        return p
    ka, kb = p["ka"], p["kb"]
    if fk == "cl":
        return _cl_entry(p, m.cl_from_json(j), j, price)
    ra, rb = float(j["ra"]), float(j["rb"])
    if tkey(j.get("a", "")) != ka:  # pools.json lists the pair the other way round
        ra, rb = rb, ra
    if ra <= 0 or rb <= 0:
        return p
    fee = Decimal(str(j.get("fee") or "0"))
    formula = m.FORMULAS.get(j.get("formula") or "")
    p["fee"] = _f(j.get("fee"))
    p["res"] = ((ra, a), (rb, b))
    p["line"] = f"1 {a} = {amount(rb / ra)} {b}"
    if formula:
        fwd = formula(Decimal(str(ra)), Decimal(str(rb)), fee)
        p["impact_bps"], p["cost_sell_bps"] = _pool_cost(fwd, ra, rb, liq / 2)
        _, p["cost_buy_bps"] = _pool_cost(lambda first, amt: fwd(False, amt), rb, ra, liq / 2)
    if price.get(ka) and price.get(kb):
        p["gap_bps"], p["gap_ref"] = ((rb / ra) * price[kb] / price[ka] - 1) * 1e4, f"our {a} price"
        p["sides_usd"] = (ra * price[ka], rb * price[kb], True)
    else:
        p["sides_usd"] = (liq / 2, liq / 2, False)
    return p


def _cl_entry(p: dict, pool, j: dict, price: dict) -> dict:
    """A V7 pool's card: its price and fee, what it holds, and $1K priced through its ranges."""
    a, b, ka, kb = p["a"], p["b"], p["ka"], p["kb"]
    ha, hb = (float(x) for x in pool.holdings)
    mid = float(pool.mid)  # b per a
    p["fee"] = float(pool.fee + pool.extra_fee)
    p["res"] = ((ha, a), (hb, b))
    p["line"] = f"1 {a} = {amount(mid)} {b}"
    a_usd = price.get(ka) or (price[kb] * mid if price.get(kb) else None)
    if not a_usd:
        return p

    def cost(a_in: bool) -> tuple[float | None, float | None]:
        amt = Decimal(str(TRADE_USD / (a_usd if a_in else a_usd / mid)))
        fair = float(amt) * (mid if a_in else 1 / mid)
        got = float(pool.out(a_in, amt))
        if not got:  # it holds less than the trade needs
            return None, None
        whole = float(replace(pool, fee=Decimal(0), extra_fee=Decimal(0)).out(a_in, amt))
        return ((1 - whole / fair) * 1e4 if whole else None), (1 - got / fair) * 1e4
    p["impact_bps"], p["cost_sell_bps"] = cost(True)
    _, p["cost_buy_bps"] = cost(False)
    if price.get(ka) and price.get(kb):
        p["gap_bps"], p["gap_ref"] = (mid * price[kb] / price[ka] - 1) * 1e4, f"our {a} price"
    p["sides_usd"] = (ha * a_usd, hb * a_usd / mid, bool(price.get(ka) and price.get(kb)))
    return p


def venue_pools(data: dict, price: dict, cc_usd: float | None) -> dict[str, list[dict]]:
    """Every pool of every venue, largest first: lp.json's CC pools, the CC pools it reads but cannot
    price, and its pools of two other tokens (those it cannot value are in no total, so not here)."""
    pools_doc = data.get("pools") or {}
    lp = data.get("lp") or {}
    found: dict[tuple, tuple] = {}
    for key, by in (pools_doc.get("pools") or {}).items():
        for v, j in by.items():
            found[(v, frozenset({"CC", tkey(key)}))] = ("cc", j)
    for o in pools_doc.get("other_pools") or []:
        found[(o.get("venue"), frozenset({tkey(o.get("a", "")), tkey(o.get("b", ""))}))] = ("other", o)
    v7 = {(o.get("venue"), tkey(o.get("pair", ""))): ("cl", o) for o in pools_doc.get("cl_pools") or []}
    out: dict[str, list[dict]] = {}
    for kind, rows in (("cc", lp.get("pools")), ("unpriced", lp.get("unpriced_pools")), ("other", lp.get("other_pools"))):
        for r in rows or []:
            if r.get("tvl_usd") is None or "/" not in (r.get("pair") or ""):
                continue
            sides = split_market(r["pair"])
            hit = found.get((r.get("venue"), frozenset(sides))) if sides and kind != "unpriced" else None
            if r.get("version"):  # never its V4 namesake's reserves
                hit = v7.get((r.get("venue"), tkey(r["pair"])))
            try:  # one pool whose reserves will not price keeps its lp.json figures and loses only those
                p = pool_entry(kind, r, hit, price, cc_usd)
            except Exception:  # noqa: BLE001
                log.exception("overview: %s %s priced without its reserves", r.get("venue"), r.get("pair"))
                p = pool_entry(kind, r, None, price, cc_usd)
            out.setdefault(r.get("venue"), []).append(p)
    for ps in out.values():
        # largest first, a pool not trading after every one that trades (its card says less: no price,
        # often no reserves; OneSwap's six largest were all not trading on 30 Nov 2026)
        ps.sort(key=lambda p: (bool(p["since"]), -p["liq"]))
    return out


# === the build-wide context ==================================================

def ledger_of(doc) -> dict | None:
    """The published volume ledger (api/v1/volume.json, volume_ledger.build, written by the weekly job
    at 00:20 and 06:20 UTC) as the Overview reads it: its time, its days and each venue's rows by day.
    None when it is not there or not a ledger."""
    if not isinstance(doc, dict) or not doc.get("by_day") or not isinstance(doc.get("venues"), list):
        return None
    try:
        days = [int(d["t"]) for d in doc["by_day"]]
        rows = {v["slug"]: {int(d["t"]): d for d in v.get("days") or []} for v in doc["venues"]}
        return {"t": int(doc.get("t") or 0), "days": days, "rows": rows}
    except (KeyError, TypeError, ValueError):
        return None


def window_end(days_cache: dict, t: int, ledger: dict | None = None) -> int:
    """The last closed UTC day the Overview counts. With the published ledger: its last day, at any
    hour (right after midnight, before the 00:20 run, that is the day before yesterday), so the seven
    days and the bars are the ledger's and every page shows one figure for the same days (30 Nov 2026:
    computed from the day records each tick they differed from api/v1/volume.json, whose days are
    revised and read in between its runs). Without it: yesterday, or the last day the venues' own
    records reach."""
    if ledger and ledger["days"]:
        return ledger["days"][-1]
    last = t - t % DAY - DAY
    own = [int(k) for s in volume_ledger.OWN_DAY for k in (days_cache.get(s) or {})]
    return min(last, max(own)) if own else last


def ledger_stamp(t: int) -> str:
    """When the ledger was written: "30 Nov 06:20 UTC"."""
    d = datetime.fromtimestamp(t, UTC)
    return f"{d.day} {d:%b %H:%M} UTC"


def context(data: dict, all_facts: dict, t: int) -> dict:
    """What every venue's Overview needs from the others: depth for the ranks, perps totals, token
    names, prices and logos, and the volume window."""
    pools_doc = data.get("pools") or {}
    summary = data.get("summary") or {}
    cc_usd = _f(pools_doc.get("cc_usd")) or _f(summary.get("cc_usd"))
    sym = {"CC": "CC", "USDCX": "USDCx", "USDC.B": "USDC.B"}
    img: dict[str, str] = {}
    price: dict[str, float] = {}
    for x in (data.get("tokens") or {}).get("tokens") or []:
        k = x.get("key")
        if not k:
            continue
        sym[k] = x.get("symbol") or k
        if x.get("image"):
            img[k] = x["image"]
        if _f(x.get("price_usd")):
            price[k] = float(x["price_usd"])
    if summary.get("cc_image"):
        img["CC"] = summary["cc_image"]
    if cc_usd:
        price["CC"] = cc_usd
    rows = {r["id"]: r for r in (data.get("venues") or {}).get("venues") or []}
    books: dict[str, list[dict]] = {}
    # ``pegged_books``: quoted in a dollar token with no USDCx market on the venue (Rocky's USDM1 books),
    # a market and depth of the venue like any other, in no route
    for key, mk in [*(pools_doc.get("books") or {}).items(), *(pools_doc.get("pegged_books") or {}).items()]:
        for b in (mk or {}).values():
            try:  # one book that will not read is left out, named in the log, not every venue's Overview
                st = book_stats(b)
            except Exception:  # noqa: BLE001
                log.exception("overview: book %s %s left out", b.get("venue"), b.get("symbol"))
                st = None
            if st:
                st["key"] = key
                books.setdefault(b.get("venue"), []).append(st)
    for bs in books.values():
        bs.sort(key=lambda x: -x["depth1"])
    pools = venue_pools(data, price, cc_usd)
    depth: dict[str, float] = {}
    for v, bs in books.items():
        depth[v] = depth.get(v, 0.0) + sum(x["depth1"] for x in bs)
    for v, ps in pools.items():  # a pool marked not trading sits at a price the market left: no depth
        depth[v] = depth.get(v, 0.0) + sum(p["depth1"] for p in ps if not p.get("since"))
    spot = [i for i, r in rows.items() if r.get("kind") != "Perpetuals" and r.get("status") in LIVE
            and depth.get(i)]
    perps = (data.get("perps") or {}).get("markets") or []
    perp_rows = [i for i, r in rows.items() if r.get("kind") == "Perpetuals" and r.get("status") in LIVE]
    turnover = {i: [p["turnover_24h_usd"] for p in perps if p.get("venue") == i and p.get("turnover_24h_usd") is not None]
                for i in perp_rows}  # a market with no figure (in doubt, or not given) adds nothing
    perp_vol = {i: sum(xs) for i, xs in turnover.items() if xs}
    for i in perp_rows:  # a volume in doubt: what is counted for the venue, as in the total
        if rows[i].get("volume_doubt"):
            perp_vol.pop(i, None)
            if rows[i].get("volume_24h_usd") is not None:
                perp_vol[i] = rows[i]["volume_24h_usd"]
    days = data.get("days") or {}
    ledger = ledger_of(data.get("ledger"))
    return {"t": t, "cc_usd": cc_usd, "sym": sym, "img": img, "price": price, "rows": rows, "books": books,
            "pools": pools, "depth": depth, "depth_ranked": sorted(spot, key=lambda i: -depth[i]),
            "perps": perps, "perp_vol": perp_vol, "days": days, "hist": data.get("history") or {},
            "ledger": ledger, "end": window_end(days, t, ledger)}


def name_of(ctx: dict, key: str) -> str:
    return ctx["sym"].get(key) or key


def label(ctx: dict, market: str) -> str:
    """A market as people write it, the tokens' own spelling: "EXAU-CBTC" -> "eXAU/CBTC"; a token the
    token list does not know keeps the venue's own spelling ("eXAU/USDCx" stays so)."""
    sides = split_market(market)
    if not sides:
        return market
    raw = market.split("/", 1) if "/" in market else market.rsplit("-", 1)
    return "/".join(ctx["sym"].get(k) or r.strip() for k, r in zip(sides, raw))


# === daily volume ============================================================

def _first_day(slug: str, hist: dict, cache: dict) -> int | None:
    seen = [int(k) for k, r in (cache.get(slug) or {}).items() if (r or {}).get("usd")]
    daily = (hist.get("daily") or {}).get(slug) or {}
    if daily.get("source") not in (None, "defillama"):
        seen += [int(x) for x, v in daily.get("points") or [] if v]
    seen += list(volume_ledger.readings(hist, slug))
    return min(seen) if seen else None


def spot_days(slug: str, ctx: dict) -> list[dict]:
    """Each closed UTC day's spot volume, with the day's split by market where one is kept (the venue's
    own: Temple, Rocky; Tradecraft's hourly history per pool; our midnight reading of each market's
    24-hour figure). The days the published ledger covers (its last 30) are its rows, as published, so
    the bars add up to the seven days above them and to api/v1/volume.json; the days before are the
    same records the ledger reads (volume_ledger.venue_days: the venue's own record, else our reading
    of its 24-hour counter just after midnight; the outside record is left out there)."""
    hist, cache, end, led = ctx["hist"], ctx["days"], ctx["end"], ctx.get("ledger")
    lrows = (led["rows"].get(slug) or {}) if led else {}
    in_ledger = set(led["days"]) if led else set()
    seen = [x for x in (_first_day(slug, hist, cache),
                        min((d for d, r in lrows.items() if r.get("usd")), default=None)) if x is not None]
    if not seen or min(seen) > end:
        return []
    days = list(range(min(seen), end + DAY, DAY))
    md = ((hist.get("market_days") or {}).get(slug) or {}).get("days") or {}
    before = {r["t"]: r for r in volume_ledger.venue_days(hist, cache, slug, [d for d in days if d not in in_ledger])}
    out = []
    for d in days:
        if d in in_ledger:
            r = lrows.get(d) or {}
            usd, src = r.get("usd"), r.get("source")
            parts = r.get("markets_usd")
        else:
            r = before.get(d) or {}
            src = r.get("source")
            usd = r.get("usd") if src in ("venue_day", "venue_24h") else None
            parts = ((cache.get(slug) or {}).get(str(d)) or {}).get("markets") if src == "venue_day" else None
        out.append(_with_parts({"t": d, "usd": usd, "src": src if usd is not None else None},
                               parts or md.get(str(d)), ctx))
    while out and out[0]["usd"] is None:
        out.pop(0)
    return one_dollar(out)


def one_dollar(rows: list[dict]) -> list[dict]:
    """A pair the venue moved from USDCx to USDC (Temple, 29 Dec 2026) is one market of the chart, under the
    name it has now; ``moved`` marks a day where that joined or renamed anything."""
    names = {k for r in rows for k in r.get("parts") or {}}
    now = {k: k[:-1] for k in names if k.endswith("/USDCx") and k[:-1] in names}
    for r in rows:
        for field in ("parts", "share_of"):
            if any(k in now for k in r.get(field) or {}):
                by: dict[str, float] = {}
                for k, v in r[field].items():
                    by[now.get(k, k)] = by.get(now.get(k, k), 0.0) + v
                r[field], r["moved"] = by, True
    return rows


def _with_parts(row: dict, parts: dict | None, ctx: dict) -> dict:
    """A day's split by market, by display name. When the split is from the same record as the day's
    figure it adds up to it and is shown in dollars; when it is from another record (Cantex's per-pool
    24-hour counters read at midnight beside its own day figure) only each market's share of it is
    drawn, over the day's figure, and the tooltip and table say shares."""
    row.update(parts=None, shares=False)
    if not parts or not row["usd"]:
        return row
    by: dict[str, float] = {}
    for k, v in parts.items():
        v = _f(v)
        if v and v > 0:
            by[label(ctx, k)] = by.get(label(ctx, k), 0.0) + v
    s = sum(by.values())
    if s <= 0:
        return row
    if abs(s / row["usd"] - 1) <= 0.005:
        row["parts"] = by
    else:
        row["parts"] = {k: v / s * row["usd"] for k, v in by.items()}
        row["shares"] = True
        row["share_of"] = {k: v / s for k, v in by.items()}
    return row


def perp_days(slug: str, ctx: dict) -> list[dict]:
    """Our reading of a venue's 24-hour perps volume just after each midnight UTC, by the day it closes."""
    rd = volume_ledger.readings(ctx["hist"], slug, "perp_volume")
    days = [d for d in rd if d <= ctx["end"]]
    if not days:
        return []
    return [{"t": d, "usd": rd.get(d), "src": "venue_24h" if d in rd else None, "parts": None, "shares": False}
            for d in range(min(days), ctx["end"] + DAY, DAY)]


def seven_days(slug: str, ctx: dict) -> dict:
    """The last seven closed UTC days of the published ledger, its rows summed as published: the figure
    api/v1/volume.json gives for the same days, and the one the weekly page is checked against. A day
    the ledger has no figure for leaves the seven days unknown (``held`` says how many it has). Without
    a ledger (a build outside the web root), the ledger's way from the day records, said so."""
    end = ctx["end"]
    days = [end - (6 - n) * DAY for n in range(7)]
    led = ctx.get("ledger")
    if led:
        lrows = led["rows"].get(slug) or {}
        held = [lrows[d]["usd"] for d in days if (lrows.get(d) or {}).get("usd") is not None]
        srcs = {(lrows.get(d) or {}).get("source") for d in days if (lrows.get(d) or {}).get("usd")}
        return {"days": days, "usd": sum(held) if len(held) == 7 else None, "held": len(held),
                "ledger_t": led["t"], "listed": slug in led["rows"],
                # every day from our midnight reading of its rolling 24-hour counter (Kora), not a day record
                "counter": bool(srcs) and (srcs <= {"venue_24h"} or slug in volume_ledger.FILLED and "venue_24h" in srcs)}
    rows = volume_ledger.venue_days(ctx["hist"], ctx["days"], slug, days)
    held = [r["usd"] for r in rows if r.get("usd") is not None]
    return {"days": days, "usd": sum(held) if len(held) == 7 else None, "held": len(held), "ledger_t": None,
            "listed": False}


# === svg =====================================================================

def _rtop(x, y, w, h, r):
    """A column with rounded top corners."""
    r = max(0, min(r, w / 2, h))
    return (f"M{x:.2f},{y + h:.2f}V{y + r:.2f}Q{x:.2f},{y:.2f} {x + r:.2f},{y:.2f}H{x + w - r:.2f}"
            f"Q{x + w:.2f},{y:.2f} {x + w:.2f},{y + r:.2f}V{y + h:.2f}Z")


def bars_svg(rows: list[dict], keys: list[str], cls: dict, W: int, H: int, compact: bool, cid: str,
             stacked: bool) -> str:
    """Daily columns: stacked by ``keys`` where a day has its split, a neutral column where it does not
    (on a stacked chart), the accent column on a chart of venue totals. A day without a figure is a gap."""
    pl, pr, pt, pb = (44 if compact else 58), 6, 10, 26
    pw, ph = W - pl - pr, H - pt - pb
    n = len(rows)
    band = pw / n
    bw = min(24.0, band * (0.7 if band > 8 else 0.78))
    top, ticks = nice(max((r["usd"] or 0) for r in rows))
    out = [f'<svg class="vchart {"narrow" if compact else "wide"}" viewBox="0 0 {W} {H}" width="{W}" height="{H}" '
           f'role="img" aria-label="Daily volume, {e(day_short(rows[0]["t"]))} to {e(day_short(rows[-1]["t"]))}">']
    for tv in ticks:
        y = pt + ph - tv / top * ph
        out.append(f'<line class="g" x1="{pl}" x2="{W - pr}" y1="{y:.1f}" y2="{y:.1f}"/>')
        out.append(f'<text class="yt" x="{pl - 8}" y="{y:.1f}" text-anchor="end" dominant-baseline="central">{tick(tv)}</text>')
    every = (2 if n <= 8 else 10 if n <= 31 else 21) if compact else (1 if n <= 8 else 7 if n <= 31 else 14)
    base = pt + ph
    for i, r in enumerate(rows):
        x = pl + i * band + (band - bw) / 2
        if r["usd"]:
            segs = []
            if stacked and r.get("parts"):
                y = base
                for k in keys:
                    h = (r["parts"].get(k) or 0) / top * ph
                    if h < 0.4:
                        continue
                    segs.append((cls.get(k, "so"), y - h, h))
                    y -= h
            else:
                h = r["usd"] / top * ph
                segs.append(("sx" if stacked else "sa", base - h, h))
            for j, (c, y0, h) in enumerate(segs):
                if j == len(segs) - 1:
                    out.append(f'<path class="{c}" d="{_rtop(x, y0, bw, h, 4 if bw >= 8 else bw / 2)}"/>')
                else:
                    out.append(f'<rect class="{c}" x="{x:.2f}" y="{y0:.2f}" width="{bw:.2f}" height="{h:.2f}"/>')
            for j in range(1, len(segs)):  # a 2px gap of the card's own colour between stacked parts
                yb = segs[j][1] + segs[j][2]
                out.append(f'<rect class="gap" x="{x - 0.5:.2f}" y="{yb - 1:.2f}" width="{bw + 1:.2f}" height="2"/>')
        out.append(f'<rect class="hit" data-c="{cid}" data-i="{i}" x="{pl + i * band:.2f}" y="{pt}" '
                   f'width="{band:.2f}" height="{ph}"/>')
        if i % every == 0 or n <= 8:
            out.append(f'<text class="xt" x="{x + bw / 2:.1f}" y="{H - 8}" text-anchor="middle">{e(day_short(r["t"]))}</text>')
    out.append(f'<line class="base" x1="{pl}" x2="{W - pr}" y1="{base}" y2="{base}"/></svg>')
    return "".join(out)


def silhouette(b: dict) -> str:
    """A book's cumulative dollars from mid out to 1% each side: bids to the left, asks to the right."""
    W, H = 300, 64
    top = max(b["prof_b"][-1][1] if b["prof_b"] else 0, b["prof_a"][-1][1] if b["prof_a"] else 0) or 1
    cx = W / 2

    def path(prof, sign):
        pts = [(cx, H)]
        prev = 0.0
        for off, cum in prof:
            x = cx + off / BAND * cx
            pts.append((x, H - prev / top * (H - 4)))
            pts.append((x, H - cum / top * (H - 4)))
            prev = cum
        end = 0 if sign < 0 else W
        pts.append((end, H - prev / top * (H - 4)))
        pts.append((end, H))
        return "M" + "L".join(f"{x:.1f},{y:.1f}" for x, y in pts)

    pb, pa = path(b["prof_b"], -1), path(b["prof_a"], 1)
    return (f'<svg class="sil" viewBox="0 0 {W} {H}" preserveAspectRatio="none" aria-hidden="true">'
            f'<path class="bidf" d="{pb}Z"/><path class="askf" d="{pa}Z"/>'
            f'<path class="bidl" d="{pb}" vector-effect="non-scaling-stroke"/>'
            f'<path class="askl" d="{pa}" vector-effect="non-scaling-stroke"/>'
            f'<line class="midl" x1="{cx}" x2="{cx}" y1="0" y2="{H}" vector-effect="non-scaling-stroke"/></svg>')


# === html pieces =============================================================

def _sw(slot: int | None, neutral: bool = False) -> str:
    """A token's colour mark."""
    return f'<i class="sw {"tu" if neutral else f"s{slot}" if slot else "to"}"></i>'


def _cls(ctx_tok: dict, key: str) -> str:
    return "tu" if key in NEUTRAL else f"s{ctx_tok[key]}" if key in ctx_tok else "to"


def _logo(ctx: dict, key: str) -> str:
    url = ctx["img"].get(key)
    return (f'<img class="tlogo" src="{e(url)}" alt="" width="18" height="18" loading="lazy" '
            f'referrerpolicy="no-referrer">') if url else ""


def _mark(ctx: dict, tok: dict, key: str) -> str:
    return f'<i class="sw {_cls(tok, key)}"></i>{_logo(ctx, key)}'


def cost_class(v: float | None) -> str:
    if v is None:
        return ""
    return "clo" if v <= COST_CHEAP_BPS else "chi" if v > COST_DEAR_BPS else ""


def gap_html(v: float | None, ref: str | None) -> str:
    """The pool's price against ours, coloured by size and sign: grey while in line, the site's up and
    down colours past ``GAP_QUIET_BPS``, bold past ``GAP_LOUD_BPS``."""
    if v is None:
        return f'<span class="gq">no market price to compare</span>' if ref is None else ""
    tone = "gq" if abs(v) < GAP_QUIET_BPS else ("gup" if v > 0 else "gdn") + (" gb" if abs(v) >= GAP_LOUD_BPS else "")
    return f'<span class="{tone}">{e(signed(v))} bp</span> <span class="gq">vs {e(ref)}</span>'


def cost_html(buy: float | None, sell: float | None, each_way_ok: bool = True) -> str:
    """Cost of a $1K trade: one figure "each way" when both directions agree to 0.1 bp."""
    if buy is None and sell is None:
        return '<span class="none">no fill at $1K</span>'
    if each_way_ok and buy is not None and sell is not None and abs(buy - sell) < 0.05:
        v = max(buy, sell)
        return f'<span class="{cost_class(v)}">{v:.1f} bp</span> <span class="muted">each way</span>'
    parts = []
    for v, word in ((buy, "buy"), (sell, "sell")):
        parts.append(f'<span class="{cost_class(v)}">{"n/a" if v is None else f"{v:.1f}"}</span> {word}')
    return ", ".join(parts) + ' <span class="muted">bp</span>'


# a figure a tile does not have: "none" read as zero (29 Dec 2026). Not published by the venue, else unknown to us
NOT_KNOWN: dict[str, str] = {}


def _tile(k: str, v: str, n: str, unknown: bool = False) -> str:
    return (f'<div class="stat"><div class="k">{e(k)}</div><div class="v num{" unk" if unknown else ""}">{v}</div>'
            f'<div class="n">{n}</div></div>')


def split_html(parts: dict[str, float], tok: dict, ctx: dict, total_label: str) -> tuple[str, dict]:
    """One whole split by token: USDCx in the neutral ink, coloured tokens in their slots, the tail as
    other tokens. Returns the html and the shares as printed (for the self-check)."""
    total = sum(parts.values())
    items = sorted(parts.items(), key=lambda kv: -kv[1])
    shown, rest = [], []
    for k, v in items:
        (shown if k in NEUTRAL or k in tok else rest).append((k, v))
    segs, keys, printed = [], [], {}
    for k, v in shown:
        w = v / total * 100
        c = _cls(tok, k)
        printed[name_of(ctx, k)] = f"{w:.1f}%"
        segs.append(f'<i class="{c}" style="width:{w:.3f}%" title="{e(name_of(ctx, k))}: {e(money(v))}, {w:.1f}%"></i>')
        keys.append(f'<span class="tk"><i class="{c}"></i><b>{e(name_of(ctx, k))}</b> {e(money(v))} <em>{w:.1f}%</em></span>')
    if rest:
        rv = sum(v for _, v in rest)
        w = rv / total * 100
        names = ", ".join(name_of(ctx, k) for k, _ in rest)
        printed[f"{len(rest)} other tokens"] = f"{w:.1f}%"
        word = "token" if len(rest) == 1 else "tokens"
        segs.append(f'<i class="to" style="width:{w:.3f}%" title="{len(rest)} other {word}: {e(money(rv))}"></i>')
        keys.append(f'<span class="tk" title="{e(names)}"><i class="to"></i><b>{len(rest)} other {word}</b> '
                    f'{e(money(rv))} <em>{w:.1f}%</em></span>')
    return (f'<div class="tbar" role="img" aria-label="{e(total_label)}">{"".join(segs)}</div>'
            f'<div class="tkey">{"".join(keys)}</div>'), printed


def _notes_html(notes: list[str], n_cards: int | None = None) -> str:
    """How the Overview is measured. Inside the card grid it fills the last row's empty cells (three and
    two columns); with a full last row, or outside the grid, it runs the full width."""
    body = ('<h3>How this Overview is measured</h3><ul class="notes">'
            + "".join(f"<li>{x}</li>" for x in notes) + "</ul>")
    if n_cards is None:
        return f'<div class="mnotes">{body}</div>'
    s3 = 3 - n_cards % 3 if n_cards % 3 else 3
    s2 = 2 - n_cards % 2 if n_cards % 2 else 2
    return f'<div class="mnotes" style="--s3:{s3};--s2:{s2}">{body}</div>'


def _book_decimals(b: dict) -> int:
    """Enough decimals that bid and ask print apart (eXAU: 3,632.038 / 3,632.039)."""
    d = 2 if b["mid"] >= 1000 else 3 if b["mid"] >= 10 else 4 if b["mid"] >= 1 else 5
    while d < 8 and f"{b['bid']:.{d}f}" == f"{b['ask']:.{d}f}":
        d += 1
    return d


def book_card(b: dict, ctx: dict, tok: dict, name: str, vol: float | None, vol_none: str) -> str:
    dd = _book_decimals(b)
    quote = name_of(ctx, b["quote"])
    spread = "under 0.01 bp" if 0 < b["spread_bps"] < 0.005 else e(bp(b["spread_bps"], 2))
    over = (f'<span class="flag">{e(" and ".join(b["over"]))} over supply</span>' if b["over"]
            else '<span class="kind">order book</span>')
    vol_dd = f'<dd>{e(money(vol))}</dd>' if vol is not None else f'<dd class="none">{e(vol_none)}</dd>'
    return f"""<article class="mcard">
  <header>{_mark(ctx, tok, b["base"])}<b>{e(label(ctx, b["symbol"]))}</b>{over}</header>
  <div class="mpx num">{b["mid"]:,.{dd}f}<small>{e(quote)} mid</small></div>
  <p class="mpx2">Bid {b["bid"]:,.{dd}f}, ask {b["ask"]:,.{dd}f}</p>
  {silhouette(b)}
  <div class="silax"><span><b>{e(money(b["depth1_bids"]))}</b> bids</span><span>mid &plusmn;1%</span><span>asks <b>{e(money(b["depth1_asks"]))}</b></span></div>
  <dl>
    <div><dt>Spread</dt><dd>{spread}</dd></div>
    <div><dt>Within 1% of mid</dt><dd>{e(money(b["depth1"]))}</dd></div>
    <div><dt>Within 0.5% of mid</dt><dd>{e(money(b["depth05"]))}</dd></div>
    <div><dt>Cost of a $1K trade</dt><dd>{cost_html(b["cost_buy_bps"], b["cost_sell_bps"], False)}</dd></div>
    <div><dt>24h volume</dt>{vol_dd}</div>
  </dl>
</article>"""


def _reserves_bar(p: dict, ctx: dict, tok: dict) -> str:
    """A pool's two sides at our prices, in its tokens' colours: an even split when its price is ours.
    A pool not trading is drawn in grey: it is out of every price and comparison."""
    if not p["res"] or not p["sides_usd"]:
        return ('<div class="rbar rnone" aria-hidden="true"><i></i></div>'
                '<p class="rlab"><span class="none">reserves not published</span></p>')
    (ra, sa), (rb, sb) = p["res"]
    ua, ub, priced = p["sides_usd"]
    tot = (ua + ub) or 1
    nt = bool(p["since"])
    ca = "tn" if nt else _cls(tok, tkey(sa))
    cb = "tn" if nt else _cls(tok, tkey(sb))
    wa = ua / tot * 100
    how = "at our prices" if priced else "at the pool's own price"
    # the bar's own reading is said once, in the method notes; only the exception is said on the card
    note = "" if priced else f'<span class="rhow">{e(how)}</span>'
    return (f'<div class="rbar" role="img" aria-label="Reserves {how}: {e(amount(ra))} {e(sa)}, {e(amount(rb))} {e(sb)}">'
            f'<i class="{ca}" style="width:{wa:.2f}%"></i><i class="{cb}" style="width:{100 - wa:.2f}%"></i></div>'
            f'<p class="rlab"><span><i class="sw {ca}"></i>{e(amount(ra))} {e(sa)}</span>{note}'
            f'<span>{e(amount(rb))} {e(sb)}<i class="sw {cb}"></i></span></p>')


def pool_card(p: dict, ctx: dict, tok: dict, vol_none: str) -> str:
    keys = [k for k in colour_tokens(p["pair"]) if k != "CC"] or ["CC"]
    if p["kind"] == "other":
        keys = [p["ka"], p["kb"]]
    marks = "".join(_mark(ctx, tok, k) if i == 0 else _logo(ctx, k) for i, k in enumerate(keys))
    nt = bool(p["since"])
    flag = (f'<span class="flag">not trading since {e(day_short(int(p["since"])))}</span>' if nt
            else '<span class="kind">pool</span>')
    # two lines on every pool card, so the rows below line up across a row of cards: its price, then
    # that price against ours
    line1 = e(p["line"]) if p["line"] else '<span class="gq">no price read</span>'
    if nt:
        line2 = '<span class="gq">left out of every price while not trading</span>'
    elif p["gap_bps"] is not None:
        line2 = gap_html(p["gap_bps"], p["gap_ref"])
    elif p["line"]:
        line2 = f'<span class="gq">no market price for {e(p["b"] if p["kind"] == "cc" else p["a"])}</span>'
    else:
        line2 = '<span class="gq">reserves not published</span>'
    sub = f'<span class="l1">{line1}</span><span class="l2">{line2}</span>'
    none = '<dd class="none">not published</dd>'
    fee = f"<dd>{p['fee'] * 100:.2f}%</dd>" if p["fee"] is not None else none
    if nt and p["res"]:  # what it holds is read; nothing is priced through it
        none = '<dd class="none">not trading</dd>'
    imp = f"<dd>{e(bp(p['impact_bps']))}</dd>" if p["impact_bps"] is not None else none
    cost = (f"<dd>{cost_html(p['cost_buy_bps'], p['cost_sell_bps'])}</dd>"
            if p["cost_sell_bps"] is not None or p["cost_buy_bps"] is not None else none)
    if p.get("version"):
        vol_none = "not read this hour"
    vol = f'<dd>{e(money(p["vol24"]))}</dd>' if p["vol24"] is not None else f'<dd class="none">{e(vol_none)}</dd>'
    return f"""<article class="mcard{' nt' if nt else ''}">
  <header>{marks}<b>{e(p["pair"])}</b>{flag}</header>
  <div class="mpx num">{e(money(p["liq"]))}<small>in reserves</small></div>
  <p class="mpx2 two">{sub}</p>
  {_reserves_bar(p, ctx, tok)}
  <dl>
    <div><dt>Fee</dt>{fee}</div>
    <div><dt>Within 1% of mid</dt><dd>{e(money(p["depth1"]))}</dd></div>
    <div><dt>Price impact, $1K</dt>{imp}</div>
    <div><dt>Cost of a $1K trade</dt>{cost}</div>
    <div><dt>24h volume</dt>{vol}</div>
  </dl>
</article>"""


def _funding_text(x: dict) -> str:
    """A perp's funding rate for its own period, with the same rate scaled to one hour where the period is
    not an hour ("+0.0002% per 10 min (+0.0013% an hour)")."""
    fr, every, fh = x.get("funding_rate"), x.get("funding_interval_s"), x.get("funding_rate_1h")
    if fr is None:  # held by guards.py is not the same as never published
        return f'<span class="none">{"not published" if x.get("funding_reported_1h") is None else NOT_CONFIRMED}</span>'
    per = ("an hour" if every == 3600 else f"per {every // 60} min" if every and every % 60 == 0 and every < 3600
           else f"per {every / 3600:g} h" if every else "per period")
    hour = f' <span class="muted">({e(signed(fh * 100, 4))}% an hour)</span>' if fh is not None and every != 3600 else ""
    # the period's rate one decimal finer than the hour's, so the two agree as printed (0.0002% x 6 is not 0.0013%)
    return f"{e(signed(fr * 100, 5 if hour else 4))}% {per}{hour}"


# a perp card names what its market follows when it is not a crypto asset (Canborsa lists stocks, indices
# and commodities since its open API, 21 Dec 2026)
PERP_KIND = {"stock": "stock perpetual", "index": "index perpetual", "commodity": "commodity perpetual"}

# said under a venue's daily perps chart: a step in it that is ours, not the market's
PERP_DAYS_NOTE = {"ekiden": " Up to 29 Dec 2026 these are its V1 alone, from 30 Dec both versions, V1 and V2: the step "
                            "between them is our reading, not growth."}


def perp_card(x: dict, ctx: dict, tok: dict) -> str:
    base = tkey(x.get("base") or "?")
    price = x.get("mark") or x.get("last")
    which = "mark" if x.get("mark") else "last"
    none = lambda s: f'<dd class="none">{e(s)}</dd>'  # noqa: E731
    basis = x.get("basis")
    basis_dd = (f'<dd><span class="{"gq" if abs(basis) < 0.001 else "gup" if basis > 0 else "gdn"}">'
                f'{e(signed(basis * 100, 2))}%</span></dd>' if basis is not None else none("no outside price"))
    fund = f"<dd>{_funding_text(x)}</dd>"
    spread = (f"<dd>{e(bp(x['spread_bps'], 2))}</dd>" if x.get("spread_bps") is not None else none("one-sided"))
    depth = (f"<dd>{e(money(x['depth_1pct_usd']))}</dd>" if x.get("depth_1pct_usd") is not None
             else none("top of book only"))
    oi = f"<dd>{e(money(x['open_interest_usd']))}</dd>" if x.get("open_interest_usd") is not None else none("not published")
    vol = (f"<dd>{e(money(x['turnover_24h_usd']))}</dd>" if x.get("turnover_24h_usd") is not None
           else none("not published" if x.get("turnover_reported_usd") is None else NOT_CONFIRMED))
    quote = x.get("quote") or ""
    bidask = (f'Bid {px(x["bid"])}, ask {px(x["ask"])}' if x.get("bid") and x.get("ask") else "no bid and ask read")
    return f"""<article class="mcard">
  <header><i class="sw {_cls(tok, base)}"></i>{_logo(ctx, base) if base == "CC" else ""}<b>{e(x.get("base") or "?")}/{e(quote)}</b><span class="kind">{e(PERP_KIND.get(x.get("category"), "perpetual"))}{f", {e(x['version'])}" if x.get("version") else ""}</span></header>
  <div class="mpx num">{e(px(price)) if price else "n/a"}<small>{e(quote)} {which}</small></div>
  <p class="mpx2">{e(bidask)}</p>
  <dl>
    <div><dt>Basis vs spot</dt>{basis_dd}</div>
    <div><dt>Funding</dt>{fund}</div>
    <div><dt>Spread</dt>{spread}</div>
    <div><dt>Within 1% of mid</dt>{depth}</div>
    <div><dt>Open interest</dt>{oi}</div>
    <div><dt>24h volume</dt>{vol}</div>
  </dl>
</article>"""


# === the daily chart =========================================================

def chart_block(cid: str, rows: list[dict], series: list[str], ser_cls: dict, stacked: bool,
                total_only_why: str) -> tuple[str, str, dict]:
    """(the range switch, the chart for every range, its data for the tooltip). The 30-day range shows
    first; a range that would repeat a shorter one is not offered."""
    n = len(rows)
    ranges = [("7D", rows[-7:])]
    if n > 7:
        ranges.append(("30D", rows[-30:]))
    if n > 30:
        ranges.append(("All", rows))
    first = "30D" if n > 7 else "7D"
    data: dict[str, list] = {}
    parts = []
    for r, rs in ranges:
        key = f"{cid}{r}"
        data[key] = [{"day": day_short(x["t"]), "usd": x["usd"], "parts": x.get("parts") if stacked else None,
                      "shares": x.get("share_of") if stacked and x.get("shares") else None} for x in rs]
        held = [x for x in rs if x["usd"] is not None]
        tot = sum(x["usd"] for x in held)
        gaps = len(rs) - len(held)
        span = (f"{day_short(rs[0]['t'])} to {day_short(rs[-1]['t'])}, {len(rs)} closed UTC days"
                + (f", {gaps} without a record" if gaps else ""))
        leg = ""
        if stacked:
            have = {k for x in rs if x.get("parts") for k in x["parts"]}
            items = [f'<span><i class="{ser_cls.get(k, "so")}"></i>{e(k)}</span>' for k in series if k in have]
            if any(x["usd"] and not x.get("parts") for x in rs):
                items.append(f'<span><i class="sx"></i>{e(total_only_why)}</span>')
            leg = f'<div class="vleg">{"".join(items)}</div>'
        parts.append(
            f'<div class="rng" data-r="{r}"{"" if r == first else " hidden"}>'
            f'<div class="pfig num">{e(money(tot))}<small>{e(span)}</small></div>'
            f'<div class="vwrap">{bars_svg(rs, series, ser_cls, 1300, 280, False, key, stacked)}'
            f'{bars_svg(rs, series, ser_cls, 330, 220, True, key, stacked)}</div>{leg}</div>')
    seg = (f'<div class="seg" data-for="{cid}">' + "".join(
        f'<button type="button" data-r="{r}" aria-pressed="{"true" if r == first else "false"}">{r}</button>'
        for r, _ in ranges) + "</div>") if len(ranges) > 1 else ""
    return seg, f'<div id="{cid}" class="vbox">{"".join(parts)}<div class="vtip"></div></div>', data


def table_view(rows: list[dict], series: list[str], stacked: bool) -> str:
    """Every day's figures as a table, newest first."""
    cols = series if stacked else []
    hdr = "".join(f"<th>{e(k)}</th>" for k in cols)
    body = []
    for r in reversed(rows):
        cells = ""
        for k in cols:
            if not r.get("parts"):
                cells += '<td><span class="muted">n/a</span></td>'
            elif r.get("shares"):
                v = (r.get("share_of") or {}).get(k)
                cells += f'<td>{"" if v is None else f"{v * 100:.1f}%"}</td>'
            else:
                v = r["parts"].get(k)
                cells += f'<td>{"" if not v else e(money(v))}</td>'
        tot = f"<b>{e(money(r['usd']))}</b>" if r["usd"] is not None else '<span class="muted">no record</span>'
        body.append(f'<tr><td class="l">{e(day_short(r["t"]))}</td>{cells}<td>{tot}</td></tr>')
    shares = any(r.get("shares") for r in rows) and stacked
    note = ('<p class="sub" style="margin:6px 0 0">Days split by share: each market\'s share of the '
            "day, from another record than the day's figure.</p>" if shares else "")
    return (f'<details class="vtable"><summary>Show the numbers ({len(rows)} days)</summary>{note}'
            f'<div class="tablewrap"><table class="mini"><thead><tr><th class="l">Day (UTC)</th>{hdr}'
            f'<th>Total</th></tr></thead><tbody>{"".join(body)}</tbody></table></div></details>')


def series_of(rows: list[dict]) -> list[str]:
    """The markets the chart stacks: the largest ``SERIES`` over the last 30 days that have a split,
    the rest folded into "other markets" (``fold``)."""
    tot: dict[str, float] = {}
    for r in [r for r in rows if r.get("parts")][-30:]:
        for k, v in r["parts"].items():
            tot[k] = tot.get(k, 0.0) + v
    return sorted(tot, key=lambda k: -tot[k])


def fold(rows: list[dict], keep: list[str]) -> bool:
    """Past the kept markets, a day's split is summed into ``OTHER``. True when any day has some."""
    any_other = False
    for r in rows:
        if not r.get("parts"):
            continue
        rest = {k: v for k, v in r["parts"].items() if k not in keep}
        if rest:
            any_other = True
            r["parts"] = {**{k: v for k, v in r["parts"].items() if k in keep}, OTHER: sum(rest.values())}
            if r.get("share_of"):
                so = r["share_of"]
                r["share_of"] = {**{k: v for k, v in so.items() if k in keep}, OTHER: sum(v for k, v in so.items() if k not in keep)}
    return any_other


def chart_panel(cid: str, title: str, rows: list[dict], sub: str, ser_cls: dict, stacked: bool, series: list[str],
                total_only_why: str) -> tuple[str, dict]:
    seg, chart, data = chart_block(cid, rows, series, ser_cls, stacked, total_only_why)
    return (f'<div class="panel"><div class="phead"><h3>{e(title)}</h3>{seg}</div>{chart}'
            f'<p class="sub vsub">{sub}</p>{table_view(rows, series, stacked)}</div>'), data


# === one venue ===============================================================

UNCONFIRMED = "it reports a figure we could not confirm"  # the note under the lead says which and why (gaps.py)
NOT_CONFIRMED = "not confirmed"  # the same on one market's line


def _no_volume(row: dict, pair: str, why: str) -> str:
    """What a market with no 24h volume to show says: ``why``, or that the one the venue reports is in doubt."""
    if not (doubt := row.get("volume_doubt")):
        return why
    names = doubt.get("markets")  # none named: the whole venue's
    return NOT_CONFIRMED if not names or split_market(pair) in [split_market(k) for k in names] else why


def _volume_note(f: dict, row: dict, now: float) -> str:
    basis = _vp().VOLUME_BASIS.get(f["id"])
    name = f["name"]
    note = {"usd": f"as {name} reports it", "cc": f"{name}'s CC volume at our CC price",
            "cc_leg": "the CC side of its CC pools", "quote": "its books' quote-token turnover"}.get(basis, "converted by us")
    if (row.get("volume_doubt") or {}).get("counted_t"):  # not what it reports now (gaps.py says why, above)
        note += f", {'some of it ' if row['volume_doubt'].get('markets') else ''}as of {gaps.when(row['volume_doubt']['counted_t'], now)}"
    if row.get("volume_scope"):
        note += f", {row['volume_scope']}"
    if row.get("volume_partial"):
        n = len(row.get("volume_missing_markets") or [])
        note += f", without {n} market{'' if n == 1 else 's'}" if n else ", some markets missing"
    return note


def _network_fee_line(v: str, name: str, kind: str) -> str:
    """What the cost of a $1K trade leaves out: the venue's network fee per trade (model.NETWORK_FEE)."""
    unit, point, lo, hi, basis = m.NETWORK_FEE.get(v, ("cc", 0, 0, 0, "assumed"))
    if hi == 0:
        why = m.FEE_SOURCE.get(v, basis).removeprefix("none per trade: ")
        return f"No network fee per {kind} on {name}: {why}."
    rng = (f"{lo} CC" if lo == hi else f"{lo} to {hi} CC") if unit == "cc" else (f"${lo}" if lo == hi else f"${lo} to ${hi}")
    word = "our assumption" if basis == "assumed" else basis
    return f"{name}'s network fee per {kind} ({rng}, {word}) is not in it."


def section(slug: str, f: dict, ctx: dict) -> tuple[str, str]:
    """One venue's Overview: (the section's html, its script)."""
    vp = _vp()
    t = ctx["t"]
    name = f["name"]
    rid = f["id"]
    row = ctx["rows"].get(rid) or {}
    # it answers, and has halted every one of its markets (Kora, 30 Dec 2026)
    halted = any(x.get("halted") for x in f.get("own_gaps") or [])
    states = _states(f)
    no_book = ("its books are not read here" if rid in VOLUME_ONLY else "every market of it is halted" if halted
               else "no book read this tick")
    spot = row.get("kind") != "Perpetuals"
    books = ctx["books"].get(rid, []) if spot else []
    pools = ctx["pools"].get(rid, []) if spot else []
    perp_id = f.get("perp_id")
    perps = [x for x in ctx["perps"] if perp_id and x.get("venue") == perp_id]
    perps.sort(key=lambda x: -((x.get("open_interest_usd") or 0) * 1e6 + (x.get("turnover_24h_usd") or 0)))
    data: dict = {"t": t, "slug": slug}
    charts: dict = {}
    notes: list[str] = [f"Read at {datetime.fromtimestamp(t, UTC):%H:%M} UTC on {day_long(t)}; days are closed "
                        f"UTC days, to {day_long(ctx['end'])}."]
    out: list[str] = []

    # ---- the spot part
    if spot:
        rows_d = spot_days(slug, ctx)
        series = series_of(rows_d) if slug in MARKET_RECORD else []
        part_days = sum(1 for r in rows_d if r.get("parts"))
        stacked = part_days >= MIN_STACK_DAYS
        keep = series[:SERIES] if stacked else []
        if stacked:
            if fold(rows_d, keep):
                keep = keep + [OTHER]
        split: dict[str, float] = {}
        for b in books:
            split[b["quote"]] = split.get(b["quote"], 0.0) + b["depth1_bids"]
            split[b["base"]] = split.get(b["base"], 0.0) + b["depth1_asks"]
        for p in pools:
            for k, share in ((p["ka"], 0.5), (p["kb"], 0.5)):
                split[k] = split.get(k, 0.0) + p["liq"] * share
        split = {k: v for k, v in split.items() if v > 0}
        # colours go first to what the page shows by name: CC on a pool venue (every CC pool's one side),
        # then the tokens of the cards, then the rest by size
        featured = (["CC"] if pools else []) + [b["base"] for b in books[:CARDS]]
        for p in [p for p in pools if p["liq"] >= FLOOR_USD][:CARDS]:
            featured += [p["ka"], p["kb"]] if p["kind"] == "other" else [k for k in (p["ka"], p["kb"]) if k != "CC"]
        order = list(dict.fromkeys(featured + [k for k, _ in sorted(split.items(), key=lambda kv: -kv[1])]))
        tok, ser = assign_colours([k for k in keep if k != OTHER], order)
        ser_cls = {k: f"s{v}" for k, v in ser.items()}

        # the headline row
        vol = f.get("spot_volume")
        s7 = seven_days(slug, ctx)
        depth = ctx["depth"].get(rid)
        ranked = ctx["depth_ranked"]
        d_rank = ranked.index(rid) + 1 if rid in ranked and not f.get("price_gap") else None
        kinds = []
        if books:
            kinds.append(f"{len(books)} book{'' if len(books) == 1 else 's'}")
        if pools:
            kinds.append(f"{len(pools)} pool{'' if len(pools) == 1 else 's'}")
        tiles = []
        if vol is not None:
            tiles.append(_tile("Spot volume, 24h", e(money(vol)), e(_volume_note(f, row, ctx["t"]))))
        else:
            why = (f"{name} publishes no volume" if rid not in vp.VOLUME_BASIS
                   else UNCONFIRMED if row.get("volume_doubt") else "not read in the last hour")
            tiles.append(_tile("Spot volume, 24h", NOT_KNOWN.get(rid, "unknown"), e(why), True))
        d1, d7 = day_short(s7["days"][0]), day_short(s7["days"][-1])
        led_note = (f"daily totals published {ledger_stamp(s7['ledger_t'])}" if s7["ledger_t"]
                    else "from the day records, no volume ledger read")
        if s7.get("counter"):
            led_note = "each day our reading of its rolling 24-hour counter just after midnight UTC; " + led_note
        if s7["usd"] is not None:
            tiles.append(_tile("Spot volume, 7 days", e(money(s7["usd"])),
                               f"{e(d1)} to {e(d7)}; {e(led_note)}"))
        elif vol is None and not s7["held"]:
            tiles.append(_tile("Spot volume, 7 days", NOT_KNOWN.get(rid, "unknown"),
                               e("no day record kept"), True))
        elif s7["ledger_t"] and not s7["listed"]:
            tiles.append(_tile("Spot volume, 7 days", "n/a", e(f"not in the volume {led_note}"), True))
        else:
            tiles.append(_tile("Spot volume, 7 days", "n/a",
                               e(f"{s7['held']} of the 7 days to {d7} in the volume {led_note}"), True))
        if depth:
            rank = f", #{d_rank} of {len(ranked)} spot venues" if d_rank else ""
            tiles.append(_tile("Depth within 1% of mid", e(money(depth)), e(", ".join(kinds) + rank)))
        else:
            tiles.append(_tile("Depth within 1% of mid", "unknown",
                               e(no_book if not pools else "no pool read this tick"), True))
        if books or pools:
            # one rule for every venue (1 Dec 2026; a pool venue counted pools holding $1K, a book venue
            # markets with $1K within 1%): markets with $1K or more within 1% of mid, of every market it
            # has, its books we do not read and its pools not trading included in the count
            read_books = {b["symbol"] for b in books}
            unread = [k for k, v in (row.get("markets_24h_usd") or {}).items()
                      if books and k not in read_books and (_f(v) or 0) > 0 and not m.moved_to(k, read_books)]
            quiet = [k for k in unread if not states.get(k, "in ").startswith("in ")]  # read: halted, or empty on a side
            dead = [p for p in pools if p.get("since")]
            k1 = (sum(1 for p in pools if not p.get("since") and p["depth1"] >= FLOOR_USD)
                  + sum(1 for b in books if b["depth1"] >= FLOOR_USD))
            n_all = len(pools) + len(books) + len(unread)
            why = ["$1K or more within 1% of mid"]
            if n_out := len(unread) - len(quiet):
                why.append(f"{n_out} book{'' if n_out == 1 else 's'} not read")
            if quiet:
                why.append(f"{len(quiet)} book{'' if len(quiet) == 1 else 's'} halted or empty on a side")
            if dead:
                why.append(f"{len(dead)} pool{'' if len(dead) == 1 else 's'} not trading")
            tiles.append(_tile("Markets $1K+ deep", f"{k1}<small>of {n_all}</small>", e("; ".join(why))))
            n_mk, k_mk = n_all, k1
        else:
            tiles.append(_tile("Markets $1K+ deep", "unknown", no_book, True))
            n_mk = k_mk = None
        share = f.get("spot_share")
        if share:
            tiles.append(_tile("Share of spot volume, 24h", e(pct(share)),
                               e(f"#{f['spot_rank']} of {f['spot_n']} with a 24h figure") if f.get("spot_rank") else ""))
        elif f.get("share_unknown"):  # a rival not read now may hold most of the total
            tiles.append(_tile("Share of spot volume, 24h", "unknown", e(f["share_unknown"]), True))
        else:
            tiles.append(_tile("Share of spot volume, 24h", NOT_KNOWN.get(rid, "unknown"), "no 24h figure", True))
        out.append(f'<div class="stats ovstats">{"".join(tiles)}</div>')
        if f.get("swaps_24h") is not None:
            out.append(f'<p class="vsays">{e(name)}\'s own count, not compared (no other venue publishes one): '
                       f'<b class="num">{f["swaps_24h"]:,}</b> swaps in the '
                       "last 24 hours.</p>")

        # liquidity by token
        if split:
            total = sum(split.values())
            if books and not pools:
                lead = (f'<div class="pfig num">{e(money(total))}<small>resting within 1% of mid, '
                        f'{len(books)} book{"" if len(books) == 1 else "s"}</small></div>'
                        f'<p class="sub">What a trader can hit on {e(name)}, by the token that rests: bids count as '
                        f'the token they are quoted in, asks as the token offered. Not {e(name)}&#x27;s TVL, which is not '
                        "public.</p>")
            else:
                top = max(split, key=split.get)
                cc_line = (" CC is the largest part because every CC pool holds as much CC as the other token, by "
                           "value." if top == "CC" else "")
                dead_usd = sum(p["liq"] for p in pools if p.get("since"))
                dead_n = sum(1 for p in pools if p.get("since"))
                dead_line = (f" {e(money(dead_usd))} of it is in {dead_n} pool{'' if dead_n == 1 else 's'} not trading."
                             if dead_n else "")
                lead = (f'<div class="pfig num">{e(money(total))}<small>in {len(pools)} pool'
                        f'{"" if len(pools) == 1 else "s"}, their whole reserves</small></div>'
                        f'<p class="sub">What sits in {e(name)}&#x27;s pools, both sides at our prices, by token: not what '
                        f"trades near the price, which is the depth figure above.{cc_line}{dead_line} Not a TVL "
                        f"{e(name)} reports.</p>")
            # named by what it measures: a book venue's is depth within 1%, a pool venue's whole reserves
            # (until 1 Dec 2026 both were "Liquidity by token" under "measured the same way")
            ptitle = "Depth by token, within 1% of mid" if books and not pools else "Pool reserves by token"
            html_split, printed = split_html(split, tok, ctx, ptitle)
            out.append(f'<div class="panel"><div class="phead"><h3>{e(ptitle)}</h3></div>{lead}{html_split}</div>')
            data["split"] = {"total": total, "parts": {name_of(ctx, k): v for k, v in split.items()},
                             "shown": printed}
        else:
            out.append(f'<div class="panel pempty"><div class="phead"><h3>By token</h3></div>'
                       f'<p class="sub">{e(name)}&#x27;s order books are not read here, so what rests on them is not shown.</p></div>'
                       if rid in VOLUME_ONLY else
                       f'<div class="panel pempty"><div class="phead"><h3>By token</h3></div>'
                       f'<p class="sub">Every market of {e(name)} is halted right now, so what rests on its books is not shown.</p></div>'
                       if halted else
                       f'<div class="panel pempty"><div class="phead"><h3>By token</h3></div>'
                       f'<p class="sub">No {"book" if rid in ("temple", "rocky", "kora", "edel") else "pool"} of {e(name)} was '
                       "read this tick, so what rests on it is unknown right now.</p></div>")

        # daily volume
        if len(rows_d) >= MIN_CHART_DAYS:
            first = rows_d[0]["t"]
            srcs = [r["src"] for r in rows_d if r["usd"]]
            own = OWN_CHART.get(slug)
            if "venue_day" in srcs and own:
                first_own = next(r["t"] for r in rows_d if r["src"] == "venue_day")
                sub = f"{e(own)}, kept by us since {e(day_long(first_own))}"
                if first < first_own:
                    sub += (f"; before that, our reading of its 24-hour volume just after midnight UTC, from "
                            f"{e(day_long(first))}")
                sub += "."
            else:
                sub = (f"Our reading of {e(name)}&#x27;s own 24-hour volume just after each midnight UTC, kept "
                       f"since {e(day_long(first))}.")
                if n_own := srcs.count("venue_day"):
                    sub += (f" {n_own} day{'' if n_own == 1 else 's'} that reading missed or fell short of "
                            f"{'is' if n_own == 1 else 'are'} from its own daily candles.")
            first_part = next((r["t"] for r in rows_d if r.get("parts")), None)
            if stacked:
                sub += f" Split by market from {e(day_long(first_part))}."
                if any(r.get("shares") for r in rows_d):
                    sub += (" Days split by share: each market's share of its own 24-hour figures read just after "
                            f"midnight UTC, drawn over {e(name)}&#x27;s figure for the day.")
                why = f"Total only (before {day_short(first_part)})"
            elif slug in MARKET_RECORD and first_part:
                sub += (f" Venue total only for now: the split by market is kept from {e(day_long(first_part))} "
                        f"({part_days} day{'' if part_days == 1 else 's'} so far) and the bars stack by market once "
                        f"{MIN_STACK_DAYS} days are held.")
                why = ""
            elif slug in MARKET_RECORD:
                start = ("is filled from its hourly history at our next hourly read" if slug == "tradecraft"
                         else "starts with our next reading after midnight UTC")
                sub += (f" Venue total only for now: the split by market {start}, and the bars stack by market "
                        f"once {MIN_STACK_DAYS} days are held.")
                why = ""
            else:
                sub += f" Venue total only: {e(name)}&#x27;s volume by market is not kept per day."
                why = ""
            led = ctx.get("ledger")
            if led and any(r["t"] in set(led["days"]) for r in rows_d):
                n_out = sum(1 for r in rows_d if r["src"] == "outside")
                sub += (f" The last {len(led['days'])} days are the volume ledger&#x27;s, as published "
                        f"{e(ledger_stamp(led['t']))}, as the 7-day figure is.")
                if n_out:
                    sub += (f" {n_out} day{'' if n_out == 1 else 's'} there {'is' if n_out == 1 else 'are'} an outside "
                            "daily record of the closed day, where neither its own record nor our reading has it.")
            if stacked and any(r.get("moved") for r in rows_d):
                sub += f" Pairs that {e(name)} moved from USDCx to USDC are one market here, under today&#x27;s name."
            if slug == "temple":
                sub += " Longer venue totals stay in History below."
            panel, cdata = chart_panel("vs", "Daily volume by market" if stacked else "Daily volume", rows_d, sub,
                                       ser_cls, stacked, keep, why)
            out.append(panel)
            charts["vs"] = {"keys": keep, "cls": ser_cls, "ranges": cdata}
        else:
            why = (f"{e(name)}&#x27;s volume could not be read, and no day of it is on record." if vol is None and not rows_d
                   else f"No closed UTC day of {e(name)}&#x27;s volume is on record yet." if not rows_d
                   else f"{e(name)}&#x27;s daily record has {len(rows_d)} day{'' if len(rows_d) == 1 else 's'} so far; "
                        f"the chart draws from {MIN_CHART_DAYS}.")
            out.append(f'<div class="panel pempty"><div class="phead"><h3>Daily volume</h3></div><p class="sub">{why}</p></div>')

        # the markets
        mk24 = row.get("markets_24h_usd") or {}
        cards, rest_rows = [], []
        if books:
            read = {b["symbol"] for b in books}
            # with no 24h figure from the venue at all, a market missing from it is unknown, not "none"
            vol_none = f"none in {name}'s 24h report" if vol is not None else "unknown"
            for b in books[:CARDS]:
                cards.append(book_card(b, ctx, tok, name, _f(mk24.get(b["symbol"])), _no_volume(row, b["symbol"], vol_none)))
            for b in books[CARDS:]:
                rest_rows.append(_book_row(b, ctx, tok, _f(mk24.get(b["symbol"])), _no_volume(row, b["symbol"], vol_none)))
            others = [k for k in mk24 if k not in read and (_f(mk24[k]) or 0) > 0]
            cross = [k for k in others if not m.moved_to(k, read)]
            for k in sorted(others, key=lambda k: -float(mk24[k])):
                # a closed market's last volume is still in the 24 hours
                rest_rows.append(_unread_row(k, ctx, tok, float(mk24[k]), gaps.state_words(states.get(k)) or "book not read", now=m.moved_to(k, read)))
            heading = (f'<h3 class="mh">Markets <span>{len(books)} order book{"" if len(books) == 1 else "s"}, '
                       "deepest first</span></h3>")
            table_head = ("<th class=\"l\">Market</th><th>Mid</th><th class=\"hide-sm\">Spread</th><th>Within 1%</th>"
                          "<th class=\"hide-sm\">Cost of $1K</th><th class=\"hide-sm\">24h volume</th>")
            rest_title = f"{len(rest_rows)} more market{'' if len(rest_rows) == 1 else 's'}"
            never = [k for k in cross if k not in states]
            rest_sub = "Same measures, one row each." + (
                f" {e(_names(never, ctx))}: traded on {e(name)}, its book not read by us." if never else "")
            small = ""
        elif pools:
            big = [p for p in pools if p["liq"] >= FLOOR_USD]
            small_ps = [p for p in pools if p["liq"] < FLOOR_USD]
            per_pool = rid in ("oneswap", "supanova", "tradecraft")  # each pool's own 24h volume is in lp.json
            vol_none = "not read right now" if per_pool else f"none in {name}'s 24h report" if vol is not None else "unknown"
            for p in big[:CARDS]:
                cards.append(pool_card(p, ctx, tok, _no_volume(row, p["pair"], vol_none if p["kind"] == "cc" or per_pool
                                                               else "read, not published per pool")))
            for p in big[CARDS:]:
                rest_rows.append(_pool_row(p, ctx, tok, _no_volume(row, p["pair"], "not read right now" if per_pool else "unknown")))
            nt_last = ", those not trading last" if any(p["since"] for p in big) else ""
            heading = (f'<h3 class="mh">Pools <span>{len(big)} holding $1K or more, largest first{nt_last}'
                       "</span></h3>")
            table_head = ("<th class=\"l\">Pool</th><th>Reserves, $</th><th class=\"hide-sm\">Reserves</th>"
                          "<th class=\"hide-sm\">Within 1%</th><th>Cost of $1K</th><th class=\"hide-sm\">24h volume</th>"
                          "<th class=\"l hide-sm\">Status</th>")
            rest_title = f"{len(rest_rows)} more pool{'' if len(rest_rows) == 1 else 's'} holding $1K or more"
            rest_sub = "Same measures, one row each."
            small = (f' <span title="{e(", ".join(p["pair"] for p in small_ps))}">{len(small_ps)} '
                     f"pool{'' if len(small_ps) == 1 else 's'} under $1K "
                     f"({e(money(sum(p['liq'] for p in small_ps)))} in all)</span> are counted in the pool reserves, not listed."
                     if small_ps else "")
        else:
            # no book read this tick: the venue's own 24h figure per market still stands, each marked so
            traded = sorted((k for k in mk24 if (_f(mk24[k]) or 0) > 0), key=lambda k: -float(mk24[k]))
            rest_rows = [_unread_row(k, ctx, tok, float(mk24[k]), "book not read here" if rid in VOLUME_ONLY else
                                     "halted" if halted else "book not read this tick") for k in traded]
            heading = (f'<h3 class="mh">Markets <span>{len(traded)} traded in the last 24 hours, '
                       f"{'books not read here' if rid in VOLUME_ONLY else 'every market halted now' if halted else 'no book read this tick'}</span></h3>" if traded else '<h3 class="mh">Markets</h3>')
            table_head = ("<th class=\"l\">Market</th><th>Mid</th><th class=\"hide-sm\">Spread</th><th>Within 1%</th>"
                          "<th class=\"hide-sm\">Cost of $1K</th><th class=\"hide-sm\">24h volume</th>")
            rest_title = f"{len(traded)} market{'' if len(traded) == 1 else 's'}"
            rest_sub = f"Each market&#x27;s 24h volume as {e(name)} reports it; {'the market is halted now' if halted else 'its book is not read here' if rid in VOLUME_ONLY else 'its book was not read this tick'}."
            small = ""
        out.append(heading)
        rest_html = (f'<div class="panel mrest"><h3>{e(rest_title)}</h3><p class="sub">{rest_sub}{small}</p>'
                     f'<div class="tablewrap"><table class="mini"><thead><tr>{table_head}</tr></thead>'
                     f'<tbody>{"".join(rest_rows)}</tbody></table></div></div>') if rest_rows else (
            f'<p class="sub mrest">{small.strip()}</p>' if small else "")
        spot_notes = _spot_notes(f, ctx, books, pools, row, rid)
        if not perps and not rest_rows and cards:
            out.append(f'<div class="mgrid">{"".join(cards)}{_notes_html(notes + spot_notes, len(cards))}</div>')
            notes = []
        else:
            if cards:
                out.append(f'<div class="mgrid">{"".join(cards)}</div>')
            elif not books and not pools and not rest_rows:
                out.append(f'<p class="sub">No market of {e(name)} was read this tick.</p>')
            out.append(rest_html)
            notes += spot_notes
        data["spot"] = {"volume_24h": vol, "volume_7d": s7["usd"], "days_7d": s7["days"], "ledger_t": s7["ledger_t"],
                        "depth_1pct": depth,
                        "depth_rank": d_rank, "depth_n": len(ranked), "markets_1k": k_mk, "markets": n_mk,
                        "share": share, "share_rank": f.get("spot_rank"), "share_n": f.get("spot_n"),
                        "books": len(books), "pools": len(pools)}

    # ---- the perps part
    if perp_id:
        prow = ctx["rows"].get(perp_id) or {}
        pv = f.get("perp_volume")
        oi = f.get("open_interest")
        depth_p = sum(x["depth_1pct_usd"] for x in perps if x.get("depth_1pct_usd")) or None
        total_p = sum(ctx["perp_vol"].values())
        ranked_p = sorted(ctx["perp_vol"], key=lambda i: -ctx["perp_vol"][i])
        p_rank = ranked_p.index(perp_id) + 1 if perp_id in ranked_p else None
        ptok, _ = assign_colours([], [tkey(x.get("base") or "?") for x in perps])
        tiles = []
        if pv is not None:
            tiles.append(_tile("Perps volume, 24h", e(money(pv)),
                               "its own figure, in dollars" if f.get("id") in _vp().PERP_VOLUME_USD
                               else "turnover in each market's quote token"))
        else:
            v30 = f.get("perp_volume_30d") or prow.get("volume_30d_usd")
            tiles.append(_tile("Perps volume, 24h", "unknown", e(UNCONFIRMED), True) if prow.get("volume_doubt") else
                         _tile("Perps volume, 24h", "not published",
                               e(f"{money(v30)} over 30 days, its own figure" if v30 else f"{name} publishes none"), True))
        if oi is not None:
            tiles.append(_tile("Open interest", e(money(oi)), e(f"{len(perps)} markets, at mark price")))
        else:
            tiles.append(_tile("Open interest", "not published", e(f"{name} publishes none we can read"), True))
        if depth_p:
            n_read = sum(1 for x in perps if x.get("depth_1pct_usd"))
            unread_p = len(perps) - n_read
            tiles.append(_tile("Depth within 1% of mid", e(money(depth_p)),
                               e(f"{n_read} of {len(perps)} perp books, both sides"
                                 + (f"; {unread_p} with no book read" if unread_p else ""))))
        else:
            tiles.append(_tile("Depth within 1% of mid", "not measured", "only the best bid and ask are read", True))
        if all(x.get("turnover_24h_usd") is None for x in perps):
            tiles.append(_tile("Perp markets we read", str(len(perps)), "no 24h figure: trading is unknown"))
            live = None
        else:
            live = sum(1 for x in perps if (x.get("turnover_24h_usd") or 0) >= PERP_FLOOR_USD)
            tiles.append(_tile("Markets trading $1K+", f"{live}<small>of {len(perps)}</small>", "$1K or more in 24h"))
        if pv and total_p:
            # a venue that publishes only a 30-day figure is not in the share: said, with its daily average
            # (Canborsa's ~$875K a day was more than Rocky's and Ekiden's together on 1 Dec 2026)
            only30 = [r for i, r in ctx["rows"].items() if r.get("kind") == "Perpetuals" and r.get("status") in LIVE
                      and i not in ctx["perp_vol"] and r.get("volume_30d_usd") and not r.get("volume_doubt")]
            # named by count, not by name: an Overview names no other venue
            out30 = (f"; {len(only30)} venue{'' if len(only30) == 1 else 's'} publishing 30 days only "
                     f"(about {money(sum(r['volume_30d_usd'] for r in only30) / 30)} a day) not in it" if only30 else "")
            tiles.append(_tile("Share of perps volume, 24h", e(pct(pv / total_p)),
                               e(f"#{p_rank} of {len(ranked_p)} with a 24h figure{out30}")))
        else:
            tiles.append(_tile("Share of perps volume, 24h", "unknown", "no 24h figure", True))
        if spot:
            out.append('<h3 class="mh mhp">Perpetuals <span>the perps markets, measured the same way on every perps '
                       "venue</span></h3>")
        out.append(f'<div class="stats ovstats">{"".join(tiles)}</div>')
        # open interest by market
        def pair(x: dict) -> str:  # one name a market: Ekiden lists the same pairs on both of its versions
            return f"{x.get('base')}/{x.get('quote')}" + (f" {x['version']}" if x.get("version") else "")
        ois = {pair(x): x["open_interest_usd"] for x in perps if x.get("open_interest_usd")}
        if ois:
            okeys = {pair(x): tkey(x.get("base") or "?") for x in perps}
            tot_oi = sum(ois.values())
            segs, keys_ = [], []
            for k, v in sorted(ois.items(), key=lambda kv: -kv[1]):
                w = v / tot_oi * 100
                c = _cls(ptok, okeys[k])
                segs.append(f'<i class="{c}" style="width:{w:.3f}%" title="{e(k)}: {e(money(v))}, {w:.1f}%"></i>')
                keys_.append(f'<span class="tk"><i class="{c}"></i><b>{e(k)}</b> {e(money(v))} <em>{w:.1f}%</em></span>')
            out.append(f'<div class="panel"><div class="phead"><h3>Open interest by market</h3></div>'
                       f'<div class="pfig num">{e(money(tot_oi))}<small>open contracts at mark price</small></div>'
                       f'<p class="sub">Each market&#x27;s open contracts, as {e(name)} publishes them.</p>'
                       f'<div class="tbar" role="img" aria-label="Open interest by market">{"".join(segs)}</div>'
                       f'<div class="tkey">{"".join(keys_)}</div></div>')
            data["oi"] = {"total": tot_oi, "parts": ois}
        else:
            out.append(f'<div class="panel pempty"><div class="phead"><h3>Open interest by market</h3></div>'
                       f'<p class="sub">{e(name)} publishes no open interest we can read, so none is shown.</p></div>')
        prow_d = perp_days(slug, ctx)
        if len([r for r in prow_d if r["usd"]]) >= MIN_CHART_DAYS:
            sub = (f"Our reading of {e(name)}&#x27;s 24-hour perps volume just after each midnight UTC, kept since "
                   f"{e(day_long(prow_d[0]['t']))}. Venue total only: perps volume by market is not kept per day."
                   f"{e(PERP_DAYS_NOTE.get(slug, ''))}")
            panel, cdata = chart_panel("vp", "Daily perps volume", prow_d, sub, {}, False, [], "")
            out.append(panel)
            charts["vp"] = {"keys": [], "cls": {}, "ranges": cdata}
        else:
            why = (f"{e(name)} publishes no 24-hour volume, so there is no daily record to draw." if pv is None and not prow.get("volume_doubt")
                   else f"Our daily reading of {e(name)}&#x27;s perps volume has under {MIN_CHART_DAYS} days so far.")
            out.append(f'<div class="panel pempty"><div class="phead"><h3>Daily perps volume</h3></div><p class="sub">{why}</p></div>')
        by = ("the most open interest first" if any(x.get("open_interest_usd") for x in perps) else
              "the most traded first" if any(x.get("turnover_24h_usd") for x in perps) else "as the venue lists them")
        out.append(f'<h3 class="mh">Perp markets <span>{len(perps)} markets, {by}</span></h3>')
        pcards = [perp_card(x, ctx, ptok) for x in perps[:CARDS]]
        prest = perps[CARDS:]
        perp_none = lambda x: "not published" if x.get("turnover_reported_usd") is None else NOT_CONFIRMED  # noqa: E731
        perp_notes = _perp_notes(f, perps)
        if prest:
            rows_html = "".join(
                f'<tr><td class="l"><i class="sw {_cls(ptok, tkey(x.get("base") or "?"))}"></i><b>{e(x.get("base") or "?")}/{e(x.get("quote") or "")}</b>{" " + e(x["version"]) if x.get("version") else ""}</td>'
                f'<td>{e(px(x.get("mark") or x.get("last"))) if (x.get("mark") or x.get("last")) else "n/a"}</td>'
                f'<td>{"n/a" if x.get("basis") is None else e(signed(x["basis"] * 100, 2)) + "%"}</td>'
                f'<td class="hide-sm">{_funding_text(x)}</td>'
                f'<td class="hide-sm">{"one-sided" if x.get("spread_bps") is None else e(bp(x["spread_bps"], 2))}</td>'
                f'<td class="hide-sm">{"not published" if x.get("open_interest_usd") is None else e(money(x["open_interest_usd"]))}</td>'
                f'<td>{perp_none(x) if x.get("turnover_24h_usd") is None else e(money(x["turnover_24h_usd"]))}</td></tr>'
                for x in prest)
            out.append(f'<div class="mgrid">{"".join(pcards)}</div>'
                       f'<div class="panel mrest"><h3>{len(prest)} more perp markets</h3><div class="tablewrap"><table class="mini">'
                       '<thead><tr><th class="l">Market</th><th>Price</th><th>Basis</th><th class="hide-sm">Funding</th>'
                       '<th class="hide-sm">Spread</th><th class="hide-sm">Open interest</th>'
                       f'<th>24h volume</th></tr></thead><tbody>{rows_html}</tbody></table></div></div>')
            notes += perp_notes
        elif pcards:
            out.append(f'<div class="mgrid">{"".join(pcards)}{_notes_html(notes + perp_notes, len(pcards))}</div>')
            notes = []
        else:
            out.append(f'<p class="sub">No perp market of {e(name)} was read this tick.</p>')
            notes += perp_notes
        data["perps"] = {"volume_24h": pv, "open_interest": oi, "depth_1pct": depth_p, "markets": len(perps),
                         "trading": live, "share": (pv / total_p) if pv and total_p else None,
                         "share_rank": p_rank, "share_n": len(ranked_p)}
    if notes:
        out.append(_notes_html(notes))

    blob = json.dumps(data, separators=(",", ":"), default=float).replace("</", "<\\/")
    head = (f'<div class="ovtop"><h2>Overview</h2><span class="asof">As of {e(vp.stamp(t))}. The five figures '
            "below are measured the same way on every venue page.</span></div>")
    html_out = (f'  <section class="block ov" id="overview">\n    {head}\n    ' + "\n    ".join(x for x in out if x)
                + f'\n    <script type="application/json" id="ovdata">{blob}</script>\n  </section>')
    script = ""
    if charts:
        cdata = json.dumps({cid: c for cid, c in charts.items()}, separators=(",", ":")).replace("</", "<\\/")
        script = f"const OV = {cdata};\n{JS}"
    return html_out, script


def _names(keys: list[str], ctx: dict) -> str:
    labels = [label(ctx, k) for k in keys]
    return labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]


def _book_row(b: dict, ctx: dict, tok: dict, vol: float | None, vol_none: str) -> str:
    cost = cost_html(b["cost_buy_bps"], b["cost_sell_bps"], False)
    return (f'<tr><td class="l"><i class="sw {_cls(tok, b["base"])}"></i><b>{e(label(ctx, b["symbol"]))}</b></td>'
            f'<td>{b["mid"]:,.{_book_decimals(b)}f}</td><td class="hide-sm">{e(bp(b["spread_bps"], 2))}</td>'
            f'<td>{e(money(b["depth1"]))}</td><td class="hide-sm">{cost}</td>'
            f'<td class="hide-sm">{e(money(vol)) if vol is not None else f"<span class=none>{e(vol_none)}</span>"}</td></tr>')


def _states(f: dict) -> dict[str, str]:
    """Why a book of the venue that traded is in no figure, where the venue's own answer says it (gaps.py ``states``)."""
    return {k: x for g in f.get("own_gaps") or [] for k, x in (g.get("states") or {}).items()}


def _unread_row(k: str, ctx: dict, tok: dict, vol: float, why: str = "book not read",
                now: str | None = None) -> str:
    """A market with volume and no book read; ``now``: the one it was closed for, said once in the row."""
    base = (split_market(k) or ("?", "?"))[0]
    na = f'<span class="none">{"closed" if now else e(why)}</span>'
    first = f'<span class="none">closed, now {e(label(ctx, now))}</span>' if now else na
    return (f'<tr><td class="l"><i class="sw {_cls(tok, base)}"></i><b>{e(label(ctx, k))}</b></td><td>{first}</td>'
            f'<td class="hide-sm">{na}</td><td>{na}</td><td class="hide-sm">{na}</td><td class="hide-sm">{e(money(vol))}</td></tr>')


def _pool_row(p: dict, ctx: dict, tok: dict, vol_none: str = "unknown") -> str:
    none = '<span class="none">not published</span>'
    keys = [k for k in colour_tokens(p["pair"]) if k != "CC"] or ["CC"]
    if p["res"]:
        (ra, sa), (rb, sb) = p["res"]
        res = f"{e(amount(ra))} {e(sa)}, {e(amount(rb))} {e(sb)}"
    else:
        res = none
    c = p["cost_sell_bps"] if p["cost_sell_bps"] is not None else p["cost_buy_bps"]
    cost = (f'<span class="{cost_class(c)}">{c:.0f} bp</span>' if c is not None
            else '<span class="none">not trading</span>' if p["since"] and p["res"] else none)
    vol = e(money(p["vol24"])) if p["vol24"] is not None else f'<span class="none">{e(vol_none)}</span>'
    nt = bool(p["since"])
    status = ('<td class="l flag hide-sm">not trading</td>' if nt else '<td class="l hide-sm"><span class="muted">trading</span></td>')
    ntm = '<span class="ntm">not trading</span>' if nt else ""
    return (f'<tr><td class="l"><i class="sw {_cls(tok, keys[0])}"></i><b>{e(p["pair"])}</b>{ntm}</td>'
            f'<td>{e(money(p["liq"]))}</td><td class="hide-sm">{res}</td><td class="hide-sm">{e(money(p["depth1"]))}</td>'
            f'<td>{cost}</td><td class="hide-sm">{vol}</td>{status}</tr>')


def _spot_notes(f: dict, ctx: dict, books: list, pools: list, row: dict, rid: str) -> list[str]:
    name = e(f["name"])
    out = []
    if books:
        out.append("Depth: dollars resting within 1% (and 0.5%) of each book&#x27;s own mid, bids and asks added together. "
                   "Pools get the same measure from their reserves, so books and pools compare.")
        out.append(f"Depth by token: that depth split by what rests: bids in the token they are quoted in, asks "
                   f"in the token offered. Not TVL: {name}&#x27;s deposits are not public, and nothing stands in for them.")
        fees = sorted({round(b["fee"] * 1e4, 2) for b in books})
        fee = (f"{fees[0]:g} bp" if len(fees) == 1 else f"{fees[0]:g} to {fees[-1]:g} bp") if fees else "its"
        out.append(f"Cost of a $1K trade: the book walked from mid with $1K each way, {name}&#x27;s taker fee "
                   f"({fee}) in. {e(_network_fee_line(rid, f['name'], 'trade'))}")
    if row.get("markets_24h_usd"):
        out.append("A market&#x27;s 24h volume: " + (
            f"its settled volume in dollars, as {name} reports it." if _vp().VOLUME_BASIS.get(rid) == "usd"
            else "the book&#x27;s turnover in its quote token, converted to dollars (USDC.B at $1, other quote "
                 "tokens at our price)."))
    if pools:
        out.append("Our price of a token (on the cards, \"vs our price\"): every venue that trades it, weighted by what "
                   "each can trade within 1% of its own price; CC&#x27;s across every CC/USDCx pool and book. Its "
                   "token page shows each venue.")
        out.append("Pool reserves: a CC pool is twice its CC reserve at our CC price (its token side is worth the same "
                   "at the pool&#x27;s own price); a pool of two other tokens is both sides at our prices. The site&#x27;s "
                   f"own rule. Not a TVL {name} reports, and not depth: a pool fills only a small part of its reserves "
                   "near its price.")
        out.append("Depth within 1%: what moves each pool&#x27;s price 1% up plus what moves it 1% down, from its "
                   "reserves: the same measure as an order book&#x27;s bids and asks within 1%, so pools and books "
                   "compare. A pool not trading has none.")
        if any(p.get("version") for p in pools):
            out.append(f"V7: {name}&#x27;s concentrated-liquidity pools, listed beside the V4 pool of the same pair. Each "
                       "holds different liquidity at different prices, read range by range every five minutes; reserves "
                       "are both sides at our prices, uncollected fees left out. A V7 pool can run out: a size it cannot "
                       f"take whole has no cost here. Its 24h volume is {name}&#x27;s own figure for the pool, counted in "
                       "the venue&#x27;s total. Its V7 quotes state no network fee; our own trades were on V4.")
        out.append(f"Price impact and cost of a $1K trade: priced on the pool&#x27;s reserves with {name}&#x27;s own "
                   f"formula, against the pool&#x27;s own mid. {e(_network_fee_line(rid, f['name'], 'swap'))}")
        out.append("The bar on a pool card: its two sides at our prices, even when the pool&#x27;s price is ours. "
                   f"The pool&#x27;s price against ours is grey under {GAP_QUIET_BPS} bp, coloured past it and bold "
                   f"past {GAP_LOUD_BPS // 100}%. The cost of $1K is green at {COST_CHEAP_BPS} bp or less and grey "
                   f"past {COST_DEAR_BPS} bp.")
        if any(p["since"] for p in pools):
            out.append("Not trading: the pool&#x27;s reserves stood still while its price left the market. Its reserves stay "
                       "in the pool reserves figure; it is out of every price, depth figure and comparison.")
    mk24 = row.get("markets_24h_usd") or {}
    read = {b["symbol"] for b in books}
    states = _states(f)
    out_all = [k for k in mk24 if books and k not in read and (_f(mk24[k]) or 0) > 0 and not m.moved_to(k, read)]
    cross = [k for k in out_all if k not in states]
    if quiet := [k for k in out_all if k in states]:
        one = len(quiet) == 1
        said = ", ".join(f"{label(ctx, k)} ({gaps.state_words(states[k])})" for k in quiet)
        out.append(f"In no depth here right now: {e(said)}. {'Its' if one else 'Their'} 24h volume is in {name}&#x27;s figure.")
    if cross:
        out.append(f"Its {e(_names(cross, ctx))} book{'' if len(cross) == 1 else 's'} {'is' if len(cross) == 1 else 'are'} "
                   "not read: the depth and the depth by token here leave "
                   f"{'it' if len(cross) == 1 else 'them'} out, so they read low. "
                   f"{'Its' if len(cross) == 1 else 'Their'} 24h volume is in {name}&#x27;s figure.")
    basis = _vp().VOLUME_BASIS.get(rid)
    if f.get("spot_volume") is not None:
        how = {"usd": f"{name}&#x27;s own figure, read by us", "cc": f"{name}&#x27;s own CC volume at our CC price",
               "cc_leg": "the CC side of each CC pool, at our CC price",
               "quote": "each book&#x27;s turnover in its quote token, converted to dollars"}.get(basis, "converted by us")
        out.append(f"Volume is {how}; we do not count trades ourselves. Seven days and the last 30 daily bars: the "
                   "published volume ledger (api/v1/volume.json, rewritten after each UTC day closes), so every page "
                   "of the site shows one figure for the same days.")
    out.append("Left out until measured for every venue: last price and 24h high and low, trade count and users "
               "(a venue&#x27;s own count is shown as its own, not compared), deposits and withdrawals.")
    if f.get("keyed"):
        out.append(temple_routes.checked(name, f.get("own_gaps"), f.get("row_note") or ""))
    return out


def _perp_notes(f: dict, perps: list) -> list[str]:
    name = e(f["name"])
    quotes = ", ".join(sorted({e(x.get("quote") or "") for x in perps if x.get("quote")})) or "its quote token"
    vol = (f"Perps volume: each market&#x27;s 24h volume in dollars, as {name} reports it." if f.get("id") in
           _vp().PERP_VOLUME_USD else
           f"Perps volume: each market&#x27;s 24h turnover in its quote token ({quotes}), counted at $1.")
    out = [f"{vol} Open interest: open contracts at mark price. Basis: the perp&#x27;s price over the outside "
           "spot price."]
    every = sorted({x.get("funding_interval_s") for x in perps if x.get("funding_interval_s")})
    if every:
        per = ", ".join("every hour" if s == 3600 else f"every {s // 60} minutes" for s in every)
        out.append(f"Funding: {name}&#x27;s rate for its own period ({per}), with the same rate scaled to one hour.")
    elif perps:
        out.append(f"Funding: {name} publishes no funding rate we can read.")
    if not any(x.get("depth_1pct_usd") for x in perps):
        out.append(f"Depth: {name}&#x27;s perp books are read at the top only, so their depth is not measured.")
    return out


# === styles and script ========================================================

def series_css() -> str:
    light = "\n".join(f".ov .s{i + 1}{{fill:{c};background:{c}}}" for i, c in enumerate(LIGHT))
    dark = "\n".join(f':root[data-theme="dark"] .ov .s{i + 1}{{fill:{c};background:{c}}}' for i, c in enumerate(DARK))
    return light + "\n" + dark


CSS = r"""
/* ===== the Overview (venue_overview.py) ===== */
.ov { --good: #0b7a4e; --bad: #c22f39; }
:root[data-theme="dark"] .ov { --good: #3ddc97; --bad: #ff6b74; }
.ovtop { display: flex; align-items: baseline; gap: 6px 16px; flex-wrap: wrap; }
.ovtop h2 { margin: 0; }
.ovtop .asof { color: var(--text-2); font-size: 13px; }
.ovstats { margin: 14px 0 16px; }
.ovstats .stat { padding: 14px 16px; }
.ovstats .v { font-size: 22px; font-weight: 700; letter-spacing: -0.01em; margin-top: 4px; line-height: 1.25; }
.ovstats .v small { font-size: 13px; font-weight: 600; color: var(--text-2); margin-left: 4px; }
.ovstats .v.unk { font-size: 17px; font-weight: 600; color: var(--text-2); line-height: 1.6; }
.ovstats .n { color: var(--text-2); font-size: 12px; margin-top: 4px; line-height: 1.4; }
.vsays { margin: -6px 0 12px; color: var(--text-2); font-size: 13px; }
.vsays b { color: var(--text); }
.ov .panel { margin-top: 16px; }
.phead { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.phead h3 { margin: 0; }
.pfig { font-size: 26px; font-weight: 700; letter-spacing: -0.01em; margin: 6px 0 2px; }
.pfig small { font-size: 13px; font-weight: 500; color: var(--text-2); margin-left: 8px; letter-spacing: 0; }
.ov .panel > .sub { margin: 2px 0 14px; max-width: 92ch; }
.ov .panel > .sub.vsub { margin: 10px 0 0; }
.tbar { display: flex; gap: 2px; height: 12px; margin: 4px 0 12px; }
.tbar i { display: block; height: 100%; min-width: 2px; }
.tbar i:first-child { border-radius: 6px 0 0 6px; }
.tbar i:last-child { border-radius: 0 6px 6px 0; }
.tbar i:only-child { border-radius: 6px; }
.tkey { display: flex; flex-wrap: wrap; gap: 8px 22px; font-size: 13px; color: var(--text-2); }
.tk { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.tk i { width: 10px; height: 10px; border-radius: 3px; display: inline-block; }
.tk b { color: var(--text); font-weight: 600; }
.tk em { font-style: normal; color: var(--text-2); }
.ov .tu { background: var(--text-3); fill: var(--text-3); }
.ov .to { background: #d3d8e1; fill: #d3d8e1; }
:root[data-theme="dark"] .ov .to { background: #3b4157; fill: #3b4157; }
.ov .panel.pempty { padding: 14px 20px; }
.ov .panel.pempty .sub { margin: 4px 0 0; }
.ov .tn { background: color-mix(in srgb, var(--text-3) 45%, transparent); }
.ov i.sx { background: var(--text-3); }
.ov i.so { background: var(--line-2); }
:root[data-theme="dark"] .ov i.so { background: #4a4f66; }
.rng[hidden] { display: none; }
.vbox { position: relative; }
.vwrap { position: relative; margin-top: 6px; }
.vchart { display: block; width: 100%; height: auto; }
.vchart .g { stroke: var(--line); stroke-width: 1; }
.vchart .base { stroke: var(--line-2); stroke-width: 1; }
.vchart text { fill: var(--text-2); font: 11px Inter, system-ui, -apple-system, "Segoe UI", sans-serif; font-variant-numeric: tabular-nums; }
.vchart .gap { fill: var(--card); }
.vchart .sa { fill: var(--accent); }
.vchart .sx { fill: var(--text-3); }
.vchart .so { fill: var(--line-2); }
:root[data-theme="dark"] .vchart .so { fill: #4a4f66; }
.vchart .hit { fill: transparent; cursor: default; }
.vchart .hit:hover { fill: var(--text); fill-opacity: .04; }
.vchart.narrow { display: none; }
.vleg { display: flex; flex-wrap: wrap; gap: 6px 18px; font-size: 12px; color: var(--text-2); margin: 10px 0 0; }
.vleg span { display: inline-flex; align-items: center; gap: 6px; }
.vleg i { width: 10px; height: 10px; border-radius: 3px; display: inline-block; }
.vleg .sx { background: var(--text-3); }
.vleg .so { background: var(--line-2); }
:root[data-theme="dark"] .vleg .so { background: #4a4f66; }
.vtip { position: absolute; z-index: 5; pointer-events: none; display: none; min-width: 200px; background: var(--card); border: 1px solid var(--line-2); border-radius: 10px; padding: 10px 12px; font-size: 12px; box-shadow: 0 2px 6px rgba(13, 20, 33, .08); }
.vtip b { display: block; font-size: 13px; margin-bottom: 6px; }
.vtip div { display: flex; justify-content: space-between; gap: 14px; padding: 2px 0; font-variant-numeric: tabular-nums; }
.vtip div span { display: inline-flex; align-items: center; gap: 6px; color: var(--text-2); }
.vtip div span i { width: 8px; height: 8px; border-radius: 2px; display: inline-block; }
.vtip .tot { border-top: 1px solid var(--line); margin-top: 4px; padding-top: 6px; font-weight: 600; }
.ov details.vtable { margin-top: 12px; }
.ov details.vtable summary { cursor: pointer; color: var(--accent); font-weight: 600; font-size: 13px; }
.ov details.vtable .tablewrap { max-height: 360px; overflow: auto; margin-top: 8px; }
.ov details.vtable td, .ov details.vtable th { padding: 6px 8px; font-size: 12px; }
.mh { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; margin: 28px 0 12px; font-size: 16px; font-weight: 700; }
.mh span { color: var(--text-2); font-size: 13px; font-weight: 500; }
.mh.mhp { margin-top: 40px; font-size: 18px; }
.mgrid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px; }
.mcard { border: 1px solid var(--line); border-radius: 16px; padding: 16px 18px 12px; background: var(--card); min-width: 0; display: flex; flex-direction: column; }
.mcard header { display: flex; align-items: center; gap: 8px; min-height: 22px; }
.mcard header b { font-size: 15px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.ov .sw { width: 10px; height: 10px; border-radius: 3px; flex-shrink: 0; display: inline-block; }
.tlogo { width: 18px; height: 18px; border-radius: 50%; flex-shrink: 0; object-fit: cover; }
.tlogo + .tlogo { margin-left: -6px; }
.mcard header .flag { margin-left: auto; font-size: 12px; font-weight: 600; color: var(--bad); white-space: nowrap; }
.mcard header .kind { margin-left: auto; font-size: 12px; color: var(--text-2); white-space: nowrap; }
.mpx { font-size: 22px; font-weight: 700; letter-spacing: -0.01em; margin: 8px 0 0; line-height: 1.25; }
.mpx small { font-size: 12px; font-weight: 500; color: var(--text-2); margin-left: 4px; letter-spacing: 0; }
.mpx2 { color: var(--text-2); font-size: 12px; margin: 2px 0 0; min-height: 18px; }
.mpx2.two span.l1, .mpx2.two span.l2 { display: block; min-height: 18px; }
.gq { color: var(--text-2); }
.gup { color: var(--good); }
.gdn { color: var(--bad); }
.gb { font-weight: 700; }
.clo { color: var(--good); }
.chi { color: var(--text-2); font-weight: 500; }
.rbar { display: flex; gap: 2px; height: 6px; margin: 14px 0 0; }
.rbar i { display: block; height: 100%; min-width: 2px; }
.rbar i:first-child { border-radius: 3px 0 0 3px; }
.rbar i:last-child { border-radius: 0 3px 3px 0; }
.rbar.rnone i { width: 100%; border-radius: 3px; background: var(--line); }
.rlab { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin: 6px 0 0; font-size: 12px; color: var(--text); font-weight: 600; font-variant-numeric: tabular-nums; }
.rlab span { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.rlab .rhow { color: var(--text-2); font-weight: 500; font-size: 11px; }
.mcard.nt .rlab { color: var(--text-2); }
.sil { display: block; width: 100%; height: 56px; margin: 12px 0 0; }
.sil .bidf { fill: var(--up); fill-opacity: .12; }
.sil .askf { fill: var(--down); fill-opacity: .12; }
.sil .bidl { fill: none; stroke: var(--up); stroke-width: 1.5; stroke-linejoin: round; }
.sil .askl { fill: none; stroke: var(--down); stroke-width: 1.5; stroke-linejoin: round; }
.sil .midl { stroke: var(--line-2); stroke-width: 1; }
.silax { display: grid; grid-template-columns: 1fr auto 1fr; font-size: 11px; color: var(--text-2); margin: 4px 0 2px; font-variant-numeric: tabular-nums; }
.silax span:nth-child(2) { text-align: center; }
.silax span:last-child { text-align: right; }
.silax b { color: var(--text); font-weight: 600; }
.mcard dl { margin: 10px 0 0; display: grid; }
.mcard dl div { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; padding: 7px 0; border-top: 1px solid var(--line); font-size: 13px; }
.mcard dt { color: var(--text-2); white-space: nowrap; }
.mcard dd { margin: 0; font-weight: 600; text-align: right; font-variant-numeric: tabular-nums; }
.mcard dd .muted { font-weight: 500; }
.ov .none { color: var(--text-2); font-weight: 500; font-style: italic; }
.mcard dd.none { color: var(--text-2); font-weight: 500; font-style: italic; }
.mrest { margin-top: 16px; }
.mrest td, .mrest th { padding: 9px 8px; font-size: 13px; }
.mrest td .sw { margin-right: 8px; vertical-align: 0; }
.mrest td.flag { color: var(--bad); font-weight: 600; }
.mrest .ntm { display: none; color: var(--bad); font-size: 12px; font-weight: 600; }
.mnotes { border-radius: 16px; background: var(--bg-2); padding: 16px 20px; min-width: 0; }
.mgrid > .mnotes { grid-column: span var(--s3, 3); }
.mnotes h3 { margin: 0 0 6px; font-size: 14px; font-weight: 700; }
.mnotes ul.notes { margin: 0; }
.mnotes ul.notes li { margin: 5px 0; line-height: 1.5; }
.ov > .mnotes { margin-top: 16px; }
@media (max-width: 1100px) {
  .mgrid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .mgrid > .mnotes { grid-column: span var(--s2, 2); }
}
@media (max-width: 720px) {
  .mgrid { grid-template-columns: 1fr; }
  .mgrid > .mnotes { grid-column: auto; }
  .ovstats .stat:last-child:nth-child(odd) { grid-column: 1 / -1; }
  .vchart.wide { display: none; }
  .vchart.narrow { display: block; }
  .pfig { font-size: 22px; }
  .pfig small { display: block; margin: 2px 0 0; }
  .tkey { gap: 6px 16px; font-size: 12px; }
  .mrest .ntm { display: block; }
}
""" + series_css()

JS = r"""
(function () {
  document.querySelectorAll(".ov .seg[data-for]").forEach(function (seg) {
    var box = document.getElementById(seg.getAttribute("data-for"));
    seg.querySelectorAll("button").forEach(function (b) {
      b.addEventListener("click", function () {
        seg.querySelectorAll("button").forEach(function (x) { x.setAttribute("aria-pressed", x === b ? "true" : "false"); });
        box.querySelectorAll(".rng").forEach(function (r) { r.hidden = r.getAttribute("data-r") !== b.getAttribute("data-r"); });
      });
    });
  });
  function fmt(v) {
    var a = Math.abs(v), one = function (x) { var s = x.toFixed(1); return s.slice(-2) === ".0" ? s.slice(0, -2) : s; };
    if (a >= 999950) return "$" + one(v / 1e6) + "M";
    if (a >= 99950) return "$" + Math.round(v / 1e3) + "K";
    if (a >= 999.5) return "$" + one(v / 1e3) + "K";
    return "$" + v.toFixed(0);
  }
  document.querySelectorAll(".ov .vbox").forEach(function (box) {
    var c = OV[box.id], tip = box.querySelector(".vtip");
    if (!c || !tip) return;
    box.querySelectorAll(".vchart .hit").forEach(function (h) {
      h.addEventListener("mousemove", function (ev) {
        var d = c.ranges[h.getAttribute("data-c")][+h.getAttribute("data-i")];
        var s = "<b>" + d.day + "</b>";
        if (d.usd == null) {
          s += "<div><span>No record for this day</span></div>";
        } else if (d.parts) {
          for (var i = c.keys.length - 1; i >= 0; i--) {  /* the top of the stack first, as drawn */
            var k = c.keys[i];
            if (!d.parts[k]) continue;
            s += '<div><span><i class="' + (c.cls[k] || "so") + '"></i>' + k + "</span>" +
              (d.shares ? (d.shares[k] * 100).toFixed(1) + "%" : fmt(d.parts[k])) + "</div>";
          }
          s += '<div class="tot"><span>Total</span>' + fmt(d.usd) + "</div>";
        } else {
          s += "<div><span>" + (c.keys.length ? "Total (not split by market)" : "Volume") + "</span>" + fmt(d.usd) + "</div>";
        }
        tip.innerHTML = s;
        tip.style.display = "block";
        var r = box.getBoundingClientRect(), x = ev.clientX - r.left + 14, y = ev.clientY - r.top + 14;
        if (x + tip.offsetWidth > r.width) x = ev.clientX - r.left - tip.offsetWidth - 14;
        tip.style.left = Math.max(0, x) + "px"; tip.style.top = y + "px";
      });
      h.addEventListener("mouseleave", function () { tip.style.display = "none"; });
    });
  });
})();
"""
