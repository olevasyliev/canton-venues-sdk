"""Daily cross-check: do the figures on our venue cards match what outside sources say right now?

Reads what every card shows (``venues/published.json``, written by the publish guard), fetches the
same figures independently, and compares. Three kinds of source:

- the venue's own keyless API, read directly here rather than through the collector, priced at
  CoinGecko's CC price rather than ours. Same figure, same 24h window: ``GAP`` applies.
- the venue's volume by another route of its own (``second_figures``), ``SECOND_GAP``.
- DefiLlama's Canton lists (DEX volume per protocol, protocol TVL on Canton). Its windows and token
  prices are its own (not checked against its docs), so only a gap over ``LLAMA_GAP`` counts, and
  only where the venue's own API did not confirm the same figure: the venue's record outranks an
  aggregator's (16.10: Pool Party's $2.0K matched its own API to the dollar, DefiLlama read $3.7K).

The weekly card (weekly.py, ``api/v1/weekly.json``) is checked too, when ``--weekly`` is given: each
counted venue's seven-day sum against DefiLlama's daily figures for the same days (``LLAMA_GAP``),
Temple's against Temple's own settled volume read again day by day (``GAP``), and the card's age. Temple's
markets quoted in another token than a dollar are 5% of its week, too few to show in that sum when they are
wrong, so the volume ledger's figure for them (``volume.json`` beside the card) is held against Temple's list of
trades by itself (``SECOND_GAP``, 31 Dec 2026): the X cards count them from the ledger (xfigures.Data.beyond).

When any gap is over its threshold, or the cards have not been republished for ``STALE_CARDS_S``,
ONE Telegram message goes from the site's bot (TELEGRAM_BOT_TOKEN, @cantonvenuesbot) to the
owner's chat (CONTACT_CHAT_ID), both from the server's .env, the same pair contact.py uses. When
everything agrees, nothing is sent. A source that fails to answer is reported as n/a, never as 0.

Since 2026-11-10 (the owner got the same two Pool Party lines every morning for eleven days, with
nothing to do about them): a source that does not answer is told once, not again each day it stays
silent (``--state`` keeps which were told); and a venue the collector itself reports as not read
(``--summary``: ``down_since``, ``optional_down``) is the watchdog's to tell, so its held card and its
silent API are left out here. A figure that disagrees is still told every day it holds: that is a
wrong number in public. Every message ends with what to do.

A volume of ours that a venue's own other route does not bear out holds the posts that add volumes up
(``open_gaps``, read by selfcheck.held), until that same route answers and the two agree (31 Dec 2026: the hold
was gone the next day because the route did not answer, and the owner read "Nothing for you to do").

    python crosscheck.py --published /var/www/canton-venues/venues/published.json
    python crosscheck.py --published ... --dry-run      # print, send nothing
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import tgapi

log = logging.getLogger("crosscheck")

GAP = 0.15             # venue API read directly, same figure: a gap over 15% is a fault on our side or theirs
SECOND_GAP = 0.10      # the same venue's volume by another route of its own (``second_figures``)
LLAMA_GAP = 0.35       # DefiLlama, its own windows and prices: only a gross gap counts
STALE_CARDS_S = 2 * 3600  # no card republished for two hours: the collector or the guard is stuck
STALE_WEEKLY_S = 2 * 86400  # a weekly card whose period ended over two days ago: its timer is stuck

GECKO = "https://api.coingecko.com/api/v3/simple/price"
TEMPLE = "https://api.templedigitalgroup.com/api/exchange/settled_volume"
TEMPLE_LIST = "https://api.templedigitalgroup.com/api/exchange/tickers"  # every market, with its 24h volume
TEMPLE_TAPE = "https://api.templedigitalgroup.com/api/exchange/historical_trades"
TEMPLE_DOLLARS = ("USDC", "USDCX")  # counted at $1
CANTEX = "https://api.cantex.io/v1/public/volume"
POOLPARTY = "https://api-mainnet.cantonwallet.com/canton/pool-party/public/v1"
ONESWAP = "https://api.oneswap.cc/swapv2/api/rt/pools"
CARDIV = "https://api.cardiv.xyz/api/v1/tickers"
CANTEX_TICKERS = "https://api.cantex.io/v1/public/coingecko/tickers"
KORA = "https://spot.api.prod.kora.so/public/v1"
KORA_DOLLARS = ("USDC", "USDCX", "TRUSD")
EDEL = "https://mainnet.edel-api.xyz/v2/spot"
TRADECRAFT = "https://api.tradecraft.fi/v1"
CANBORSA = "https://app.canborsa.com/api/v1/perpetuals/tickers"
SUPANOVA = "https://launch-api.supanova.app/api/v1/pools"
ROCKY_PERP = "https://api.rocky.exchange/fapi/v1/ticker/24hr"
EKIDEN = "https://api.ekiden.fi/api/v1/market/tickers"  # V1, and V2 beside it (its docs, Configuration)
EKIDEN_V2 = "https://api.dev.ekiden.fi/api/v1/market/tickers"
LLAMA_DEXS = "https://api.llama.fi/overview/dexs/Canton"
LLAMA_PROTOCOLS = "https://api.llama.fi/protocols"
# our venue slug -> DefiLlama protocol name (overview/dexs/Canton and /protocols, read 2026-10-07)
LLAMA_NAMES = {"temple": "Temple", "cantex": "Cantex", "rocky": "Rocky Exchange Spot", "pool-party": "Pool Party"}
# DefiLlama TVL is comparable to our pool liquidity only where the protocol is CC pools and nothing
# else: Cantex. Pool Party's DefiLlama TVL also counts its non-CC pools; Temple's is not on a card.
LLAMA_TVL = ("cantex",)
# Venues DefiLlama undercounts: its figure is a floor, so only a card BELOW it is a fault. Rocky: on
# 4-7 Nov 2026 it read $1, $1.4K, $371 and $5 a day against our ~$220K from Rocky's own candles (and
# $36 on 10 Nov), and each of those mornings the owner was told the figures disagree
LLAMA_FLOOR = ("rocky",)

Get = Callable[[str, dict | None], object]


RETRY_WAIT_S = (2, 5)  # after a failed try: two more tries, this long apart


def http_get(url: str, params: dict | None = None, sleep: Callable[[float], None] = time.sleep,
             timeout: float = 30, waits: tuple = RETRY_WAIT_S) -> object:
    """GET JSON, trying again after a server error or a dropped connection.

    Temple answers 502 to the first ask for a window it has not served lately and 200 a second later
    (seen 2026-10-14 on 6 Oct): without a retry its weekly check failed every day.
    """
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "canton-venues-crosscheck/1"})
    for wait in (*waits, None):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as exc:
            # a server error or a rate limit (CoinGecko's 429 cost three checks and a message) is asked
            # again; any other client error is final
            if (exc.code < 500 and exc.code != 429) or wait is None:
                raise
        except (urllib.error.URLError, TimeoutError):
            if wait is None:
                raise
        sleep(wait)


# === outside figures =======================================================
# Each returns {(slug, figure): (value, source)}; a source that fails leaves its figures out.

def temple_listed(get: Get) -> dict[str, tuple[float, float]]:
    """Every market on Temple's public tickers: its 24h volume in its quote token and its last price."""
    raw = get(TEMPLE_LIST, None)
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"no markets listed: {str(raw)[:80]}")
    return {f"{x['base_currency']}/{x['target_currency']}": (float(x.get("target_volume") or 0),
                                                             float(x.get("last_price") or 0)) for x in raw}


def temple_tape(get: Get, symbol: str, a: int, b: int, limit: int = 5000, cursor: str | None = None) -> tuple[list[dict], dict]:
    """One page of Temple's own list of settled trades in a market between two times, the newest first: the trades,
    and the answer itself (``has_more``, ``next_cursor``)."""
    fmt, (base, _, quote) = "%Y-%m-%dT%H:%M:%SZ", symbol.partition("/")
    raw = get(TEMPLE_TAPE, {"settled_only": "true", "start_time": datetime.fromtimestamp(a, UTC).strftime(fmt),
                            "end_time": datetime.fromtimestamp(b, UTC).strftime(fmt), "ticker_id": f"{base}_{quote}", "limit": limit,
                            **({"cursor": cursor} if cursor else {})})
    return [x for side in ("buy", "sell") for x in raw.get(side) or []], raw


def temple_beyond(get: Get, t: int, report: dict) -> dict[str, tuple[float, int]]:
    """The markets Temple's settled-volume ``report`` of the UTC day from ``t`` leaves out, each with that
    day's dollars and trades, added up from Temple's own list of settled trades (5,000 a page). The report
    holds the markets quoted in a dollar only: cSOL/SBC, open since 8 Dec 2026, traded $0.9M on 24 Dec and is
    in none. A quote token is worth its last trade of the day on Temple's own dollar market."""
    held = {x.get("symbol") for x in report.get("markets") or []}
    day = (t + 1, t + 86400)

    def worth(quote: str) -> float:
        for dollar in ("USDC", "USDCx"):
            got, _ = temple_tape(get, f"{quote}/{dollar}", *day, limit=1)
            if got:
                return float(got[0]["price"])
        raise ValueError(f"no dollar price of {quote} that day")
    out = {}
    for symbol in sorted(set(temple_listed(get)) - held):
        quote = symbol.partition("/")[2]
        total, n, cursor = 0.0, 0, None
        while True:
            rows, raw = temple_tape(get, symbol, *day, cursor=cursor)
            total, n = total + sum(float(x["target_volume"]) for x in rows), n + len(rows)
            if not raw.get("has_more"):
                break
            if not rows or raw.get("next_cursor") in (None, cursor):  # more, and no way to it: not the whole day
                raise ValueError(f"{symbol}: its trades end before the day does")
            cursor = raw["next_cursor"]
        if n:
            out[symbol] = (total * (1.0 if quote.upper() in TEMPLE_DOLLARS else worth(quote)), n)
    return out


def _cc_usd(get: Get) -> float:
    return float(get(GECKO, {"ids": "canton-network", "vs_currencies": "usd"})["canton-network"]["usd"])


DOLLARS = ("USDCX", "USDC.B")  # counted at $1 here; every other token through the venue's own pools


def pools_usd(pools: list[tuple[str, float, str, float]], cc: float) -> float:
    """A venue's liquidity from its own API: every pool, CC-paired or not, as (token, reserve, token,
    reserve) with CC named "CC". As on the card: a CC pool is twice its CC side at ``cc``; a pool of
    two other tokens counts both sides when both are priced, twice the priced side when one is, nothing
    when neither is (USDCx and USDC.B at $1, any other token at its price in the venue's deepest pool
    against a token already priced, working outwards from CC and the dollars). The card has counted pools without CC since 2026-10-14 (d578bdf): checked
    against CC pools alone, it read OneSwap +33% and Pool Party +62% on 2026-10-15."""
    price: dict[str, float] = {"CC": cc} | {d: 1.0 for d in DOLLARS}
    # In rounds, nearest to CC first: a token is priced by its deepest pool against tokens priced in
    # an earlier round, then prices its own neighbours in the next. One round only (before 2026-11-28)
    # left OneSwap's tf-usdt unpriced (its priced neighbour is HECTO), and with it $136K of pools.
    while True:
        known = dict(price)
        depth: dict[str, float] = {}
        for a, ra, b, rb in pools:
            for tok, rt, other, ro in ((a, ra, b, rb), (b, rb, a, ra)):
                if tok in known or other not in known or rt <= 0 or ro <= 0:
                    continue
                usd = ro * known[other]
                if usd > depth.get(tok, 0):  # the deepest such pool sets the price
                    price[tok], depth[tok] = usd / rt, usd
        if len(price) == len(known):
            break
    total = 0.0
    for a, ra, b, rb in pools:
        if "CC" in (a, b):
            total += 2 * (ra if a == "CC" else rb) * cc
            continue
        sides = [r * price[t] for t, r in ((a, ra), (b, rb)) if t in price]
        total += sum(sides) if len(sides) == 2 else 2 * sides[0] if sides else 0.0
    return total


def venue_figures(get: Get, now: datetime) -> dict:
    out: dict = {}

    def attempt(name: str, fn) -> None:
        try:
            out.update(fn())
        except Exception as exc:  # noqa: BLE001 - one source failing must not stop the rest
            log.warning("%s: %s", name, type(exc).__name__)
            out[("_failed", name)] = (None, name)

    try:
        cc = _cc_usd(get)
    except Exception as exc:  # noqa: BLE001
        log.warning("coingecko: %s", type(exc).__name__)
        cc = None

    def temple():
        raw = get(TEMPLE, {"start_time": (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                           "end_time": now.strftime("%Y-%m-%dT%H:%M:%SZ")})
        listed = temple_listed(get)  # its report leaves out the markets in another token than a dollar
        held = {x.get("symbol") for x in raw.get("markets") or []}
        rest = 0.0
        for s, (v, _) in listed.items():
            q = s.partition("/")[2]
            if v and s not in held:
                rest += v * (1.0 if q.upper() in TEMPLE_DOLLARS else
                             (listed.get(f"{q}/USDC") or listed.get(f"{q}/USDCx") or (0, 0.0))[1])
        return {("temple", "spot_volume"): (float(raw["total_volume_usd"]) + rest,
                                            "Temple settled_volume and tickers")}

    def cantex():
        vol = float(get(CANTEX, None)["data"]["volume_cc"])
        return {("cantex", "spot_volume"): (vol * cc, "Cantex /volume at CoinGecko CC")}

    def poolparty():
        vol = get(f"{POOLPARTY}/volume", {"period": "24h"})
        cc_vol = sum(float((p.get("volume") or {}).get("Amulet", 0)) for p in (vol.get("perPool") or {}).values())
        tvl = get(f"{POOLPARTY}/tvl", None)
        pools = []
        for r in (tvl.get("pools") or {}).values():
            if len(r) == 2:  # {"Amulet": reserve, "USDCx": reserve}: Pool Party names CC "Amulet"
                (a, ra), (b, rb) = ((("CC" if t == "Amulet" else t.upper()), float(x)) for t, x in r.items())
                pools.append((a, ra, b, rb))
        src = "Pool Party API at CoinGecko CC"
        return {("pool-party", "spot_volume"): (cc_vol * cc, src), ("pool-party", "tvl"): (pools_usd(pools, cc), src)}

    def oneswap():
        pools = []
        for p in get(ONESWAP, None):
            if not p.get("swapsEnabled", True) or not p.get("visible", True):
                continue
            acct = p.get("accounting") or {}
            sides = []
            for side, res in (("assetX", "reserveX"), ("assetY", "reserveY")):
                a = p[side]
                if a.get("id") == "Amulet" and not str(a.get("admin", "")).startswith("DSO::"):
                    break  # an "Amulet" from another issuer is not CC: the card leaves such a pool out
                sides += ["CC" if a.get("id") == "Amulet" else str(a.get("symbol") or a.get("id")).upper(),
                          float(acct.get(res, p[res]))]
            else:
                pools.append(tuple(sides))
        return {("oneswap", "tvl"): (pools_usd(pools, cc), "OneSwap pools at CoinGecko CC")}

    def oneswap_volume():
        usd = [((get(f"{ONESWAP[:-1]}/{p['id']}/ticker", None) or {}).get("volume24h") or {}).get("usd")
               for p in get(ONESWAP, None) if p.get("swapsEnabled", True) and p.get("visible", True)]
        return {("oneswap", "spot_volume"): (sum(float(x) for x in usd if x is not None), "OneSwap pool tickers")}

    def rocky():
        vol = sum(float(t.get("quoteVolume") or 0) for t in get(ROCKY_PERP, None))
        return {("rocky", "perp_volume"): (vol, "Rocky /fapi ticker")}

    def ekiden():
        vol = sum(float(t.get("turnover_24h") or 0) for url in (EKIDEN, EKIDEN_V2) for t in get(url, None)["list"])
        return {("ekiden", "perp_volume"): (vol, "Ekiden tickers, V1 and V2")}

    def supanova():
        on = [p for p in get(SUPANOVA, None)["pools"] if not p.get("paused") and not p.get("halted")]
        return {("supanova", "spot_volume"): (cc * sum(float(p["volume24hCc"]) for p in on), "Supanova pools at CoinGecko CC"),
                ("supanova", "tvl"): (2 * cc * sum(float(p["reserveCc"]) for p in on), "Supanova pools at CoinGecko CC")}

    def cardiv():
        rows = {t["pair"]: t for t in get(CARDIV, None)["data"]}
        # its quote tokens at its own last prices, from Canton Coin
        usd = {"CC": cc, "USDXLR": cc / float(rows["CC/USDXLR"]["lastPrice"])}
        usd["cETH"] = float(rows["cETH/USDXLR"]["lastPrice"]) * usd["USDXLR"]
        return {("cardiv", "spot_volume"): (sum(float(t["quoteVolume24h"] or 0) * usd[p.partition("/")[2]] for p, t in rows.items()),
                                            "Cardiv tickers at its own last prices")}

    def canborsa():
        vol = sum(float(t.get("volume24hUsd") or 0) for t in get(CANBORSA, None))
        return {("canborsa", "perp_volume"): (vol, "Canborsa's tickers")}

    attempt("temple", temple)
    attempt("canborsa", canborsa)
    attempt("rocky", rocky)
    attempt("ekiden", ekiden)
    attempt("oneswap", oneswap_volume)
    if cc:
        attempt("cantex", cantex)
        attempt("poolparty", poolparty)
        attempt("oneswap", oneswap)
        attempt("supanova", supanova)
        attempt("cardiv", cardiv)
    else:
        for name in ("cantex", "poolparty", "oneswap", "supanova", "cardiv"):
            out[("_failed", name)] = (None, f"{name} (no CoinGecko CC price)")
    return out


def _day(candles: list[tuple], now: float) -> float:
    """What hourly candles (open time, base volume, close) traded in the last 24 hours, in the quote token: the hour the
    window starts in counts for its part of it."""
    since = now - 86400
    return sum(v * c * min(1.0, max(0.0, (t + 3600 - since) / 3600)) for t, v, c in candles)


# Each reads one venue's second route: (24h volume in dollars by market, where it is from). ``only``: these markets alone,
# which costs a request a market instead of one for each the venue lists. Cantex's is by pool too, but it is where the
# site has its pools' volumes from: it is a second route for the venue's total and no other.

def _kora_second(get: Get, now: datetime, cc: Callable[[], float], only) -> tuple[dict[str, float], str]:
    out = {}
    for mk in get(f"{KORA}/markets", None)["markets"]:
        if str(mk["quote"]).upper() not in KORA_DOLLARS or only and mk["symbol"] not in only:
            continue
        got = get(f"{KORA}/exchange/candlesticks/{mk['symbol']}", {
            "interval": "1h", "startTime": (now - timedelta(hours=26)).strftime("%Y-%m-%dT%H:%M:%SZ")})["candles"]
        out[mk["symbol"]] = _day([(datetime.fromisoformat(c["openTime"]).timestamp(), float(c["v"]), float(c["c"]))
                                  for c in got], now.timestamp())
    return out, "Kora's own hourly candles"


def _edel_second(get: Get, now: datetime, cc: Callable[[], float], only) -> tuple[dict[str, float], str]:
    return {mk["symbol"]: _day([(int(c[0]) / 1000, float(c[5]), float(c[4])) for c in get(
        f"{EDEL}/markets/{urllib.parse.quote(mk['symbol'], safe='')}/candles", {"timeframe": "1h"})], now.timestamp())
        for mk in get(f"{EDEL}/markets", None) if not only or mk["symbol"] in only}, "Edel's own hourly candles"


def _cantex_second(get: Get, now: datetime, cc: Callable[[], float], only) -> tuple[dict[str, float], str]:
    out: dict[str, float] = {}
    for x in get(CANTEX_TICKERS, None):
        if "CC" in (x["target_currency"], x["base_currency"]):
            k = f"{x['base_currency']}/{x['target_currency']}"
            out[k] = out.get(k, 0.0) + float(x["target_volume"] if x["target_currency"] == "CC" else x["base_volume"])
    usd = cc()
    return {k: v * usd for k, v in out.items()}, "Cantex's tickers"


def _tradecraft_second(get: Get, now: datetime, cc: Callable[[], float], only) -> tuple[dict[str, float], str]:
    q = lambda s: urllib.parse.quote(s, safe="")  # noqa: E731
    out = {p["lp_token_name"]: sum(float(x["volume_usd"] or 0) for x in get(
        f"{TRADECRAFT}/volume_history/{q(p['token1'])}/{q(p['token2'])}", {"window": "day"})["history"])
        for p in get(f"{TRADECRAFT}/pools", None)["pools"] if not only or p["lp_token_name"] in only}
    out |= {x["ammId"]: float((x.get("volumeUsd") or {}).get("1d") or 0) for x in get(f"{TRADECRAFT}/v7/volume", None)}
    return out, "Tradecraft's own five-minute history"


def _temple_second(get: Get, now: datetime, cc: Callable[[], float], only) -> tuple[dict[str, float], str]:
    listed = temple_listed(get)
    return {s: (v or 0) * (1.0 if (q := s.partition("/")[2]).upper() in TEMPLE_DOLLARS else
                           (listed.get(f"{q}/USDC") or listed.get(f"{q}/USDCx") or (0, 0.0))[1] or 0)
            for s, (v, _) in listed.items()}, "Temple's public tickers"


SECOND_ROUTES = {"kora": _kora_second, "edel": _edel_second, "cantex": _cantex_second, "tradecraft": _tradecraft_second,
                 "temple": _temple_second}


def second_volume(slug: str, get: Get, now: datetime, cc_usd: float | None = None, only=()) -> tuple[dict[str, float], str]:
    """One venue's 24h volume by market from its second route, and where it is from: what the collector asks at the
    reading that raises a doubt (guards.py), and ``second_figures`` once a day. ``cc_usd``: Canton Coin's price, else CoinGecko's."""
    return SECOND_ROUTES[slug](get, now, (lambda: cc_usd) if cc_usd else (lambda: _cc_usd(get)), set(only))


def second_figures(get: Get, now: datetime, published: dict) -> dict:
    """Each venue's 24h volume by another route of its own than the one the site reads (30 Dec 2026). The same route
    asked twice agrees with itself whatever it says: a counter that changes units, or leaves out markets, is only seen
    beside something it was not made from. Kora's and Edel's hourly candles, Cantex's tickers beside its volume route,
    Tradecraft's five-minute history beside its daily figure, Temple's tickers beside its settled volume. Read together
    on 30 Dec they were within 0.2% of each other. OneSwap, Supanova, Cardiv, Ekiden and Canborsa have no such
    route that we found."""
    out: dict = {}
    shown = {s for s, v in (published.get("venues") or {}).items()
             if ((v or {}).get("figures") or {}).get("spot_volume") is not None}
    more = {"cantex": " at CoinGecko CC", "tradecraft": ", its V7 pools by their daily figure"}
    for slug in SECOND_ROUTES:
        if slug not in shown:
            continue
        try:
            by, source = second_volume(slug, get, now)
            out[(slug, "spot_volume")] = (sum(by.values()), source + more.get(slug, ""))
        except Exception as exc:  # noqa: BLE001 - one venue failing must not stop the rest
            log.warning("%s, second route: %s", slug, type(exc).__name__)
            out[("_failed", f"{slug} second")] = (None, f"{slug} (its second volume route)")
    return out


def llama_figures(get: Get) -> dict:
    out: dict = {}
    try:
        dex = {p["name"]: p.get("total24h") for p in get(LLAMA_DEXS, {"excludeTotalDataChart": "true",
                                                                    "excludeTotalDataChartBreakdown": "true"})
               .get("protocols", [])}
        for slug, name in LLAMA_NAMES.items():
            if dex.get(name):
                out[(slug, "spot_volume")] = (float(dex[name]), "DefiLlama Canton DEX volume")
    except Exception as exc:  # noqa: BLE001
        log.warning("defillama dexs: %s", type(exc).__name__)
        out[("_failed", "defillama dexs")] = (None, "defillama dexs")
    try:
        tvl = {p["name"]: (p.get("chainTvls") or {}).get("Canton") for p in get(LLAMA_PROTOCOLS, None)}
        for slug in LLAMA_TVL:
            if tvl.get(LLAMA_NAMES[slug]):
                out[(slug, "tvl")] = (float(tvl[LLAMA_NAMES[slug]]), "DefiLlama Canton TVL")
    except Exception as exc:  # noqa: BLE001
        log.warning("defillama protocols: %s", type(exc).__name__)
        out[("_failed", "defillama protocols")] = (None, "defillama protocols")
    return out


def recorded_beyond(record: dict | None, days: list[int]) -> float | None:
    """The volume ledger's dollars over ``days`` on Temple's markets quoted in another token than a dollar; None
    without the ledger, or with a day it has no markets for."""
    rows = {d["t"]: d.get("markets_usd") for v in (record or {}).get("venues") or [] if v["slug"] == "temple" for d in v["days"]}
    if not days or not all(rows.get(t) for t in days):
        return None
    return sum(float(v) for t in days for s, v in rows[t].items() if s.partition("/")[2].upper() not in TEMPLE_DOLLARS)


def weekly_figures(get: Get, weekly: dict, record: dict | None = None) -> dict:
    """The weekly card's per-venue sums, fetched again: {("weekly", "volume:<slug>"): (value, source)}. ``record``:
    the volume ledger, for its markets that Temple's settled volume leaves out ("volume:temple:beyond")."""
    out: dict = {}
    days = [t for t, _ in weekly.get("by_day") or []]
    counted = {v["slug"]: v for v in weekly.get("venues") or []}
    if not days:
        return out
    try:
        raw = get(LLAMA_DEXS, {"excludeTotalDataChart": "true"})
        by_day = {int(t): by for t, by in raw.get("totalDataChartBreakdown") or [] if isinstance(by, dict)}
        for slug, name in LLAMA_NAMES.items():
            if slug not in counted:
                continue
            vals = [(by_day.get(t) or {}).get(name) for t in days]
            if all(vals):  # a day DefiLlama no longer has is not checked, never summed as 0
                out[("weekly", f"volume:{slug}")] = (float(sum(vals)), "DefiLlama daily, same days")
    except Exception as exc:  # noqa: BLE001
        log.warning("defillama weekly: %s", type(exc).__name__)
        out[("_failed", "defillama weekly")] = (None, "defillama weekly")
    if "temple" in counted:
        try:
            # one call a day (Temple answers "time window must not exceed 24 hours"), each the window
            # DefiLlama's Temple adapter asks for: day start + 1 s to day end
            fmt = "%Y-%m-%dT%H:%M:%SZ"
            total = beyond = 0.0
            for t in days:
                raw = get(TEMPLE, {"start_time": datetime.fromtimestamp(t + 1, UTC).strftime(fmt),
                                   "end_time": datetime.fromtimestamp(t + 86400, UTC).strftime(fmt)})
                total += float(raw["total_volume_usd"])
                beyond += sum(v for v, _ in temple_beyond(get, t, raw).values())
            out[("weekly", "volume:temple:own")] = (total + beyond, "Temple settled_volume and trade list, same days")
            if beyond or recorded_beyond(record, days):
                out[("weekly", "volume:temple:beyond")] = (beyond, "Temple's trade list, the markets not quoted in a dollar, same days")
        except Exception as exc:  # noqa: BLE001
            log.warning("temple weekly: %s", type(exc).__name__)
            out[("_failed", "temple weekly")] = (None, "temple weekly")
    return out


def weekly_published(weekly: dict, record: dict | None = None) -> dict:
    """weekly.json, and the ledger's figure ``weekly_figures`` checks, in the shape ``compare`` reads (published.json's)."""
    figs = {}
    for v in weekly.get("venues") or []:
        figs[f"volume:{v['slug']}"] = v["total_usd"]
        if v["slug"] == "temple":
            figs["volume:temple:own"] = v["total_usd"]
            figs["volume:temple:beyond"] = recorded_beyond(record, [t for t, _ in weekly.get("by_day") or []])
    return {"venues": {"weekly": {"t": weekly.get("t"), "figures": figs}}}


# === compare ===============================================================

def compare(published: dict, theirs: dict, limit: float, zeros: bool = False) -> list[dict]:
    """Every figure both sides have, with its gap; ``over`` when the gap is past ``limit``. ``zeros``: a zero
    of theirs is a figure too (a venue's own API read directly), so ours above it is a gap; an aggregator's
    zero is one it could not read."""
    rows = []
    venues = published.get("venues") or {}
    for (slug, fig), (value, source) in sorted(theirs.items()):
        if slug == "_failed":
            continue
        ours = ((venues.get(slug) or {}).get("figures") or {}).get(fig)
        if ours is None or not value and not (zeros and ours):
            continue
        gap = ours / value - 1 if value else 1.0  # against nothing: all of ours is the gap
        rows.append({"venue": slug, "figure": fig, "ours": ours, "theirs": value, "source": source,
                     "gap": gap, "limit": limit, "over": abs(gap) > limit})
    return rows


def _usd(v: float) -> str:
    a = abs(v)
    return (f"${v / 1e6:.2f}M" if a >= 1e6 else f"${v / 1e3:.1f}K" if a >= 1e3 else f"${v:.0f}")


def _id(name: str) -> str:
    """A card slug or a source name as the collector's venue id ("pool-party", "poolparty (no ...)")."""
    return name.split(" ")[0].replace("-", "")


# The posts that wait while a gap stands: the channel's (channel.weekly_post) and the X cards that ask selfcheck.held
# (xfigures._held), by the names the owner sees (xauto.NAME)
HOLDS = ("the Monday post in the channel, and on X the cards that add volumes up (Week by asset, Question of the week and "
         "its answer, Month by month, New on Canton)")


def _holds(row: dict) -> bool:
    """Whether a gap in this figure touches a post: spot volumes against the venue's own routes. No post adds up perps, and
    DefiLlama counts by its own rules."""
    return "DefiLlama" not in row["source"] and (row["figure"] == "spot_volume" or row["figure"].startswith("volume:"))


def open_gaps(state: dict, rows: list[dict], now: int, down: frozenset[str] = frozenset()) -> tuple[list[dict], list[dict]]:
    """(the gaps that stand, those settled by this run). A gap is one figure against one route. It opens on a comparison over
    the limit, its venue read (cf5d976: the old card of a venue that is out opens none), and ends only when the same route
    is compared again and the two agree: a route that is silent, or a figure of ours not shown today, settles nothing."""
    was = state.get("disagree") or {}
    held = was.get("open")
    if held is None:  # kept before 31 Dec 2026 as sentences alone: any own route of that figure settles it
        held = [{"venue": f.split(" ")[0], "figure": f.split(" ")[1].rstrip(":"), "source": None, "since": was.get("t", now), "said": f}
                for f in was.get("figures") or () if " " in f and _holds({"figure": f.split(" ")[1].rstrip(":"), "source": ""})]
    key = lambda x: (x["venue"], x["figure"], x["source"])  # noqa: E731
    by = {key(g): g for g in held}
    settled = []
    for r in rows:
        if not _holds(r):
            continue
        old = by.get(key(r)) or by.get((r["venue"], r["figure"], None))
        if not r["over"]:
            if old:
                settled.append({**r, "since": old["since"]})
                del by[key(old)]
        elif old or _id(r["venue"]) not in down:
            if old:
                del by[key(old)]
            by[key(r)] = {"venue": r["venue"], "figure": r["figure"], "source": r["source"], "since": old["since"] if old else now, "t": now,
                          "said": f"{r['venue']} {r['figure']}: {_usd(r['ours'])}, {r['source']} {_usd(r['theirs'])}"}
    return sorted(by.values(), key=lambda g: g["since"]), settled


def run(published: dict, get: Get = http_get, now: datetime | None = None,
        weekly: dict | None = None, down: frozenset[str] = frozenset(),
        state: dict | None = None, record: dict | None = None) -> tuple[str | None, list[dict]]:
    """The message to send (None when all is fine) and every comparison made. ``weekly`` is
    weekly.json: {} when the file is missing, None to skip the weekly check. ``record``: volume.json, for the
    weekly check of Temple's markets that its settled volume leaves out. ``down``: venue ids the
    collector reports as not read (the watchdog tells those). ``state``: {"failed": sources told as
    not answering, "disagree": the gaps that hold posts}, updated here; without it every silent source is told on every run."""
    now = now or datetime.now(UTC)
    direct, llama = venue_figures(get, now), llama_figures(get)
    second = second_figures(get, now, published)
    own = compare(published, direct, GAP, zeros=True) + compare(published, second, SECOND_GAP, zeros=True)
    agreed = {(r["venue"], r["figure"]) for r in own if not r["over"]}
    outside = compare(published, llama, LLAMA_GAP)
    for r in outside:  # the venue's own API confirmed the card: DefiLlama's window is not our fault
        if r["over"] and (r["venue"], r["figure"]) in agreed:
            r["over"], r["outranked"] = False, True
    rows = own + outside
    wk = weekly_figures(get, weekly, record) if weekly else {}
    if wk:  # the card's days come from the venues' own records first: DefiLlama gets its looser limit
        pub, beyond = weekly_published(weekly, record), {k: v for k, v in wk.items() if k[1] == "volume:temple:beyond"}
        rows += compare(pub, {k: v for k, v in wk.items() if "DefiLlama" not in v[1] and k not in beyond}, GAP)
        rows += compare(pub, beyond, SECOND_GAP, zeros=True)
        rows += compare(pub, {k: v for k, v in wk.items() if "DefiLlama" in v[1]}, LLAMA_GAP)
    for r in rows:
        if (r["over"] and r["gap"] > 0 and "DefiLlama" in r["source"]
                and (r["venue"] in LLAMA_FLOOR or r["figure"].rpartition(":")[2] in LLAMA_FLOOR)):
            r["over"], r["floor"] = False, True
    failed = sorted({src for (k, _), (_, src) in {**direct, **second, **llama, **wk}.items() if k == "_failed"})
    lines = []
    if weekly is not None and not weekly.get("end"):
        lines.append("No weekly card published (api/v1/weekly.json is missing).")
    elif weekly is not None and now.timestamp() - weekly["end"] > STALE_WEEKLY_S:
        lines.append(f"Weekly card not regenerated: its week ended {(now.timestamp() - weekly['end']) / 86400:.1f} days ago.")
    ts = {slug: v.get("t", 0) for slug, v in (published.get("venues") or {}).items()}
    if not ts:
        lines.append("No card figures published at all (venues/published.json is empty).")
    # venue by venue: one card held for days used to pass while any other card was fresh (max, not min)
    for slug, t in sorted(ts.items()):
        if now.timestamp() - t > STALE_CARDS_S and _id(slug) not in down:
            lines.append(f"{html.escape(slug)} card not republished for {(now.timestamp() - t) / 3600:.1f} h.")
    for r in rows:
        if r["over"] and _id(r["venue"]) not in down:  # its card is held at the day it was last read
            lines.append(f"{html.escape(r['venue'])} {r['figure']}: card {_usd(r['ours'])}, "
                         f"{html.escape(r['source'])} {_usd(r['theirs'])} ({r['gap'] * 100:+.0f}%, "
                         f"limit {r['limit'] * 100:.0f}%)")
    standing, settled = open_gaps(state, rows, int(now.timestamp()), down) if state is not None else ([], [])
    told = {(r["venue"], r["figure"], r["source"]) for r in rows if r["over"] and _id(r["venue"]) not in down}
    for g in standing:  # one not told above: its route is silent, our figure is not shown, or its venue is out
        if (g["venue"], g["figure"], g["source"]) not in told:
            lines.append(f"{html.escape(g['said'])}: that was {_date(g.get('t') or g['since'])}, and no comparison since has found "
                         "the two to agree.")
    if state is not None:  # these hold the posts that add volumes up (selfcheck.held)
        state["disagree"] = {"t": int(now.timestamp()), "figures": [g["said"] for g in standing], "open": standing}
    failed = [f for f in failed if _id(f) not in down]
    # a source that did not answer is told even when nothing disagrees (a silent cross-check is not a
    # pass), but once: not again on each run it stays silent
    new = failed if state is None else [f for f in failed if f not in state.get("failed", [])]
    if state is not None:
        state["failed"] = failed
    if not lines and not new and not settled:
        return None, rows
    head = "figures disagree" if lines else "figures agree again" if settled else "sources did not answer"
    parts = list(lines)
    if standing:
        parts.append(f"On hold while this stands: {HOLDS}. Each is skipped on its day. They come back by themselves once this check, "
                     "daily at 07:00 UTC, gets an answer from that same route and the two agree.")
    for r in settled:
        parts.append(f"Settled: {html.escape(r['venue'])} {r['figure']}, ours {_usd(r['ours'])}, {html.escape(r['source'])} "
                     f"{_usd(r['theirs'])}. It was open since {_date(r['since'])}"
                     + ("." if standing else ", and the posts that waited for it go out on their days again."))
    if new:
        parts.append("Not checked (source did not answer): " + html.escape(", ".join(new)))
    if lines:
        parts.append("A card may show a wrong or old figure. What to do: open a Canton session so it gets looked at.")
    else:
        parts.append("Nothing for you to do" + (": told once, not repeated while it stays silent; it is on the next Canton session's "
                                                "start report." if new else "."))
    return f"<b>cantonvenues.com cross-check: {head}</b>\n" + "\n".join(parts), rows


def _date(t: float) -> str:
    d = datetime.fromtimestamp(t, UTC)
    return f"{d.day} {d:%b}"


def send(text: str) -> bool:
    """One message from the site's bot to the owner's chat; False when not configured or it fails."""
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("CONTACT_CHAT_ID")
    if not (token and chat):
        log.warning("telegram: TELEGRAM_BOT_TOKEN or CONTACT_CHAT_ID not set; message not sent")
        return False
    try:  # over IPv4: the server's IPv6 route to Telegram stalls (tgapi)
        return tgapi.call(token, "sendMessage", {"chat_id": chat, "text": text, "parse_mode": "HTML",
                                                 "disable_web_page_preview": "true"}, timeout=15) == 200
    except Exception as exc:  # noqa: BLE001
        log.warning("telegram: %s", type(exc).__name__)
        return False


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--published", type=Path, required=True, help="venues/published.json from the collector")
    ap.add_argument("--weekly", type=Path, help="api/v1/weekly.json from weekly.py: check the weekly card too")
    ap.add_argument("--summary", type=Path, help="api/v1/summary.json: venues it reports as not read are left out")
    ap.add_argument("--state", type=Path, help="which silent sources were already told, kept between runs")
    ap.add_argument("--dry-run", action="store_true", help="print the comparison, send nothing")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    def read(path: Path | None) -> dict:
        try:
            return json.loads(path.read_text()) if path else {}
        except (OSError, ValueError):
            return {}
    published, summary, state = read(args.published), read(args.summary), read(args.state)
    down = frozenset(_id(v) for k in ("down_since", "optional_down") for v in (summary.get(k) or {}))
    weekly, record = None, read(args.weekly and args.weekly.with_name("volume.json"))
    if args.weekly:
        try:
            weekly = json.loads(args.weekly.read_text())
        except (OSError, ValueError):
            weekly = {}
    text, rows = run(published, weekly=weekly, down=down, state=state if args.state else None, record=record)
    for r in rows:
        log.info("%-10s %-12s ours %12s  %-34s %12s  %+6.1f%%%s", r["venue"], r["figure"], _usd(r["ours"]),
                 r["source"], _usd(r["theirs"]), r["gap"] * 100,
                 "  OVER" if r["over"] else "  over, the venue's own API agrees" if r.get("outranked")
                 else "  above DefiLlama, which undercounts this venue" if r.get("floor") else "")
    if text is None:
        log.info("all %d figures within limits; nothing sent", len(rows))
    elif args.dry_run:
        print(text)
        return
    elif not send(text):  # not delivered: the next run tells it; what holds the posts is kept all the same
        state["failed"] = read(args.state).get("failed", [])
    if args.state and not args.dry_run:
        tmp = args.state.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(args.state)


if __name__ == "__main__":
    main()
