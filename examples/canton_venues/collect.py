"""Canton Venues collector: one loop that writes the public JSON API.

Sources, all public, no keys:
  Cantex      /v1/public REST + websocket candles   (CantexPublicData)
  Tradecraft  /v1 REST                               (TradecraftAdapter)
  Rocky       spot and perp order books              (RockyAdapter)
  Kora        spot order books and their taker fees  (KoraAdapter)
  Edel        spot order books and their taker fees  (EdelAdapter)
  Ekiden      MainNet perpetuals                     (EkidenAdapter)
  OneSwap     pool reserves                          (OneSwapPublicData)
  Pool Party  pool reserves and volume               (PoolPartyPublicData)
  Supanova    pool reserves and volume               (SupanovaPublicData)
  Cardiv      24h volume alone                       (CardivPublicData)
  Temple      settled volume per market, no key      (TempleAdapter)
  Canborsa    perp tickers: price, funding, 24h volume, open interest (CanborsaPublicData)
  DefiLlama   Canton chain TVL, and DEX volume as an internal cross-check
  CoinGecko   outside prices for the premium board (gold and silver: Ekiden's spot index)

Every tick (default 300 s) prices both venues from reserves; every third tick
also refreshes candles, per-pool volumes and DefiLlama. Output goes to
``<out>/api/v1/*.json``, written atomically, which the page and anyone else
reads, plus a static page per venue under ``<out>/venues/`` (venue_pages.py).

    python collect.py --out /var/www/canton-venues --interval 300
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import dataclasses
import json
import logging
import math
import os
import statistics
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import alerts as al
import channel
import crosscheck
import xauto
import xpost
import exec_history
import exit_cost
import feed_watch
import gaps
import guards
import httpx
import listings
import market_archive
import model as m
import repairs
import selfcheck
import supply
import temple_routes
import venue_history
import venue_pages
import volume_ledger
from model import CC, VenuePool
from publish_guard import PublishGuard

from cantonvenues import (
    BookLevel,
    CanborsaPublicData,
    CantexPublicData,
    CardivPublicData,
    EdelAdapter,
    EkidenAdapter,
    Instrument,
    KoraAdapter,
    OneSwapPublicData,
    PoolPartyPublicData,
    RockyAdapter,
    SupanovaPublicData,
    TempleAdapter,
    TradecraftAdapter,
)
from cantonvenues.venues.ekiden import MAINNET_V2_BASE_URL as EKIDEN_V2_URL

log = logging.getLogger("venues")

USDCX = "USDCX"
USDCX_GECKO = "xreserve-bridged-usdc-canton"
USDC_GECKO = "usd-coin"
SLOW_EVERY = 3
# read every tick; one that does not answer is left out of that tick, the rest is published
CORE = ("cantex", "tradecraft")
# a core venue unread this long is an outage the rest goes on without: alerts, the channel's and X's posts of
# the day, new pools, the paper desk and the execution record wait this long, then run on the venues read.
# On 13 Dec 2026 Tradecraft stopped answering at 19:13 UTC and every venue's alerts stopped with it for 16
# hours. Once it is back from such an outage the alerts wait as long again: the prices of an hour before were
# made without it, and the step would read as a move (founder, 14 Dec 2026)
OUTAGE_S = 3600
# while Cantex does not answer, its last 24h volume and tickers stand in for this long
CX_STATS_MAX_AGE_S = 3600
# a slow cache past its limit is dropped, not shown as current (summary.json ``sources`` keeps each
# one's last good read for the watchdog): CoinGecko's last answer stands in for a failed request this
# long; Tradecraft's and Temple's 24h volumes and the candles an hour; DefiLlama six hours
GECKO_MAX_AGE_S = 600
VOLUME_MAX_AGE_S = 3600
LLAMA_MAX_AGE_S = 6 * 3600
# Temple's row reads "down" once its keyless settled volume has not been read for this long
TEMPLE_MAX_AGE_S = 45 * 60
# each token's total supply is read from its registry this often (supply.py)
SUPPLY_EVERY_S = 3600
# what tokens.json says its supply figures are (each token's ``supply``, ``issued_usd``, ``turnover_24h``)
SUPPLY_SOURCE = ("supply: the total its issuer's registry publishes (CIP-56 token metadata, read hourly through "
                 "Digital Asset's Utilities registry), dated by the registry (supply_as_of); issued_usd: that "
                 "supply at our price; turnover_24h: volume_24h_usd over issued_usd, only where the supply is dated "
                 "within two days and the volume is known. Order books' volume is each venue's own figure.")
# Cantex's network fee per pair from the quote check (quotecheck.py, hourly) stands this long
PAIR_FEE_MAX_AGE_S = 3 * 3600
# A time limit on each venue's whole read (``_within``). Every venue is awaited in turn and httpx's 30 s
# applies per request only, so one slow venue held the whole tick: Temple reads every market's whole
# book, two tries each, and 10 slow markets would have put ~10 minutes into each tick. A tick took 29 s
# on average and 66 s at most for everything on 30 Nov 2026. A read past its limit is that venue's
# failed read: left out of the tick exactly as when it errors. Reads stay one after another (rate
# limits, and Ekiden's metal index must come before Canborsa).
READ_S = 30
CORE_READ_S = 45  # Cantex and Tradecraft: several requests each, and a timeout takes a core venue out
TEMPLE_READ_S = 45
TEMPLE_WAIT_S = 2.0  # before a Temple book refused for too many requests is asked again
SLOW_PART_S = 60  # each part of the slow refresh (Cantex's candles alone may wait 40 s on the socket)
TICK_WARN_S = 240  # a tick this long is logged as a warning: the next one is due at 300 s
# A feed whose own as-of time is older than this is frozen and read as a failed read: on 30 Nov 2026
# both of Pool Party's routes answered "asOf": "2026-11-02T06:26:05.327Z", every pool's volume empty,
# and the site showed it priced, $0.00 traded, its four-week-old reserves listed as live liquidity
FEED_MAX_AGE_S = 2 * 3600
# An order book stamped by its venue more than this long ago is a frozen book, left out as a failed one
# is. Rocky's, Kora's and Temple's stamps were the time of the answer on 30 Nov 2026 (Rocky's and Kora's
# checked live on a busy and an idle market; Temple's 4 Oct fixture is 1 s after its newest order)
BOOK_MAX_AGE_S = 600
HISTORY_KEEP_S = 8 * 24 * 3600
# Cantex's hourly candles give a token's 24h/7d change and chart only where its Cantex pool holds at least
# this share of the token's depth within 1% (``_token_row``); on 7 Dec 2026 every token was either at 1.1%
# or under, or at 40% or over
CANDLES_MIN_SHARE = 0.25
DESK_KEEP = 400
LLAMA = "https://api.llama.fi"
GECKO = "https://api.coingecko.com/api/v3/simple/price"
GECKO_MARKETS = "https://api.coingecko.com/api/v3/coins/markets"
# Token logos (``_logo``). Cantex names a CoinGecko id for the tokens it lists, but gives every dollar token
# Tether's and some an id CoinGecko does not have: the token's own id here, read on CoinGecko 30 Dec 2026
LOGO_ID = {"USDC": "usd-coin", "SBC": "stable-coin-2", "TRUSD": "tori-trusd", "STRUSD": "tori-staked-trusd",
           "USDM1": "usdm1", "HANDL": "handl-pay", "HECTO": "hecto", "CSOL": "onrails-bridged-sol-canton"}
# not on CoinGecko (or under another issuer's token): site/logo-*.png. The stock tokens and NEOPRIME as Edel's
# API gives them, BETH and CHYPE as Temple shows them, MOD and aSOL as Rocky does, Trakx's and Excellar's own marks
LOGO_FILE = {**{k.upper(): k for k in ("aaple", "amzne", "ante", "crcle", "glde", "google", "metae", "msfte", "mue", "nvdae",
                                       "qqqe", "spcxe", "spye", "tslae", "ttwoe", "neoprime", "beth", "chype", "mod",
                                       "asol", "usdxlr")},
             **dict.fromkeys(("TRKXAI", "TRKXRWA", "TRKXDEFI", "TRKXBLOCK"), "trakx")}
# Cantex gives these another token's id (Tether's, eXAU's); that logo would say they ARE it, so they get none
NO_LOGO = {"USX", "ONE", "CXAU"}
# What a perp tracks outside Canton, for its basis. CoinGecko ids; gold and silver are their spot
# price instead (``METALS``), not a token's.
PERP_SPOT = {"BTC": "bitcoin", "ETH": "ethereum", "CC": "canton-network", "HYPE": "hyperliquid"}
# Spot gold and silver: Ekiden's index for its XAU and XAG perps, read with its tickers every tick
# (model.REFERENCES "spot:XAU"). Taken only while the spot market trades (model.metals_open), and
# not once it has stood still this long in market hours: an index that stops is not spot.
METALS = ("XAU", "XAG")
METAL_STILL_MAX_S = 900
# Each step in how a published series is computed, recorded once in history.json "steps" with the
# time of the first tick computed the new way, so a chart or a weekly median can tell the step from
# a market move. "premium": the step changes these keys' premium readings.
STEPS = [
    {"id": "cc-price-depth-weighted", "keys": ["CC"], "premium": True,
     "what": "CC price weighted by depth across every CC/USDCx market, Temple's order book included; "
             "until then the pools' mid weighted by CC reserve. Every price converted through CC moves with it."},
    {"id": "metals-against-spot", "keys": ["EXAU", "EXAG"], "premium": True,
     "what": "eXAU and eXAG measured against gold and silver spot while the spot market trades; until "
             "then against PAXG and KAG, tokens with their own premium."},
    {"id": "stock-tokens-no-reference", "keys": ["SPYE", "QQQE"], "premium": True,
     "what": "SPYe and QQQe no longer measured against SPYx and QQQx, tokens with their own premium."},
    # From 16:10 to the next deploy on 2026-10-14, pool tokens were valued at the market CC price, so
    # every stablecoin read the pools' CC gap to Temple (-54 bp then) as a peg gap: those samples of every
    # token but CC are dropped (``_mark_steps``), so no chart or weekly post takes them as readings.
    {"id": "pool-tokens-in-venue", "keys": [], "premium": False, "drops_since": "cc-price-depth-weighted",
     "what": "A token in a pool is valued through its own venue's CC/USDCx pool (what it fetches in USDCx "
             "there), not at the market CC price; samples of every token but CC since the CC step are dropped."},
    {"id": "book-over-supply", "keys": ["CBTC"], "premium": True,
     "what": "An order book side that shows more of a token than its own registry says exists no longer "
             "counts as depth: Rocky's CBTC book (about 237 BTC offered, 40.8 CBTC in existence) stopped "
             "weighing in CBTC's price, depth and exit cost; its price still counts in every comparison."},
    {"id": "kora-cc-book", "keys": ["CC"], "premium": True,
     "what": "Kora's CC/USDCx order book joins the CC price by its depth, as Temple's does (about 1% of "
             "Temple's depth when added); its USDCx books join every dollar comparison."},
    {"id": "edel-books", "keys": ["CC", "NVDAE", "SPYE", "QQQE", "SPCXE", "EDELX"], "premium": True,
     "what": "Edel's USDCx order books join each token's price by their depth and every dollar "
             "comparison, as Kora's do; its CC/USDCx book joins the CC price once it quotes (empty on both "
             "sides when added)."},
    {"id": "rocky-cc-book", "keys": ["CC"], "premium": True,
     "what": "Rocky's CC-USDCX order book joins the CC price by its depth and every CC/USDCx comparison, as "
             "Temple's and Kora's do (15 levels a side, about $1.8K a side, when added)."},
    # ``drops_keys``: the keys' samples from before the step are dropped (``_mark_steps``), so no chart,
    # 24h change or hourly move alert reads the step as a market move
    {"id": "pools-without-cc", "keys": ["CBNB", "TF-USDT"], "premium": True, "drops_keys": True,
     "what": "A token's pools of two other tokens join its price, depth, reserves, venues and volume, each "
             "pool weighed by the thinner leg of its path; cBNB's price moved from three CC pools holding "
             "$1.4K to Tradecraft's cBNB/USDXLR pool holding $51K."},
    # ``drops_after``: the keys' samples from that time to the step are dropped, the older ones stay
    {"id": "no-market-no-sample", "keys": ["CBNB"], "premium": False, "drops_after": 1797189222,
     "what": "A token none of whose markets holds $1K (pools of $1K, or an order book) gets no price sample and "
             "no 24h or 7d change: with Tradecraft not answering from 13 Dec 2026, 19:13 UTC, cBNB was priced by "
             "two pools holding $1.4K and read +36.7%; its samples from then to this step are dropped."},
    {"id": "tradecraft-v7", "keys": ["CETH", "HANDL", "MOD", "RIZE", "USDM1", "USDXLR"], "premium": True,
     "what": "Tradecraft's V7 pools (concentrated liquidity) join each token's price, depth, reserves and routes, "
             "weighed as its V4 pools are by what trades within 1% of the price; computed both ways on the same minute "
             "USDM1 read 1.7% lower with them, USDXLR 1.3%, RIZE 1.0%, cETH 0.3%, HANDL 0.2% higher."},
    {"id": "cxau-from-v7", "keys": ["CXAU"], "premium": False, "drops_keys": True,
     "what": "cXAU priced by Tradecraft's SOLx/cXAU V7 pool ($203K) instead of pools holding $32: from $4,707 to "
             "$3,728, with gold at $3,614; its samples from before are dropped, so no chart reads it as a move."},
    # 29 Dec 2026: the last USDCx book was read at 13:18 UTC; until this step's time CC and Temple's tokens
    # were priced by the other venues alone. Real markets, so those samples stay.
    {"id": "temple-usdc-books", "keys": ["CC", "CBTC", "BETH", "CHYPE", "CSOL", "EXAU", "EXAG", "SBC"], "premium": True,
     "what": "Temple moved its books from USDCx to USDC on 29 Dec 2026, about 13:20 UTC. They count again from this "
             "step, USDC valued as USDCx while the two trade within 1% of each other; between the two, prices came from the "
             "other venues without Temple's books."},
    {"id": "kora-trusd-books", "keys": ["CBTC", "EXAU"], "premium": True,
     "what": "Kora's books in trUSD, its gold and CBTC markets since 16 Dec 2026, join each token's price, depth, volume "
             "and every dollar comparison: trUSD at the price of Kora's own trUSD/USDCx book, and a trade against USDCx "
             "as two orders, one on each book. Until this step they were in Kora's volume alone."},
    {"id": "temple-every-quote", "keys": ["CBTC", "CSOL"], "premium": True,
     "what": "Temple's books quoted in another token than USDC join each token's price, depth, volume and every dollar "
             "comparison: cSOL/SBC, open since 8 Dec 2026, and CBTC/eXAU, each valued at Temple's own USDC book of the "
             "token it is quoted in, and a trade against USDC as two orders. Until this step they were in no figure here."},
]
# Alerts our own method made, taken out of the site's feed (founder 2026-10-15): (time, key). Between the
# CC price step and the per-venue valuation fix on 14.10, pool tokens were valued at the market CC price
# and three stablecoins read off their peg by the pools' gap to Temple's book; none reached the channel.
WITHDRAWN_ALERTS = {(1791994233, "peg:USDM1:above"), (1791995181, "peg:FRXUSD.B:above"),
                    (1791995181, "peg:USDXLR:above")}
MIN_MARKET_USD = m.MIN_MARKET_USD  # a pool under it is no market for a new route (the $1K floor)
# A pool whose reserves have not moved for STILL_POOL_S has not traded (any swap moves them); once its
# price is also STILL_POOL_GAP or more off the market, it is marked "not trading" and left out of every
# price, comparison, route, spread and alert, still listed with its reserves. 2026-10-15: CC fell 12.5%
# overnight and Tradecraft's CC/USDCx pool (4.36M CC) stood still at +6.75%, so the site showed it as
# the best place to sell CC, a $434 spread and a channel post, with nothing saying nobody traded there.
STILL_POOL_S = 2 * 3600
STILL_POOL_GAP = Decimal("0.01")
# why a CC pool is read but not quoted (lp.json unpriced_pools)
UNNAMED = "token not named by any venue we price"
SECOND_POOL = "a second pool for the same token"
# Temple's quote tokens that are dollars: USDCx until 29 Dec 2026, USDC (issued on Canton by Circle) since
TEMPLE_DOLLARS = (USDCX, "USDC")
# a venue's second route, asked when its volume is in doubt: one request at most this long, all of them this long
SECOND_GET_S = 10
SECOND_ROUTE_S = 40
TEMPLE_REPORT_ONLY = "settled-volume report alone"  # its row's ``volume_scope`` while its full market list is unread
TEMPLE_CLOSED = "Symbol not supported"  # what Temple answers for the book of a market it lists and has closed
# Rocky quote asset (upper-cased; the venue mixes cases) -> our token key
ROCKY_QUOTES = {"USDCX": USDCX, "USDC.B": "USDC.B"}
# Rocky quote tokens that are dollars with no USDCx market on Rocky to turn them into USDCx (USDM1: five
# books on 7 Dec 2026, the only Rocky books of cSOL and MOD). Such a book is the token's market on Rocky,
# priced and deep at $1 a unit, while its own price sits within ``PEGGED_BOOK_GAP`` of the token's price
# elsewhere; it is never a route, so best execution and the exit table do not see it (founder, 7 Dec 2026)
ROCKY_PEGGED = {"USDM1"}
PEGGED_BOOK_GAP = Decimal("0.01")
# Kora's own 24h volume (its tickers' ``volumeUsd``) counts in its row, its tokens' volume, CC's volume and
# every total, as Temple's own figure does (founder, 2026-11-23): each venue's volume is what it reports.
# Its prints on 2026-11-23 were small and fast (median $15 to $117 a trade, eXAU-USDCx about one a
# second). Off, the figure is read every tick but counted nowhere; prices, books and fees are compared either way.
KORA_VOLUME_PUBLISHED = True
# Edel's own 24h volume (its tickers' ``quoteVolume``, in USDCx) counts the same way (founder, 15 Dec
# 2026: add it; its figure is its own, as Kora's is). Its prints on 12-15 Dec 2026 were small ($0.1 to $50)
# and came in bursts.
EDEL_VOLUME_PUBLISHED = True
# Order-book venues with a public API read by one reader (``_clob_spot``): their USDCx books are compared as
# Temple's are, their CC/USDCx book joins the CC price, each book takes the taker fee its market states.
CLOB = ("kora", "edel")
# the reserve venues that give each pool's own 24h volume, and the source it is dated by in summary.json
POOL_VOLUME = {"oneswap": "oneswap_volume", "supanova": "supanova_volume"}
# venues whose row carries each market's 24h volume, kept once a day for the split by market (``_market_readings``)
MARKET_ROWS = (*CLOB, "cardiv")
# The tokens their books are quoted in that we read, in the order they are read: USDCx; USDC, which counts
# as USDCx while the two trade within 1% of each other; trUSD, worth what the venue's own trUSD book says
# (``_clob_read``). Kora moved gold and CBTC to trUSD on 16 Dec 2026: most of what it trades.
CLOB_QUOTES = (USDCX, "USDC", *m.OWN_DOLLARS)
CLOB_NOT_OPEN = "ENGINE_UNAVAILABLE"  # Kora's answer for a market it lists and has not opened (cSOL-trUSD, 29 Dec 2026)


def _volume_published(venue: str) -> bool:
    """Whether a public order book's own 24h volume counts (read at call time: tests switch it)."""
    return {"kora": KORA_VOLUME_PUBLISHED, "edel": EDEL_VOLUME_PUBLISHED}.get(venue, False)


def _market_sides(symbol: str) -> tuple[str, str]:
    """A book's base and quote from its market name, whichever way the venue writes it: Kora's
    ``CC-USDCx``, Edel's ``CC/USDCx``."""
    a, _, b = symbol.replace("/", "-").partition("-")
    return a, b
# Canborsa's USDCx markets of the assets with an outside spot price for the basis (``PERP_SPOT``, gold
# and silver against Ekiden's spot index): always a row, traded or not. It lists about 95 assets against
# four dollar tokens; any other market is a row while it trades or holds open interest (since 21 Dec 2026).
CANBORSA_PERPS = {"cc/usdcx": "CC", "btc/usdcx": "BTC", "eth/usdcx": "ETH", "hype/usdcx": "HYPE",
                  "gold/usdcx": "XAU", "silver/usdcx": "XAG"}
# Canborsa's base on its other markets, named as the other perp venues name it; the rest are its own
# ticker upper-cased (NVDA, SP500, BRENT)
CANBORSA_BASE = {"gold": "XAU", "silver": "XAG"}
CANBORSA_QUOTE = {"usdcx": "USDCx", "usdt": "USDT", "usdc": "USDC", "usdg": "USDG"}
# its market categories in the perps row's words: CC's markets are "canton" there
CANBORSA_CATEGORY = {"canton": "crypto"}

# Every Canton trading venue we know of and what we read from it (research 2026-10-03,
# canton/docs/2026-10-03-venue-coverage-research.md in the private workspace). Volumes are
# filled in live; "llama" names the DefiLlama protocol a volume comes from.
VENUES = [
    {"id": "temple", "name": "Temple", "kind": "Spot order book", "status": "volume",
     "llama": "Temple", "note": "Settled volume per market from Temple's public API. Its prices and books are read with our account key."},
    {"id": "cantex", "name": "Cantex", "kind": "Spot AMM", "status": "priced",
     "note": "Reserves, volume and candles from the public API."},
    {"id": "tradecraft", "name": "Tradecraft", "kind": "Spot AMM", "status": "priced",
     # ``volume_scope`` stands on its row only while its V7 pools' volume is unread (``_venues``)
     "note": "Reserves and per-pool volume from the public API, V4 and V7 pools."},
    {"id": "rocky", "name": "Rocky", "kind": "Spot order book", "status": "priced",
     "note": "Order books and 24h tickers from the public API."},
    {"id": "rocky_perp", "name": "Rocky perps", "kind": "Perpetuals", "status": "priced",
     "note": "Order books and 24h tickers from the public API."},
    {"id": "kora", "name": "Kora", "kind": "Spot order book", "status": "priced",
     "note": "Order books, each market's taker fee and 24h volume per market from the public API."},
    {"id": "edel", "name": "Edel", "kind": "Spot order book", "status": "priced",
     "note": "Order books, each market's taker fee and 24h volume per market from the public API."},
    {"id": "cardiv", "name": "Cardiv", "kind": "Spot order book", "status": "volume",
     "note": "24h volume per market from the public API, as Cardiv reports it. Its order books are not read: they are in "
             "no price, depth or comparison here."},
    {"id": "ekiden", "name": "Ekiden", "kind": "Perpetuals", "status": "priced",
     "note": "Tickers, mark, index and funding of both its MainNet versions, V1 and V2, from their public APIs. "
             "Volume as Ekiden reports it."},
    {"id": "poolparty", "name": "Pool Party", "kind": "Spot AMM", "status": "priced",
     "note": "Reserves and volume from the public API. CC pairs priced; fee (0.30%) from CCTools. Its team is retiring "
             "its pools and refunding their providers (its Canton Wallet app, read 30 Dec 2026)."},
    {"id": "oneswap", "name": "OneSwap", "kind": "Spot AMM", "status": "priced",
     "note": "Reserves and each pool's 24h volume from the public API, the volume as OneSwap reports it."},
    {"id": "supanova", "name": "Supanova", "kind": "Spot AMM", "status": "priced",
     "note": "Its Canton Coin pools of tokens issued elsewhere: reserves and 24h volume from the public API, the volume "
             "as Supanova reports it. The coins launched on it are not in it: what they traded is said beside the volume total."},
    # read through its web app's public routes since 2026-10-28 (no documented API yet; one is on its Q4
    # roadmap); before that "waiting"
    {"id": "canborsa", "name": "Canborsa", "kind": "Perpetuals", "status": "priced",
     "note": "Perp prices, funding, 24h volume and open interest from its open API, no key; "
             "its own 30-day volume too."},
    {"id": "silvana", "name": "Silvana", "kind": "Private order book", "status": "closed",
     "note": "Its list of markets is public, without prices or volume; its order book is private and needs an account."},
    # trading on Canton with no public market data yet (venue_pages.COMING): in the same list as the rest, so
    # the home page, the venues page and llms.txt count one set of venues (they said 12, 13 and 9 on 1 Dec 2026)
    {"id": "tradefast", "name": "Trade.Fast", "kind": "Spot AMM and RFQ", "status": "closed",
     "note": "Beta; no public market data yet, and not open to users in the US or the EEA."},
    {"id": "swapmonster", "name": "Swap.Monster", "kind": "RFQ", "status": "closed",
     "note": "Quotes only to a signed-in trader; no public market data yet."},
    {"id": "kairo", "name": "Kairo", "kind": "RFQ", "status": "closed",
     "note": "Open to traders with a Loop or AskarDEX wallet. Quotes go only to a signed-in trader who holds the "
             "tokens; the price it publishes is a Chainlink reference, not a quote."},
    {"id": "ibex", "name": "Ibex", "kind": "Perpetuals", "status": "testnet", "note": "Testnet, with a MainNet whitelist open."},
    {"id": "titan", "name": "Titan", "kind": "Perpetuals", "status": "testnet",
     "note": "Testnet and a MainNet waitlist."},
]


LIVE_ROWS = ("priced", "volume")  # a row read every tick: "down" when its venue did not answer


def _finite(x, where: list):
    """``x`` with every NaN or infinite float replaced by None; ``where`` collects their paths."""
    if isinstance(x, float) and not math.isfinite(x):
        where.append(x)
        return None
    if isinstance(x, Decimal):
        return _finite(float(x), where)
    if isinstance(x, dict):
        return {k: _finite(v, where) for k, v in x.items()}
    if isinstance(x, list | tuple):
        return [_finite(v, where) for v in x]
    return x


# Bots poll the API every few minutes without a name, and no other channel reaches them, so the files
# they read carry one line for whoever runs them. A new field,
# last in the file: nothing that reads the existing fields changes. Running records that the collector
# reads back (desk, history, venue_history) and the dated reports are left alone.
BOT_NOTICE = ("Running a bot on this API? Updates every minute, push alerts and the archive since 27 October are in "
              "Pro: https://cantonvenues.com/pricing/. Register free for 14 days' notice before a breaking change: "
              "https://cantonvenues.com/build/#register. This API stays open and key-free.")
NOTICE_FILES = frozenset({"summary.json", "tokens.json", "execution.json", "premium.json", "scan.json", "pools.json",
                          "lp.json", "exit.json", "venues.json", "perps.json", "alerts.json", "spreads.json",
                          "quotecheck.json"})


def _with_notice(path: Path, data):
    """``data`` with the bot notice added when ``path`` is one of the API files bots read."""
    if (path.name in NOTICE_FILES and path.parent.name == "v1" and path.parent.parent.name == "api"
            and isinstance(data, dict)):
        return {**{k: v for k, v in data.items() if k != "notice"}, "notice": BOT_NOTICE}
    return data


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _with_notice(path, data)
    tmp = path.with_suffix(".tmp")
    # A NaN or infinite number is written as null, with a warning: the file stays valid JSON and the
    # tick goes on. Until 2026-10-15 it failed the write, so one "NaN" in any venue's field (13 of 17
    # tried) stopped every tick; the adapters now refuse such a value at the row, this is the last net.
    bad: list = []
    clean = _finite(data, bad)
    if bad:
        log.warning("%s: %d non-finite number(s) written as null", path.name, len(bad))
    tmp.write_text(json.dumps(clean, separators=(",", ":"), default=float, allow_nan=False))
    os.replace(tmp, path)


class EkidenVersions:
    """Ekiden runs two exchanges on MainNet, both listed as Production in its docs: V1 (single-collateral) and
    V2 (multi-collateral), each with its own markets, positions and volume. We read V1 alone until 30 Dec 2026,
    by when all of its trading was on V2, and showed it as $0. One that does not answer leaves the other read."""

    def __init__(self) -> None:
        self.versions = {"V2": EkidenAdapter(base_url=EKIDEN_V2_URL), "V1": EkidenAdapter()}
        self.up: set[str] = set()

    async def ready(self, version: str) -> EkidenAdapter:
        if version not in self.up:
            await self.versions[version].connect()
            self.up.add(version)
        return self.versions[version]

    def lost(self, version: str) -> None:
        self.up.discard(version)  # asked who it is again before its next read

    async def connect(self) -> None:
        got = await asyncio.gather(*map(self.ready, self.versions), return_exceptions=True)
        if not self.up:
            raise next(x for x in got if isinstance(x, BaseException))

    async def close(self) -> None:
        self.up.clear()
        for a in self.versions.values():
            await a.close()


async def _within(coro, budget: float, what: str):
    """``coro`` with a time limit: past ``budget`` seconds it is cancelled and a ``TimeoutError`` naming
    ``what`` is raised, which each caller handles as that read's failure (``READ_S``)."""
    try:
        return await asyncio.wait_for(coro, budget)
    except TimeoutError as exc:
        raise TimeoutError(f"{what}: no answer within {budget:g} s") from exc


def _num(x) -> Decimal | None:
    """A venue's number (string or number), or None when it is missing, null or not a number."""
    try:
        d = Decimal(str(x)) if x is not None and x != "" else None
    except ArithmeticError:
        return None
    return d if d is not None and d.is_finite() else None


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def r(x, n=6):
    return None if x is None else round(float(x), n)


def _book_of(p):
    """The order book a venue's quote trades the token on (a ``Hop``), or None for a pool."""
    if isinstance(p, m.Route):
        return p.book()
    return m.pool_hop(p) if isinstance(p, m.CCBook) else None


def book_only(books: dict, ob: dict) -> list[str]:
    """Tokens priced by order books alone: no CC pool on any venue (Temple's BETH from 19 Oct 2026)."""
    return sorted(k for k, vs in ob.items() if vs and k not in books and k != CC)


def _label(sym: str, books: dict, ob: dict) -> str:
    """A token's name as its venue writes it: its first pool's, else the base of its first book."""
    if books.get(sym):
        return next(iter(books[sym].values())).token
    return next(iter(ob[sym].values()))["symbol"].replace("-", "/").partition("/")[0]  # Rocky writes CBTC-USDCX


def _tc_swap(st):
    """A Tradecraft pool of two tokens, priced the venue's way (half its fee on each leg)."""
    from cantonvenues.venues.tradecraft import swap_output

    def swap(a_to_b: bool, amount: Decimal) -> Decimal:
        rin, rout = (st.reserve_a, st.reserve_b) if a_to_b else (st.reserve_b, st.reserve_a)
        return swap_output(rin, rout, amount, st.total_fee)
    return swap


def _side_empty(book) -> str:
    """What a book with no mid lacks, as gaps.py says it."""
    return "empty" if book.best_bid is None and book.best_ask is None else "no bids" if book.best_bid is None else "no offers"


def _over_books(bs: list[dict]) -> dict:
    """A token's quote on one venue over every book of it there: the price weighted by depth, the depths
    added up, the deepest book named and, of several, all of them (``markets``)."""
    top = max(bs, key=lambda b: b["depth_usd"])
    return {**top, "price_usd": r(m.weighted_usd([(b["price_usd"], b["depth_usd"]) for b in bs]) or top["price_usd"], 8),
            "depth_usd": r(sum(b["depth_usd"] for b in bs), 2), "books": len(bs),
            "markets": [b["symbol"] for b in sorted(bs, key=lambda b: -b["depth_usd"])]}


def _book_name(held: dict, b) -> str:
    """The name a book is listed under among ``held`` ({name: (book, quote)}): its market, or its venue
    and market when another venue's book already holds that name."""
    taken = held.get(b.symbol)
    return b.symbol if taken is None or taken[0].venue == b.venue else f"{b.venue}:{b.symbol}"


def _tc_pool_name(st) -> str:
    """A Tradecraft pool's name as lp.json writes it: "CC/<token>" for a CC pool, "A/B" in the venue's own
    order for a pool of two other tokens."""
    a, b = st.token_a, st.token_b
    if m.key(b) == CC and m.key(a) != CC:
        a, b = b, a
    return f"{a}/{b}"


def _second_get(url: str, params: dict | None, timeout: float) -> object:
    """One GET of a venue's second route, asked once: the next tick asks again."""
    return crosscheck.http_get(url, params, timeout=timeout, waits=())


def _cx_market(t: dict) -> tuple[str, str | None]:
    """A Cantex ticker's pool, "CC/CBTC", and its field with the volume in Canton Coin (None: a pool without CC)."""
    base, target = m.key(t["base_currency"]), m.key(t["target_currency"])
    if target == CC:
        return f"CC/{t['base_currency']}", "target_volume"
    return (f"CC/{t['target_currency']}", "base_volume") if base == CC else (f"{t['base_currency']}/{t['target_currency']}", None)


def _perp_market(p: dict) -> str:
    """A perps row's market by its venue's name for it, with the exchange's version where it runs two (Ekiden)."""
    return " ".join(filter(None, (p.get("version"), p["symbol"])))


def _volume_column(venue: str) -> tuple[str | None, str]:
    """Where our hourly record (venue_history.json) keeps this venue's volume: (its page's slug, the column)."""
    page = next((v for v in venue_pages.VENUES if venue in v["rows"]), None)
    kind = next((v["kind"] for v in VENUES if v["id"] == venue), None)
    return page and page["slug"], "perp_volume" if kind == "Perpetuals" else "spot_volume"


def _v7_pool_name(amm_id: str) -> str:
    """A V7 pool's name as lp.json writes it, from the venue's id: "TC A/B #<id> CL7" -> "A/B V7"."""
    return f"{amm_id.removeprefix('TC ').partition(' #')[0]}{venue_history.V7_TAG}"


def _market_readings(venues: dict | None, lp_doc: dict | None) -> dict[str, dict[str, float]]:
    """Each venue's own 24-hour volume per market this tick, where it is read and was not kept before
    (30 Nov 2026): Kora's and Edel's per market (venues.json ``markets_24h_usd``, a total is their sum) and
    Cantex's, OneSwap's and Supanova's per pool (lp.json ``volume_24h_usd``). venue_history.record_market_readings keeps the first
    reading after midnight UTC for the day that closed."""
    out: dict[str, dict[str, float]] = {}
    for row in (venues or {}).get("venues") or []:
        if row.get("id") in MARKET_ROWS and row.get("status") in ("priced", "volume") and row.get("markets_24h_usd"):
            out[row["id"]] = dict(row["markets_24h_usd"])
    cx = {p["pair"]: p["volume_24h_usd"] for p in (lp_doc or {}).get("pools") or []
          if p.get("venue") == "cantex" and p.get("volume_24h_usd") is not None}
    if cx:
        out["cantex"] = cx
    # its pools without CC too: most of its volume, and the total is the sum of them all
    for v in POOL_VOLUME:
        one = {p["pair"]: p["volume_24h_usd"] for part in ("pools", "other_pools") for p in (lp_doc or {}).get(part) or []
               if p.get("venue") == v and p.get("volume_24h_usd") is not None}
        if one:
            out[v] = one
    return out


def _cc_books_json(collector, cc_books: dict) -> dict:
    """Every venue's CC/USDCx book for pools.json, each under its market name (``_book_name``)."""
    held: dict = {}
    for b in cc_books.values():
        held[_book_name(held, b)] = (b, m.quote_key(b.symbol))
    return {name: collector._book_json(b, q) for name, (b, q) in held.items()}


def _trip_pools(route: dict) -> set:
    """The markets a scanner round trip trades on: (venue, market) pairs from its fingerprint, or its
    two venues' pools of the token for a pool-to-pool trip priced in CC."""
    if route.get("fp"):
        return {tuple(part.split(":")[:2]) for part in route["fp"].split("|")}
    return {(route["buy_on"], route["token"]), (route["sell_on"], route["token"])}


def _gecko_usd(gecko: dict, gid: str, now: int) -> float | None:
    """A CoinGecko price, or None when it is missing or CoinGecko last updated it more than
    ``model.REFERENCE_MAX_AGE_S`` ago (KAG's stood still for up to 2 h 40 min in October)."""
    row = gecko.get(gid) or {}
    t, usd = row.get("last_updated_at"), row.get("usd")
    # a 0 or a non-number is no price (a 0 read as "unit mismatch, excluded" before 2026-10-14)
    if not isinstance(usd, int | float) or not math.isfinite(usd) or usd <= 0 or t is None \
            or now - t > m.REFERENCE_MAX_AGE_S:
        return None
    return usd


class Collector:
    usdc_par = True  # USDC trades within 1% of USDCx: Temple's books in it count as USDCx (m.COUNTS_AS)
    usdc_usd: Decimal | None = None  # USDC in dollars at CoinGecko, this tick

    def __init__(self, out: Path, state: Path | None = None) -> None:
        self.out = out
        # records kept off the web root: the hourly best-execution history (exec_history.py)
        self.state = state or out.with_name(out.name + "-state")
        self.api = out / "api" / "v1"
        self.cantex = CantexPublicData()
        self.tradecraft = TradecraftAdapter()
        # order-book venues: optional, each fails alone and reconnects on a later tick
        self.optional = {"rocky": RockyAdapter(), "rocky_perp": RockyAdapter("perp"), "kora": KoraAdapter(),
                         "edel": EdelAdapter(), "ekiden": EkidenVersions(), "oneswap": OneSwapPublicData(),
                         "poolparty": PoolPartyPublicData(), "supanova": SupanovaPublicData(), "temple": TempleAdapter(),
                         "canborsa": CanborsaPublicData(), "cardiv": CardivPublicData()}
        self.live: set[str] = set()
        self.cc_inst = None  # CC's instrument, from Cantex's pools; kept while Cantex is down
        self.cx_stats: dict = {}  # Cantex's last 24h volume and tickers, with the time they were read
        self.cc_usd_last = Decimal(0)
        self.marketless: set[str] = set()  # tokens with no market left this tick (``_marketless``)
        self.temple_priced = False
        self.halted: dict[str, int] = {}  # order-book venues whose every market is halted, and since when
        self.rocky_books: dict[str, float] = {}  # each Rocky spot book's 24h turnover in dollars, this tick
        # per reserve venue that gives each pool's own 24h volume (``POOL_VOLUME``), this tick: pool id -> dollars,
        # the names of the pools it gives none for, and the ids of its CC pools
        self.rp_volume: dict[str, dict[str, float]] = {v: {} for v in POOL_VOLUME}
        self.rp_missing: dict[str, list[str]] = {v: [] for v in POOL_VOLUME}
        self.counted: dict[str, dict] = {}  # what is counted for a venue whose volume is in doubt (``_judge_volumes``)
        self.rp_names: dict[str, dict[str, str]] = {v: {} for v in POOL_VOLUME}  # their pool ids by name
        self.rp_cc: dict[str, set[str]] = {v: set() for v in POOL_VOLUME}
        self.ekiden_unread: list[str] = []  # Ekiden's versions not read this tick while the other was
        self.canborsa_30d: float | None = None  # Canborsa's own 30-day perp volume, every market, this tick
        self.metal_spot: dict[str, Decimal] = {}  # gold and silver spot this tick (METALS), when usable
        self.metal_seen: dict[str, tuple[Decimal, int]] = {}  # each index's last value and since when
        # each outside source's last good read (unix time), for summary.json and the watchdog; carried
        # over from the last summary, so a source broken by a deploy ages and is told (it was empty
        # after every restart, and a source absent from it was never a trouble)
        last_summary = load_json(out / "api" / "v1" / "summary.json", {})
        self.sources: dict[str, int] = {
            k: v for k, v in (last_summary.get("sources") or {}).items()
            if isinstance(v, int) and k != "llama"}
        # core venue -> unix time of the first failed read in a row; empty when both answered. Carried over
        # from the last summary: a deploy during an outage started it again, and the watchdog, which tells a
        # core venue out only after 30 min, would have sent "whole again" while it was still out
        self.down: dict[str, int] = {
            k: v for k, v in (last_summary.get("down_since") or {}).items() if k in CORE and isinstance(v, int)}
        # core venue -> {"since", "back"}: its outage, kept until ``OUTAGE_S`` after it is back (``_core_up``)
        self.core_out: dict[str, dict] = load_json(
            self.state / "core_out.json", {v: {"since": t} for v, t in self.down.items()})
        # each optional venue left out at the last summary, since when: carried over the same way, so a
        # restart does not make it "back" (Pool Party, unread since 28 Oct 11:22 UTC, counted from each
        # deploy on 30 Oct and the watchdog told "whole again" while it was still out)
        self.down_before: dict[str, int] = {
            k: v for k, v in (last_summary.get("optional_down") or {}).items() if isinstance(v, int)}
        # when Temple's books were last read before this start: said while they are not (``_gaps``)
        self.temple_book_before = (last_summary.get("sources") or {}).get("temple_book")
        self.fail_times: list[int] = []  # ticks that failed, for summary.json failed_ticks_1h
        self.last_error: dict | None = None  # the last failed tick's error and time
        self.temple_cc_book = False  # Temple's CC/USDCx book read this tick (it weighs most in the CC price)
        self.vol_seen: dict[str, dict] = {"tc": {}, "tc7": {}, "pp": {}, **{v: {} for v in POOL_VOLUME}}  # per-pool 24h volume, last good read and when
        self.started = int(time.time())
        self.usdcx_last = Decimal(1)  # CoinGecko's last good USDCx price
        self.temple_error: str | None = None  # why Temple's keyed books were not read, when they were not
        self.temple_read: set[str] = set()  # Temple's markets whose book was read this tick
        self.book_only: list[str] = []  # tokens priced by order books alone this tick
        self.pool_only: list[str] = []  # tokens priced by Tradecraft's V7 pools alone this tick
        # each venue's own CC price this tick, from its CC/USDCx market (``_venue_usd``)
        self.cc_at: dict[str, Decimal] = {}
        # pools read this tick that pair two tokens other than CC, with their reserves (lp.json
        # other_pools) and, where both tokens are named, as a market for the routes inside the venue
        self.other_pools: list[dict] = []
        # Tradecraft's V7 pools read this tick (``ConcentratedPool``); its V4 pools come with ``tc_states``
        self.tc_v7: list = []
        self.http = httpx.AsyncClient(timeout=30.0, headers={"User-Agent": "canton-venues/1"})
        self.tick_no = 0
        self.slow: dict = {}
        self.history = load_json(self.api / "history.json", {"t": [], "usd": {}, "premium": {}})
        self.desk = load_json(self.api / "desk.json", {})
        self.desk.setdefault("router", {"fills": [], "n": 0, "extra_usd": 0.0, "by_venue": {}})
        self.desk.setdefault("arb", {})
        self.desk.setdefault("pnl", [])
        now = int(time.time())
        if repairs.prices(self.history, now) | repairs.desk(self.desk, now):
            log.info("records corrected: %s", repairs.ID)
        # CC pools read but not quoted this tick (a token no venue names, a second pool for a token);
        # their liquidity still counts, from the CC side, in every pool total (lp.json unpriced_pools)
        self.unpriced: list[dict] = []
        # row id -> unix time of the last successful read of that venue's data, for the publish guard
        self.fresh: dict[str, int] = {}
        self.guard = PublishGuard(out / "venues" / "published.json")
        # the lowest share of value each token's best venue kept at $10K and $50K so far (exit_cost.py)
        self.exit_worst = exit_cost.WorstRecord(self.state / "exit_worst.json")
        # per-venue daily volume and our hourly readings, for the venue pages' charts (venue_history.py)
        self.vhist = venue_history.read(load_json(self.api / "venue_history.json", {}))
        venue_history.drop_misread(self.vhist)
        # weekly/days.json (the venues' own day records) and api/v1/volume.json (the volume ledger), both
        # written by weekly.py, as last read with their mtimes: the venue pages' Overview reads them every
        # tick (``_file_record``)
        self.file_records: dict[str, dict] = {}
        # each pool's reserves as last read and since when they stood still, kept across restarts
        # ("venue:A/B" -> [reserves, since]); pools marked not trading this tick, by (venue, token key)
        # for CC pools and on their ``other_pools`` entry for the rest
        self.pool_still: dict[str, list] = load_json(self.state / "pools_still.json", {})
        # which order-book venues' books still change from read to read (feed_watch.py)
        self.watch = feed_watch.FeedWatch(load_json(self.state / "books_still.json", {}))
        # whether what a venue answers can be so, against what it answered before (guards.py)
        self.guards = guards.Guards(load_json(self.state / "guards.json", {}))
        self.temple_two: temple_routes.Routes | None = None  # this tick's reading of Temple by two routes, while that is on
        self.odd: list[dict] = []
        self.book_states: dict[str, dict[str, str]] = {}  # by venue, the books the venue itself has halted or empty this tick (gaps.build)
        self.unread_elsewhere: dict[str, dict[str, float]] = {}  # the other book venues' markets that trade and we do not read
        # last tick's prices, kept over a restart: token -> venue -> (price, depth), and CC's
        self.seen_at: dict[str, dict[str, tuple[float, float]]] = self.guards.state.get("seen") or {}
        # CC's instrument as last read from Cantex, kept on disk: a restart while Cantex is down failed
        # every tick until Cantex answered
        if (inst := load_json(self.state / "cc_instrument.json", None)) and {"admin", "id"} <= set(inst):
            self.cc_inst = Instrument(inst["admin"], inst["id"])
        self.still: dict[tuple[str, str], dict] = {}
        self.still_prev: dict[tuple[str, str], dict] = {}  # the tick before's, kept while this one's are made
        # each token's total supply from its own registry ({"t", "supply": {key: amount}}, supply.py), kept
        # on disk so a restart does not count a book that shows more than exists until the next hourly read
        self.supply: dict = load_json(self.state / "supply.json", {"t": 0, "supply": {}})
        if "asof" not in self.supply:  # a file from before 4 Dec 2026 has no registry dates: read them all again
            self.supply["t"] = 0
        # this tick's book sides that show more than exists, by (venue, market): {"sides", "supply"}, out of
        # depth and exit
        self.over: dict[tuple[str, str], dict] = {}
        # Rocky's 24h volume per market from its own hourly candles ({"t", "markets": {symbol: quote units}})
        self.rocky_candles: dict = {}
        # per public order book (``CLOB``), this tick: its CC/USDCx book read (it joins the CC price and
        # comparisons); its own 24h dollar volume per market (counted only under its switch,
        # ``_volume_published``); its markets whose own figure was stale or missing, left out of its total,
        # which then says it is partial (venues.json ``volume_partial``); what its market list states about
        # taking liquidity (Kora's taker delay and order caps)
        self.clob_cc_book: dict[str, bool] = {v: False for v in CLOB}
        # Cardiv's own 24h volume per market in dollars, and its markets with none we can value (``_cardiv``)
        self.cardiv_volume: dict[str, float] = {}
        self.cardiv_missing: list[str] = []
        self.coins: dict | None = None  # what Supanova's launched coins traded: beside the volume total, not in it (``_coins``)
        self.clob_volume: dict[str, dict[str, float]] = {v: {} for v in CLOB}
        self.clob_missing: dict[str, list[str]] = {v: [] for v in CLOB}
        self.clob_rules: dict[str, dict] = {v: {} for v in CLOB}
        self.rocky_cc_book = False  # Rocky's CC-USDCX book read this tick (it joins the CC price and comparisons)
        # Rocky's spot markets with no volume figure this tick (no fresh candle, the ticker's 0 or none)
        self.rocky_unknown: list[str] = []
        # Rocky's books quoted in a pegged dollar token (USDM1) that hold within 1% of the token's price
        # elsewhere this tick, {token: {market: (book, quote)}}, and the ones that do not
        self.rocky_pegged: dict = {}
        self.rocky_off_peg: list[dict] = []
        # this tick's feeds whose own as-of time was too old to use: a venue (FEED_MAX_AGE_S) or one book,
        # "venue:market" (BOOK_MAX_AGE_S) -> that time, unix (summary.json ``stale_feeds``)
        self.stale_feeds: dict[str, int] = {}
        # this tick's best-execution pairs that failed to compute ({key, error}) and the parts of the tick
        # that failed and were left out (summary.json ``pairs_failed``, ``sections_failed``)
        self.pairs_failed: list[dict] = []
        self.sections_failed: list[str] = []
        self.connect_failed: set[str] = set()  # optional venues whose connect failed this tick (``_venue``)
        # this tick's order books that gave no usable prices (no answer, crossed, stamped long ago), by venue:
        # each was only logged, and its venue read as whole (gaps.py, 29 Dec 2026)
        self.books_unread: dict[str, list[str]] = {}
        # this tick's order books by venue and token, one row each (``_judge_prices``); what each pool holds in
        # dollars, by venue and the venue's own id of it (``_weigh_lists``)
        self.infos: dict[str, dict[str, list[dict]]] = {}
        self.cc_near: dict[str, dict[str, float]] = {}  # and CC's own books, venue -> {market: dollars within 1%}
        self.pool_usd: dict[str, dict[str, tuple]] = {}
        self.not_read: list[dict] = []  # what this tick's figures leave out (gaps.build)

    async def start(self) -> None:
        """Open each core venue's client. One that does not answer does not keep the collector from starting:
        Tradecraft's connect asks its health, so a restart during its outage (found 14 Dec 2026, before a
        deploy) would have raised here every 30 s and refreshed nothing. Its client is open by then, and the
        tick leaves the venue out and reads it again once it answers."""
        for name, venue in (("cantex", self.cantex), ("tradecraft", self.tradecraft)):
            try:
                await _within(venue.connect(), CORE_READ_S, name)
            except Exception as exc:  # noqa: BLE001
                log.warning("%s: connect: %r, the collector starts without it", name, exc)

    async def stop(self) -> None:
        await self.cantex.close()
        await self.tradecraft.close()
        for a in self.optional.values():
            await a.close()
        await self.http.aclose()

    # === sources ===========================================================

    async def _json(self, url: str, params: dict | None = None):
        resp = await self.http.get(url, params=params)
        resp.raise_for_status()
        return resp.json()

    async def _refresh_slow(self, tc_states, cantex_markets) -> None:
        """Candles, per-pool Tradecraft volume, DefiLlama. Each part fails alone."""
        symbols = [mk["symbol"] for mk in cantex_markets if mk.get("source") == "cantex" and mk.get("symbol")]
        try:
            if symbols:  # none while Cantex is down: the last candles stay, for their hour
                got = await _within(self.cantex.candles(symbols, 3600, timeout=40), SLOW_PART_S, "candles")
                if not got:  # the websocket wait ran out with nothing: no read, the last candles stand
                    raise ValueError("no candles before the timeout")
                self.slow["candles"] = got
                self.sources["candles"] = int(time.time())
        except Exception as exc:  # noqa: BLE001
            log.warning("candles: %s", exc)
        if tc_states:  # none while Tradecraft is down: its last volumes stay, for their hour
            got = {}

            async def tc_volumes() -> None:  # one call per pool; what is read before the limit stands
                for st in tc_states:
                    try:
                        v = _num((await self.tradecraft.pool_volume_usd(st.token_a, st.token_b)).get("1d"))
                        if v is None:  # a null or a non-number is unknown, not $0
                            raise ValueError("1d volume missing")
                        got[st.amm_id] = float(v)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("tradecraft volume %s: %r", st.amm_id, exc)
            try:
                await _within(tc_volumes(), SLOW_PART_S, "tradecraft volume")
            except Exception as exc:  # noqa: BLE001
                log.warning("tradecraft volume: %s", exc)
            vols, missing = self._volume_seen("tc", got, [st.amm_id for st in tc_states])
            if vols:
                self.slow["tc_volume"] = vols
            # the pools with no figure in the last hour: the venue total says it is partial while they lack one
            self.slow["tc_missing"] = sorted(missing)
            # stamped only when every pool has a figure: one failing pool cut the venue's total 41%
            # with nothing said; now the total ages out after an hour and the watchdog tells
            if vols and not missing:
                self.sources["tc_volume"] = self.fresh["tradecraft"] = int(time.time())
        if self.tc_v7:
            await self._tc_v7_volume()
        if (sn := await self._venue("supanova")) is not None:
            try:
                self.slow["coins"] = {"t": int(time.time()), "by": await _within(sn.coins_volume(), READ_S, "supanova coins")}
            except Exception as exc:  # noqa: BLE001
                log.warning("supanova coins: %r", exc)
        try:
            # the per-protocol daily breakdown feeds each venue page's volume history
            dex = await _within(self._json(f"{LLAMA}/overview/dexs/Canton", {"excludeTotalDataChart": "true"}),
                                SLOW_PART_S, "defillama volume")
            # Canton's TVL as DefiLlama's dated daily point, so the page can say which day it is
            tvl = (await _within(self._json(f"{LLAMA}/v2/historicalChainTvl/Canton"), SLOW_PART_S,
                                 "defillama tvl") or [{}])[-1]
            now = int(time.time())
            # An internal cross-check and the venue pages' "on Canton" gate; the public figures are our
            # own (venues.json), and only the TVL, which we do not measure, is shown, with its day
            self.slow["llama"] = {
                "t": now,
                "dex_volume_24h": dex.get("total24h"),
                "dex_volume_7d": dex.get("total7d"),
                "dex_change_1d": dex.get("change_1d"),
                "venues": sorted(({"name": p["name"], "volume_24h": p.get("total24h")}
                                  for p in dex.get("protocols", [])),
                                 key=lambda p: -(p["volume_24h"] or 0)),
                "tvl": tvl.get("tvl"),
                "tvl_day": datetime.fromtimestamp(tvl["date"], UTC).date().isoformat() if "date" in tvl else None,
            }
            per, total = venue_history.llama_daily(dex, now)
            for slug, pts in per.items():
                venue_history.set_daily(self.vhist, slug, "defillama", pts, now)
            if total:
                self.vhist["daily_total"], self.vhist["daily_total_of"] = total, venue_history.llama_names(dex)
        except Exception as exc:  # noqa: BLE001
            log.warning("defillama: %s", exc)
        # Tradecraft's own hourly volume per pool, last week, summed into complete days; once an hour
        if tc_states and time.time() - self.slow.get("tc_hist_t", 0) >= 3600:
            try:
                async def tc_history() -> list:
                    return [await self.tradecraft.volume_history(st.token_a, st.token_b, "week") for st in tc_states]
                hist = await _within(tc_history(), SLOW_PART_S, "tradecraft volume history")
                # its V7 pools have no hourly history: a day's V7 volume is our reading of it (``record_v7_day``)
                days = venue_history.with_v7(self.vhist, venue_history.hourly_to_days(hist))
                venue_history.set_daily(self.vhist, "tradecraft", "tradecraft", days, int(time.time()))
                self.slow["tc_hist_t"] = time.time()
                # the same hours by pool, kept per day from 30 Nov 2026 (read and summed away before): its
                # page's daily chart stacks by pool with them; the first read fills the last week
                try:
                    names = [_tc_pool_name(st) for st in tc_states]
                    venue_history.set_market_days(self.vhist, "tradecraft", "tradecraft",
                                                  venue_history.pool_days(hist, names, days), int(time.time()))
                except Exception as exc:  # noqa: BLE001
                    log.warning("tradecraft volume by pool: %r", exc)
            except Exception as exc:  # noqa: BLE001
                log.warning("tradecraft volume history: %s", exc)
        temple = await self._venue("temple")
        if temple is not None:
            try:  # its public tickers name every market, those its settled-volume report leaves out too
                self.slow["temple_listed"] = {
                    s: [float(v) if v is not None else None, float(p) if p is not None else None]
                    for s, (v, p) in (await _within(temple.listed_volumes(), READ_S, "temple tickers")).items()}
                self.sources["temple_tickers"] = int(time.time())
            except Exception as exc:  # noqa: BLE001
                log.warning("temple tickers: %r", exc)
            try:
                vol = await _within(temple.settled_volume(24), READ_S, "temple settled volume")
                total = _num(vol.get("total_volume_usd"))
                if total is None:
                    raise ValueError("total_volume_usd missing or not a number")
                markets = {}
                for mk in vol["markets"]:
                    # one market that will not parse is left out, not Temple's whole volume
                    if (q := _num(mk.get("quote_volume"))) is not None and mk.get("symbol"):
                        markets[mk["symbol"]] = float(q)
                    else:
                        log.warning("temple volume %s: not a number", mk.get("symbol"))
                self.slow["temple_volume"] = markets
                self.slow["temple_total"] = float(total)
                self.sources["temple_volume"] = self.fresh["temple"] = int(time.time())
            except Exception as exc:  # noqa: BLE001
                # the keyless volume failing says nothing of the keyed books: Temple stays connected
                # (it was dropped, and its books went unread for the tick); its volume ages out
                log.warning("temple settled volume: %r", exc)
        try:
            got = await _within(self.cantex.tokens(), READ_S, "tokens info")
            if not got:  # an empty list would leave every OneSwap and Pool Party pool unnamed: the last stands
                raise ValueError("an empty token list")
            self.slow["tokens_info"] = got
        except Exception as exc:  # noqa: BLE001
            log.warning("tokens info: %s", exc)
        if self.slow.get("tokens_info") and time.time() - self.supply.get("t", 0) >= SUPPLY_EVERY_S:
            asof: dict = {}  # each read supply's own date in its registry (tokens.json ``supply_as_of``)
            try:
                got = await _within(supply.read(self._json, [(m.key(t["instrument_symbol"]), t["instrument_admin"],
                                                              t["instrument_id"]) for t in self.slow["tokens_info"]],
                                                asof),
                                    SLOW_PART_S, "supply")
            except Exception as exc:  # noqa: BLE001
                log.warning("supply: %s", exc)
                got = {}
            if got:  # no registry answered: the last supplies stand (and one that did not keeps its own)
                now_s = int(time.time())
                self.supply = {"t": now_s, "supply": {**self.supply.get("supply", {}), **got},
                               "asof": {**self.supply.get("asof", {}), **{k: asof.get(k) for k in got}},
                               # when we last read each token's supply, so an old one is never dated as fresh
                               "read": {**self.supply.get("read", {}), **{k: now_s for k in got}}}
                write_json(self.state / "supply.json", self.supply)
        await self._rocky_volume()
        if "images" not in self.slow and self.slow.get("tokens_info"):
            await self._read_logos()

    async def _read_logos(self) -> None:
        """CoinGecko's logos, once a start, each under the token's own id (``LOGO_ID``, else the one Cantex names)."""
        named = {m.key(t["instrument_symbol"]): t["coingecko_id"] for t in self.slow["tokens_info"] if t.get("coingecko_id")}
        named = {k: i for k, i in {**named, **LOGO_ID}.items() if k not in NO_LOGO and k not in LOGO_FILE}
        try:
            rows = await _within(self._json(GECKO_MARKETS, {"vs_currency": "usd", "ids": ",".join(sorted(set(named.values())))}),
                                 READ_S, "coingecko images")
            by_id = {c["id"]: c["image"] for c in rows}
            self.slow["images"] = {k: by_id[i] for k, i in named.items() if by_id.get(i)}
        except Exception as exc:  # noqa: BLE001
            log.warning("coingecko images: %s", exc)

    def _logo(self, sym: str) -> str | None:
        """The token's own logo, None where we found none (its first letters stand in on the site)."""
        if sym in LOGO_FILE:
            return f"https://cantonvenues.com/logo-{LOGO_FILE[sym]}.png"
        return self.slow.get("images", {}).get(sym)

    async def _venue(self, name: str):
        """An optional adapter, connected; None while its venue is unreachable or not configured."""
        if name not in self.optional:
            return None
        if name not in self.live:
            # one try a tick: each may take its whole time limit, and Rocky is asked for three times
            # (its CC book, its other books, its candles)
            if name in self.connect_failed:
                return None
            try:
                await _within(self.optional[name].connect(), READ_S, f"{name} connect")
                self.live.add(name)
            except Exception as exc:  # noqa: BLE001
                log.warning("%s: connect: %s", name, exc)
                self.connect_failed.add(name)
                await self.optional[name].close()
                return None
        return self.optional[name]

    def _guarded(self, venue: str, pools: list) -> list:
        """``pools`` as read, held against what the venue answered before (guards.py): raises when their reserves are
        in other units, leaves out the one whose own price jumped, and puts the last good fee where the stated one
        cannot be."""
        def view(p) -> tuple:
            a, b = getattr(p, "symbol_a", None) or p.token_a, getattr(p, "symbol_b", None) or p.token_b
            a, b = ("CC" if x == "Amulet" else str(x) for x in (a, b))
            pid = p.amm_id if venue == "tradecraft" else p.pool_id
            return ((pid, f"CC/{a}", p.reserve_b, p.reserve_a, m.key(a)) if b == CC and a != CC
                    else (pid, f"{a}/{b}", p.reserve_a, p.reserve_b, m.key(b) if a == CC else None))
        seen = [(p, *view(p)) for p in pools]
        self.guards.listed(venue, {i: n for _, i, n, *_ in seen})
        cc = float(self.guards.state.get("cc_usd") or 0)
        worth = {i: 2 * float(a) * cc if t else self._held_usd(*n.split("/", 1), a, b) for _, i, n, a, b, t in seen}
        self.pool_usd[venue] = {i: (n, worth[i]) for _, i, n, *_ in seen}
        good, out = self.guards.reserves(venue, {i: (n, a, b, t) for _, i, n, a, b, t in seen}, cc,
                                         lambda t: self._price_beside(t, venue), worth)
        if not good:
            raise ValueError("its pools' reserves all changed at once by the same large step: other units, not trading")
        kept = []
        for p, i, n, *_ in seen:
            stated = p.total_fee if venue == "tradecraft" else p.fee
            if i in out or (fee := self.guards.fee(venue, i, n, stated)) is None:
                continue
            kept.append(p if fee == stated else guards.with_fee(p, fee) if venue == "tradecraft" else dataclasses.replace(p, fee=fee))
        return kept

    def _held_usd(self, a: str, b: str, ra, rb) -> float | None:
        """What a pool of ``ra`` of token ``a`` and ``rb`` of ``b`` holds, at the prices of the last tick (as ``_other_tvl``):
        both sides, or twice the one we can price; None when neither has a price."""
        cc = self.guards.state.get("cc_usd")
        px = [cc if m.key(k) == CC else 1.0 if m.key(k) == USDCX else self._price_beside(m.key(k), "") for k in (a, b)]
        sides = [float(x) * p for x, p in zip((ra, rb), px, strict=True) if p]
        return sum(sides) if len(sides) == 2 else 2 * sides[0] if sides else None

    def _price_beside(self, token: str, venue: str) -> float | None:
        """``token``'s price in dollars on every venue but ``venue``, by their depth, at the last tick; None with under
        $1K of depth there."""
        there = [x for v, x in self.seen_at.get(token, {}).items() if v != venue]
        depth = sum(d for _, d in there)
        return sum(p * d for p, d in there) / depth if depth >= 1000 else None

    def _off_market(self, venue: str, symbol: str, token: str, usd: Decimal) -> bool:
        """A book that has not changed for ``feed_watch.QUIET_S`` while the other venues' price has left it by over
        ``feed_watch.OFF``: nobody is quoting it. Left out, and named with that reason. Canton Coin's own books among
        them since 31 Dec 2026: Temple's CC/USDC frozen with CC 3% dearer elsewhere was still "best" (case k). From
        27 Oct to 30 Dec 2026 only Rocky's frozen books met this (guards.py's replay of our archive)."""
        quiet = self.watch.quiet(venue, symbol, now := time.time())
        if quiet < feed_watch.QUIET_S:
            return False
        beside = self._price_beside(token, venue)
        if not beside or abs(float(usd) / beside - 1) <= feed_watch.OFF:
            return False
        self.guards.still(venue, symbol, now - quiet, float(usd) / beside - 1)
        return True

    def _beside(self, books, usdcx_usd, *obs) -> dict[str, dict[str, tuple]]:
        """token -> {venue: (price in dollars, dollars within 1%, whether an order book)}: this tick's pools, CC's own
        among them, but for those marked not trading at the last tick, and the book venues' quotes in ``obs``. What a
        book's price is held against (``guards.Guards.prices``)."""
        pools = {v: p for v, p in (books.get(USDCX) or {}).items() if (v, USDCX) not in self.still}
        cc = m.cc_usd(list((pools or books[USDCX]).values()), usdcx_usd)
        at = {v: p.mid * usdcx_usd for v, p in pools.items() if 2 * p.cc_reserve * cc >= MIN_MARKET_USD}
        out: dict[str, dict[str, tuple]] = {CC: {v: (float(p.mid * usdcx_usd), float(m.amm_depth_usd(p, cc)), False)
                                                 for v, p in pools.items()}}
        for k, ps in books.items():
            if k != USDCX:
                out[k] = {v: (float(at.get(v, cc) / p.mid), float(m.amm_depth_usd(p, cc)), False)
                          for v, p in ps.items() if (v, k) not in self.still}
        for ob in obs:
            for k, vs in ob.items():
                out.setdefault(k, {}).update({v: (float(x["price_usd"]), float(x["depth_usd"]), True) for v, x in vs.items()})
        return out

    def _judge_prices(self, books, usdcx_usd, obs: tuple, kept: tuple, cc_books: dict) -> None:
        """Every order book just read (Temple's, Kora's, Edel's and Rocky's of CC) against its own last price and the
        other venues' of this same moment (``guards.Guards.prices``); a book that cannot be so leaves ``obs``, ``kept`` and
        ``cc_books`` before a figure is made of it. Rocky's other books are read later and judged there."""
        read = [(v, b["symbol"], k, float(b["price_usd"]), float(b["depth_usd"]))
                for v, found in self.infos.items() for k, bs in found.items() for b in bs]
        for v, b in cc_books.items():
            if b is not None and b.bids and b.asks:
                x = m.CCBook(v, "", b)
                self.cc_near[v] = {b.symbol: float(x.depth_usd())}
                read.append((v, b.symbol, CC, float(x.mid * b.quote_usd), self.cc_near[v][b.symbol]))
        for v, sym in self.guards.prices(read, self._beside(books, usdcx_usd)):
            log.warning("%s %s: its price is neither its last one nor the other venues': left out", v, sym)
            if cc_books.get(v) is not None and cc_books[v].symbol == sym:
                cc_books[v] = None
                continue
            k = next(k for k, bs in self.infos[v].items() if any(b["symbol"] == sym for b in bs))
            left = self.infos[v][k] = [b for b in self.infos[v][k] if b["symbol"] != sym]
            for ob in obs:
                if v in ob.get(k, {}):
                    if left:
                        ob[k][v] = {**_over_books(left), "volume_24h_usd": self._books_volume(v, left)}
                    else:
                        del ob[k][v]
                        if not ob[k]:
                            del ob[k]
            for held in kept:
                if (b := held.get(k, {}).get(sym)) is not None and b.venue == v:
                    del held[k][sym]
        self.temple_cc_book = cc_books.get("temple") is not None
        self.temple_priced = self.temple_priced and bool(set(obs[0]) - {"USDC"})
        for c in CLOB:
            self.clob_cc_book[c] = cc_books.get(c) is not None
        self.rocky_cc_book = cc_books.get("rocky") is not None

    def _books_volume(self, venue: str, bs: list[dict]) -> float | None:
        """A token's 24h volume over its books ``bs`` on a public order book, while that venue's volume is published."""
        if venue not in CLOB or not _volume_published(venue):
            return None
        vols = [x for b in bs if (x := self.clob_volume[venue].get(b["symbol"])) is not None]
        return r(sum(vols), 2) if vols else None

    def _core_down(self, venue: str, now: int, exc: Exception) -> None:
        log.warning("%s: not read, left out of this tick: %r", venue, exc)
        self.down.setdefault(venue, now)
        # back for under ``OUTAGE_S`` and out again is the same outage: a venue that answers once an hour
        # would otherwise start the wait over each time
        out = self.core_out.setdefault(venue, {"since": self.down[venue]})
        out.pop("back", None)

    def _core_up(self, venue: str, now: int) -> None:
        self.down.pop(venue, None)
        out = self.core_out.get(venue)
        if out is None:
            return
        if "back" not in out and now - out["since"] >= OUTAGE_S:
            out["back"] = now  # the rest ran without it: ``_alerts_wait`` holds the alerts for an hour
        elif "back" not in out or now - out["back"] >= OUTAGE_S:
            del self.core_out[venue]

    def _posts_wait(self, now: int) -> bool:
        """A core venue left out for less than ``OUTAGE_S``: what needs a full view of the venues waits."""
        return any(now - self.core_out.get(v, {"since": t})["since"] < OUTAGE_S for v, t in self.down.items())

    def _alerts_wait(self, now: int) -> bool:
        return self._posts_wait(now) or any("back" in x for x in self.core_out.values())

    def _checked(self, now: float) -> set[str]:
        """The venues a price claim may name now; a core venue not read is in no price, so none waits for it."""
        return channel.checked_venues(load_json(self.api / "quotecheck.json", None), now, down=set(self.down))

    def _cc_instrument(self, cx_states):
        """CC's instrument, which every venue's tokens are matched against: from Cantex's pools,
        or the last one seen while Cantex does not answer."""
        found = next((s.token_a if s.symbol_a == CC else s.token_b
                      for s in cx_states if CC in (s.symbol_a, s.symbol_b)), None)
        if found is not None:
            if found != self.cc_inst:
                write_json(self.state / "cc_instrument.json", {"admin": found.admin, "id": found.id})
            self.cc_inst = found
        if self.cc_inst is None:
            raise RuntimeError("CC's instrument is unknown: Cantex has not answered since the start")
        return self.cc_inst

    async def _tc_v7_volume(self) -> None:
        """Tradecraft's 24h volume per V7 pool, one call for all of them (its route went live on 26 Dec 2026), kept
        apart from the V4 pools' so each ages on its own: V7 unread leaves the V4 total standing, marked. A pool
        the venue says it cannot value (no windows) is an answer: its volume is unknown, the others' stand."""
        read = getattr(self.tradecraft, "v7_volumes_usd", None)
        if read is None:
            return
        try:
            read_now = await _within(read(), READ_S, "tradecraft v7 volume")
            got = {i: float(v["1d"]) for i, v in read_now.items() if v.get("1d") is not None}
        except Exception as exc:  # noqa: BLE001
            log.warning("tradecraft v7 volume: %r", exc)
            return  # the last read stands for its hour
        vols, missing = self._volume_seen("tc7", got, [p.pool_id for p in self.tc_v7 if read_now.get(p.pool_id) != {}])
        for i in missing:
            log.warning("tradecraft v7 volume: none for %s", i)
        if vols:
            self.slow["tc_v7_volume"] = vols
            if not missing:
                self.sources["tc_v7_volume"] = int(time.time())

    def _tc_volumes(self, now: int) -> dict[str, float]:
        """Tradecraft's 24h volume by its own pool id, V4's and V7's, each only while read in the last hour. The
        two kinds are never the same id, and the venue counts neither in the other. What is counted, while a
        figure of its is in doubt (``_judge_volumes``)."""
        if (c := self.counted.get("tradecraft")) is not None:
            return dict(c["markets"])
        return {k: v for s in ("tc_volume", "tc_v7_volume") if self._fresh(s, now)
                for k, v in (self.slow.get(s) or {}).items()}

    def _volume_seen(self, venue: str, got: dict[str, float], pools: list[str]) -> tuple[dict[str, float], list[str]]:
        """Each pool's 24h volume: this read's, or its last good one while under an hour old. Returns
        the figures and the pools left without one (a pool that does not answer once no longer drops
        out of the venue's total)."""
        now = time.time()
        seen = self.vol_seen[venue]
        seen.update({k: (v, now) for k, v in got.items()})
        vols = {k: v for k, (v, t) in seen.items() if now - t <= VOLUME_MAX_AGE_S}
        self.vol_seen[venue] = {k: x for k, x in seen.items() if now - x[1] <= 86400}
        return vols, [k for k in pools if k not in vols]

    # --- a volume in doubt is in no figure (31 Dec 2026) ---

    def _volume_reads(self, cc_usd, cx_volume, tickers, rocky_vol, perps, now: int) -> dict[str, dict]:
        """Every venue's 24h volume as read, in dollars, whole and by market, in the shape ``Guards.volume`` takes."""
        out: dict[str, dict] = {}

        def part(markets=(), scope: str | None = None) -> dict | None:
            return {**({"markets": sorted(markets)} if markets else {}), **({"scope": scope} if scope else {})} or None
        if (vol := _num(cx_volume.get("volume_cc"))) is not None:
            by: dict[str, float] = {}
            for t in tickers:
                k, cc_side = _cx_market(t)
                if cc_side:
                    by[k] = by.get(k, 0.0) + float(_num(t.get(cc_side)) or 0) * float(cc_usd)
            out["cantex"] = {"usd": float(vol * cc_usd), "markets": by, "at": self.cx_stats.get("t"), "apart": True}
        if self.slow.get("tc_volume") and self._fresh("tc_volume", now):
            v7 = self.slow.get("tc_v7_volume") or {}
            by = self._tc_volumes(now)
            out["tradecraft"] = {
                "usd": sum(by.values()), "markets": by, "at": self.sources["tc_volume"], "alone": v7,
                "part": part(self.slow.get("tc_missing") or (), None if self._fresh("tc_v7_volume", now) else "V4 pools only"),
                "names": {k: _v7_pool_name(k) if k in v7 else k.removeprefix("TC ").removesuffix(" LP") for k in by}}
        if self._fresh("temple_volume", now, TEMPLE_MAX_AGE_S) and self.slow.get("temple_total") is not None:
            by, beyond, unvalued = self._temple_usd(now)
            tickers_read = self._fresh("temple_tickers", now, TEMPLE_MAX_AGE_S)
            # the markets its report leaves out are read from its public tickers: its second route is where they are from
            out["temple"] = {"usd": self.slow["temple_total"] + sum(by.get(s, 0.0) for s in beyond), "markets": by,
                             "at": self.sources["temple_volume"], "alone": beyond,
                             "part": part(unvalued, None if tickers_read else TEMPLE_REPORT_ONLY)}
        for c in CLOB:
            if _volume_published(c) and self.clob_volume[c] and c in self.live:
                out[c] = {"usd": sum(self.clob_volume[c].values()), "markets": self.clob_volume[c], "at": self.fresh.get(c),
                          "part": part(self.clob_missing[c])}
        if "poolparty" in self.live and (total := self._pp_volume_usd(cc_usd)[1]) is not None:
            out["poolparty"] = {"usd": total, "markets": None}
        for v, vols in self.rp_volume.items():
            if v in self.live and vols:
                out[v] = {"usd": sum(vols.values()), "markets": vols, "at": self.sources.get(POOL_VOLUME[v]),
                          "part": part(self.rp_missing[v]), "names": self.rp_names[v]}
        if "cardiv" in self.live and self.cardiv_volume:
            out["cardiv"] = {"usd": sum(self.cardiv_volume.values()), "markets": self.cardiv_volume, "part": part(self.cardiv_missing)}
        if rocky_vol is not None:
            out["rocky"] = {"usd": rocky_vol, "markets": self.rocky_books, "part": part(self.rocky_unknown)}
        for p in perps:
            if p["turnover_24h_usd"] is not None:
                x = out.setdefault(p["venue"], {"usd": 0.0, "markets": {}})
                x["usd"] += p["turnover_24h_usd"]
                k = _perp_market(p)
                x["markets"][k] = x["markets"].get(k, 0.0) + p["turnover_24h_usd"]
        if "ekiden" in out and self.ekiden_unread:
            read = [x for x in ("V1", "V2") if x not in self.ekiden_unread]
            out["ekiden"]["part"] = part((), f"{gaps.listed(read)} alone")
        return out

    async def _second_volume(self, venue: str, markets: set[str], cc_usd) -> tuple[dict[str, float], str]:
        """``crosscheck.second_volume`` beside the tick: each request once, and all of them within ``SECOND_ROUTE_S``."""
        stop = time.monotonic() + SECOND_ROUTE_S

        def get(url: str, params: dict | None = None):
            if (left := stop - time.monotonic()) <= 0:
                raise TimeoutError(f"no answer within {SECOND_ROUTE_S} s")
            return _second_get(url, params, min(SECOND_GET_S, left))
        return await asyncio.wait_for(asyncio.to_thread(
            crosscheck.second_volume, venue, get, datetime.now(UTC), float(cc_usd), markets), SECOND_ROUTE_S + SECOND_GET_S)

    async def _judge_volumes(self, cc_usd, cx_volume, tickers, rocky_vol, perps, ob, clob_books, now: int) -> tuple:
        """Every venue's 24h volume held against what it was (``Guards.volume``) before any figure is made of it. One in
        doubt is asked of the venue's second route at once, and again each tick while it is in doubt; while it is, every
        figure made of it is made of the last confirmed one for an hour, and then of none (``self.counted``). Until
        31 Dec 2026 a doubted figure stood in the totals with a note beside it: Temple's volume 1,000 times over put
        "$17.55B" on the home page. Returns Cantex's volume and tickers and Rocky's spot volume as they are to be used."""
        accepted = load_json(self.state / guards.ACCEPT_FILE, {})
        ask: dict[str, set[str]] = {}
        try:
            reads = self._volume_reads(cc_usd, cx_volume, tickers, rocky_vol, perps, now)
        except Exception:  # noqa: BLE001
            self._section_failed("volume_check")
            reads = {}
        for v, x in reads.items():
            try:
                slug, column = _volume_column(v)
                days = volume_ledger.readings(self.vhist, slug, column) if slug else {}
                today = now - now % 86400
                by_day = ((self.vhist.get("market_days") or {}).get(slug) or {}).get("days") or {}
                market_daily: dict[str, list[float]] = {}
                for t, row in by_day.items() if v in MARKET_ROWS else ():  # named there as the venue names them
                    if int(t) >= today - guards.RECORD_DAYS * 86400:
                        for k, usd in row.items():
                            market_daily.setdefault(k, []).append(usd)
                want = self.guards.volume(v, x.pop("usd"), x.pop("markets"), second=v in crosscheck.SECOND_ROUTES, market_daily=market_daily,
                                          daily=[days[t] for t in sorted(days) if t >= today - guards.RECORD_DAYS * 86400], **x)
                if v in accepted:
                    done = self.guards.accept(v, float(accepted[v]))
                    log.warning("%s volume: %s", v, "accepted by hand" if done else "the figure accepted by hand is not what it reports now")
                    want = None if done else want
                if want is not None:
                    ask[v] = want
            except Exception:  # noqa: BLE001 - one venue's check must not take the others' with it
                self._section_failed(f"volume_check:{v}")
        if accepted:
            (self.state / guards.ACCEPT_FILE).unlink(missing_ok=True)
        heard = await asyncio.gather(*(self._second_volume(v, keys, cc_usd) for v, keys in ask.items()), return_exceptions=True)
        for v, got in zip(ask, heard, strict=True):
            try:
                if isinstance(got, BaseException):
                    log.warning("%s volume in doubt, its second route did not answer: %r", v, got)
                    self.guards.hear(v, None)
                else:  # Cantex's pools are read from its second route: it confirms the total alone
                    self.guards.hear(v, sum(got[0].values()), None if v == "cantex" else got[0], got[1])
            except Exception:  # noqa: BLE001
                self._section_failed(f"volume_check:{v}")
        for v in reads:
            self.guards.volume_said(v)
            if (c := self.guards.counted(v)) is not None:
                said = self.guards.odd(v, "volume")
                if _volume_column(v)[1] == "perp_volume":
                    said["perps"] = True  # which total it touches, for the owner's message (watchdog.py)
                log.warning("%s volume in doubt: %s", v, said)
                names = reads[v].get("names") or {}
                self.counted[v] = {**c, "reported": self.guards.reported(v), "since": said["since"], "names": said.get("names"),
                                   "missing_names": [names.get(k, k) for k in c["missing"]]}
        return self._use_counted(cc_usd, cx_volume, tickers, rocky_vol, perps, ob, clob_books)

    def _use_counted(self, cc_usd, cx_volume, tickers, rocky_vol, perps, ob, clob_books) -> tuple:
        """Put what is counted in place of what was read, for the venues in doubt, wherever this tick reads it from.
        Tradecraft's, Temple's and Pool Party's stand from tick to tick, so those three look here themselves."""
        for v, c in self.counted.items():
            by = c["markets"]
            of = lambda syms: r(sum(vals), 2) if (vals := [by[s] for s in syms if s in by]) else None  # noqa: B023, E731
            if v == "cantex":
                cx_volume = {**cx_volume, "volume_cc": c["usd"] / float(cc_usd) if c["usd"] is not None else None}
                kept, seen = [], set()
                for t in tickers:
                    k, cc_side = _cx_market(t)
                    if cc_side and k in by and k not in seen:
                        seen.add(k)
                        kept.append({**t, cc_side: by[k] / float(cc_usd)})
                tickers = kept
            elif v in CLOB:
                self.clob_volume[v] = by
                for k, books in clob_books[v].items():
                    if v in ob.get(k, {}):
                        ob[k][v]["volume_24h_usd"] = of(books)
            elif v in self.rp_volume:
                self.rp_volume[v] = by
            elif v == "cardiv":
                self.cardiv_volume = by
            elif v == "rocky":
                self.rocky_books, rocky_vol = by, c["usd"]
                for k, vs in ob.items():
                    if "rocky" in vs:
                        vs["rocky"]["volume_24h_usd"] = of([s for s in by if m.key(s.partition("-")[0]) == k])
            for p in perps:
                if p["venue"] == v and (was := p["turnover_24h_usd"]) != (use := r(by.get(_perp_market(p)), 2)) and was is not None:
                    p["turnover_24h_usd"], p["turnover_reported_usd"] = use, was
        if any(p.get("turnover_reported_usd") is not None for p in perps):
            perps.sort(key=lambda x: -(x["turnover_24h_usd"] or 0))
        return cx_volume, tickers, rocky_vol

    def _drop(self, name: str, exc: Exception) -> None:
        log.warning("%s: %s", name, exc)
        self.live.discard(name)

    async def _rocky_volume(self) -> None:
        """Rocky's 24h volume per spot market from its own hourly candles, the last 24 (the newest still
        filling), and each market's last close. Its 24h ticker fell from $1.45M to $740 between 08:02 and
        08:59 UTC on 2026-10-28 while the candles matched its trades, and on 2026-11-30 it read 0 on every
        market and left out CC-USDCX and CBTC-USDM1; a market whose candles fail or come back empty has no
        candle figure (never $0), and ``_rocky_spot`` falls back to a ticker figure above 0, else unknown.
        A market with an hour Rocky did not count (``RockyAdapter.uncounted``, from 25 Dec 2026 17:00 UTC on
        every dollar book: published as less each hour, then $0.00) is unknown until that hour leaves the
        day; its ticker is the same counter and does not stand in. So is one whose candles leave the volume
        blank (every market from 27 Dec 2026 09:25 UTC): skipped as unreadable, they left an empty list, and
        with its last trade over a day old that read as $0 traded."""
        rocky = await self._venue("rocky")
        if rocky is None:
            return
        got: dict[str, Decimal] = {}
        last: dict[str, Decimal] = {}
        uncounted: list[str] = []

        async def read() -> None:  # one market after another; what is read before the limit stands
            for s in [mk.symbol for mk in await rocky.markets()]:
                try:
                    candles = await rocky.volume_candles(s, "1h", 24)
                except Exception as exc:  # noqa: BLE001
                    log.warning("rocky candles %s: %r", s, exc)
                    continue
                if not candles:  # no data is no figure, not a zero, unless its own trade list says none
                    if await self._rocky_untraded(rocky, s):
                        got[s] = Decimal(0)
                    else:
                        log.warning("rocky candles %s: none returned", s)
                    continue
                if any(c["quote_volume"] is None or RockyAdapter.uncounted(c) for c in candles):
                    uncounted.append(s)
                else:
                    got[s] = sum((c["quote_volume"] for c in candles), Decimal(0))
                if candles[-1].get("close"):
                    last[s] = candles[-1]["close"]
        try:
            await _within(read(), SLOW_PART_S, "rocky candles")
        except Exception as exc:  # noqa: BLE001
            log.warning("rocky candles: %r", exc)
        if uncounted:
            log.warning("rocky: hours with trades it did not count, no 24h figure for %s", ", ".join(uncounted))
        if got or uncounted:
            self.rocky_candles = {"t": int(time.time()), "markets": got, "last": last, "uncounted": uncounted}

    @staticmethod
    async def _rocky_untraded(rocky, symbol: str) -> bool:
        """Whether a Rocky market with no candles traded nothing in 24 h by its own trade list: none ever, or
        its newest older than a day. A market Rocky lists before its first trade answers no candles and a
        ticker of 0 (CHYPE-MOD, 16 Dec 2026: empty book, no trade), so it read unknown and Rocky's whole
        total said partial; its 24h volume is $0. A trade list that does not answer proves nothing: the
        market stays unknown."""
        try:
            trades = await rocky.recent_trades(symbol, 1)
        except Exception as exc:  # noqa: BLE001
            log.warning("rocky trades %s: %r", symbol, exc)
            return False
        return not trades or trades[0].timestamp.timestamp() < time.time() - 86_400

    def _depth_backed(self, venue: str, symbol: str, book, base: str, quote: str, mid, quote_usd) -> Decimal:
        """A book's depth within 1% (``m.book_depth_usd``) without the sides that show more than exists of
        the token they deliver (``supply.over_supply``); those sides are noted in ``self.over``."""
        have = self.supply.get("supply") or {}
        over = supply.over_supply(book.bids, book.asks, have.get(base), have.get(quote))
        if over:
            self.over[(venue, symbol)] = {"sides": over, "supply": {base: have.get(base), quote: have.get(quote)}}
        return m.book_depth_usd(() if "bids" in over else book.bids, () if "asks" in over else book.asks,
                                mid, quote_usd)

    def _counts_as(self, quote_key: str) -> str | None:
        """The dollar token a book's quote counts as this tick (``m.COUNTS_AS``), None off its peg."""
        return m.COUNTS_AS.get(quote_key) if self.usdc_par else None

    def _book_json(self, b: m.BookVenue, quote_key: str) -> dict:
        """``m.book_to_json`` plus the sides that show more than exists, with the supplies that said so."""
        d = m.book_to_json(b, quote_key, self._counts_as(quote_key))
        if over := self.over.get((b.venue, b.symbol)):
            d["over_supply"], d["supply"] = over["sides"], over["supply"]
        return d

    async def _rocky_spot(self, books, cc_usd, usdcx_usd, others=(), standing=()) -> tuple[dict, dict, float | None]:
        """Rocky's dollar-quoted books: per token its quote over every book (depth-weighted, the deepest
        named), the books themselves ({token: {market: (book, quote key)}}, also the markets of the
        routes inside Rocky, ``_hops``), and Rocky spot volume (None when no market has a figure).
        ``others``: Temple's and Kora's per-token quotes of this tick, which a book quoted in a pegged
        dollar token (``_rocky_pegged``) is checked against; such a book is in the quote, not the routes."""
        self.rocky_books = {}
        self.rocky_unknown = []
        self.rocky_pegged = {}
        self.rocky_off_peg = []
        rocky = await self._venue("rocky")
        if rocky is None:
            return {}, {}, None
        try:
            return await _within(self._rocky_read(rocky, books, cc_usd, usdcx_usd, others, standing), READ_S, "rocky")
        except Exception as exc:  # noqa: BLE001
            self._drop("rocky", exc)
            self.rocky_pegged, self.rocky_off_peg = {}, []  # a read that failed publishes none of its books
            return {}, {}, None

    def _elsewhere_usd(self, k, books, cc_usd, others, rocky_found, standing=()) -> Decimal | None:
        """A token's Canton price without one Rocky book: its pools, the other venues' books of this tick
        (``others``: Temple's and Kora's, each {token: {venue: info}}) and Rocky's own dollar books,
        weighted by depth as ``_prices`` weighs them. None when nothing else prices it.

        A pool marked not trading at the last tick is no witness (this tick's marks come after Rocky is
        read), and one whose reserves have stood still (``standing``: "venue:CC/token") is one only when
        nothing that trades prices the token: on 7 Dec 2026 MOD read 1.028 here, Cantex's trading pool at
        1.0104 with Tradecraft's standing one at 1.040, and Rocky's MOD/USDM1 book at 1.0105 was left out."""
        pools = [(f"{v}:{CC}/{k}" in standing, (self._venue_usd(v, p, cc_usd), m.amm_depth_usd(p, cc_usd)))
                 for v, p in books.get(k, {}).items() if (v, k) not in self.still_prev]
        live = [q for stood, q in pools if not stood]
        live += [(Decimal(str(i["price_usd"])), Decimal(str(i["depth_usd"])))
                 for src in others for i in (src.get(k) or {}).values()]
        live += [(Decimal(str(x["price_usd"])), Decimal(str(x["depth_usd"]))) for x in rocky_found.get(k, [])]
        return m.weighted_usd(live) or m.weighted_usd([q for _, q in pools])

    async def _rocky_pegged(self, rocky, markets, books, cc_usd, others, found, standing=()) -> dict:
        """Rocky's books quoted in a pegged dollar token (``ROCKY_PEGGED``), by token: each one that is
        two-sided, fresh and within ``PEGGED_BOOK_GAP`` of the token's price elsewhere, read against
        ``found`` (the dollar books) before any pegged book joins it, so none vouches for itself. Kept in
        ``self.rocky_pegged`` for pools.json ``pegged_books``; one left out is named in ``rocky_off_peg``."""
        out: dict = {}
        for mk in markets:
            quote, k = m.key(mk.quote), m.key(mk.base)
            if quote not in ROCKY_PEGGED or k not in books:
                continue
            try:
                book = await rocky.order_book(mk.symbol, 100)
            except Exception as exc:  # noqa: BLE001
                log.warning("rocky book %s: %r", mk.symbol, exc)
                continue
            if (book.mid_price is None or book.best_bid.price >= book.best_ask.price
                    or self._stale_book("rocky", mk.symbol, book)):
                continue
            ref = self._elsewhere_usd(k, books, cc_usd, others, found, standing)
            if not ref or abs(book.mid_price / ref - 1) > PEGGED_BOOK_GAP:
                self.rocky_off_peg.append({"venue": "rocky", "symbol": mk.symbol, "mid": float(book.mid_price),
                                           "elsewhere_usd": r(ref, 8) if ref else None})
                log.info("rocky book %s: %s a %s against %s elsewhere, left out", mk.symbol, book.mid_price,
                         quote, r(ref, 6) if ref else None)
                continue
            bv = m.BookVenue("rocky", mk.symbol, tuple((lv.price, lv.size) for lv in book.bids),
                             tuple((lv.price, lv.size) for lv in book.asks), Decimal(1), m.BOOK_TAKER_FEE["rocky"])
            self.rocky_pegged.setdefault(k, {})[mk.symbol] = (bv, quote)
            out.setdefault(k, []).append({
                "symbol": mk.symbol, "quote": quote, "price_usd": book.mid_price,
                "depth_usd": self._depth_backed("rocky", mk.symbol, book, k, quote, book.mid_price, Decimal(1)),
                "spread_bps": r((book.best_ask.price / book.best_bid.price - 1) * 10_000, 2)})
        return out

    async def _rocky_read(self, rocky, books, cc_usd, usdcx_usd, others=(), standing=()) -> tuple[dict, dict, float | None]:
        tickers = {t.symbol: t for t in await rocky.tickers()}
        markets = await rocky.markets()
        # A dollar token is worth its peg here, not its price in Canton's pools: valuing USDC.B at
        # its pool premium (0.28% on 2026-10-04) made a CBTC trip through Rocky's USDC.B book look
        # like $150 per $100K when the same books at par lost $128. Off its peg by more than 1% (the
        # dollar routes' guard), USDC.B is its pool price here too, not $1.
        usdcb = m.weighted_usd([(self._venue_usd(v, p, cc_usd), m.amm_depth_usd(p, cc_usd))
                                for v, p in books.get("USDC.B", {}).items()])
        par = usdcb is None or abs(usdcb - 1) <= Decimal("0.01")
        quote_usd = {q: (usdcx_usd if k == USDCX else Decimal(1) if par else usdcb) for q, k in ROCKY_QUOTES.items()}
        if not par and not self.guards.dollar("rocky", "USDC.B", float(usdcb), [
                mk.symbol for mk in markets if ROCKY_QUOTES.get(m.key(mk.quote)) == "USDC.B" and m.key(mk.base) in books]):
            quote_usd = {q: x for q, x in quote_usd.items() if ROCKY_QUOTES[q] != "USDC.B"}
        found: dict = {}
        kept: dict = {}
        tried = failed = 0
        for mk in markets:  # every dollar-quoted book of a token we price (CC's: ``_rocky_cc``)
            quote, k = m.key(mk.quote), m.key(mk.base)
            if quote not in quote_usd or k not in books:
                continue
            tried += 1
            try:  # one book that does not answer is left out, not every Rocky book
                book = await rocky.order_book(mk.symbol, 100)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                self._book_unread("rocky", mk.symbol)
                log.warning("rocky book %s: %r", mk.symbol, exc)
                continue
            if book.mid_price is None:
                continue
            # a crossed book is no market, as Temple's and Kora's already were (Rocky's was walked as is)
            if book.best_bid.price >= book.best_ask.price or self._stale_book("rocky", mk.symbol, book):
                failed += 1
                self._book_unread("rocky", mk.symbol)
                if book.best_bid.price >= book.best_ask.price:
                    log.warning("rocky book %s: crossed, left out", mk.symbol)
                continue
            self.watch.note("rocky", mk.symbol, book, time.time())
            bv = m.BookVenue("rocky", mk.symbol, tuple((lv.price, lv.size) for lv in book.bids),
                             tuple((lv.price, lv.size) for lv in book.asks), quote_usd[quote],
                             m.BOOK_TAKER_FEE["rocky"])
            kept.setdefault(k, {})[mk.symbol] = (bv, ROCKY_QUOTES[quote])
            found.setdefault(k, []).append({
                "symbol": mk.symbol, "quote": ROCKY_QUOTES[quote],
                "price_usd": book.mid_price * quote_usd[quote],
                "depth_usd": self._depth_backed("rocky", mk.symbol, book, k, ROCKY_QUOTES[quote],
                                                book.mid_price, quote_usd[quote]),
                "spread_bps": r((book.best_ask.price / book.best_bid.price - 1) * 10_000, 2)})
        if tried and not found:  # every book failed or one-sided: Rocky was not read, not "priced"
            raise ValueError(f"no usable book ({failed} of {tried} failed)")
        self._moving("rocky")
        # the books quoted in a pegged dollar token (USDM1): a token's market on Rocky at $1 a unit, never
        # a route (they stay out of ``kept``). A failure here leaves them out, not Rocky
        try:
            pegged = await self._rocky_pegged(rocky, markets, books, cc_usd, others, found, standing)
        except Exception as exc:  # noqa: BLE001
            log.warning("rocky pegged books: %r", exc)
            pegged, self.rocky_pegged = {}, {}
        at_peg = {x["symbol"] for bs in pegged.values() for x in bs}
        for k, bs in pegged.items():
            found.setdefault(k, []).extend(bs)
        for _, sym in self.guards.prices([("rocky", b["symbol"], k, float(b["price_usd"]), float(b["depth_usd"]))
                                          for k, bs in found.items() for b in bs], self._beside(books, usdcx_usd, *others)):
            log.warning("rocky %s: its price is neither its last one nor the other venues': left out", sym)
            found = {k: left for k, bs in found.items() if (left := [b for b in bs if b["symbol"] != sym])}
            for held in kept.values():
                held.pop(sym, None)
        # a token's depth on Rocky is every one of its books (CBTC: a USDCx and a USDC.B book, each
        # ~$35M within 1%, only the deeper one counted before 2026-10-14); the deepest is named
        out: dict = {k: _over_books(bs) for k, bs in found.items()}
        # Volume per market from Rocky's own hourly candles while they are fresh; a market without one
        # takes its 24h ticker's figure only above 0, else its volume is unknown, not $0. On 2026-11-30
        # the ticker read "0" on every market and left out CC-USDCX and CBTC-USDM1: with the candles an
        # hour stale Rocky read $0.00 traded, and a market with candles but no ticker row was not counted.
        volume, known, unknown = Decimal(0), False, []
        books_usd: dict[str, float] = {}
        fresh = time.time() - self.rocky_candles.get("t", 0) <= VOLUME_MAX_AGE_S
        candles = self.rocky_candles.get("markets", {}) if fresh else {}
        closes = self.rocky_candles.get("last", {}) if fresh else {}
        uncounted = self.rocky_candles.get("uncounted", ())  # at any age: the ticker is the same counter
        for mk in markets:  # volume over every book, a CBTC-quoted one through the CBTC price
            t, quote, k = tickers.get(mk.symbol), m.key(mk.quote), m.key(mk.base)
            q_usd = quote_usd.get(quote) or (Decimal(str(out[quote]["price_usd"])) if quote in out else None)
            if mk.symbol in at_peg:  # read this tick and within 1% of the token's price elsewhere
                q_usd = Decimal(1)
            elif not q_usd and quote in m.STABLES and k in out:
                # a dollar token we price no Rocky book in (USDM1: CBTC/USDM1 from 23 Oct 2026, $1.4M
                # missed that week) counts at $1 while the book's own last price puts it within 1% of
                # the peg; its Canton pool price is no guide (USDM1's pool sat untraded for days). The
                # last price is the ticker's, else the last candle's close (no ticker row on 2026-11-30)
                last = (t.last_price if t is not None else None) or closes.get(mk.symbol)
                if last:
                    implied = Decimal(str(out[k]["price_usd"])) / last
                    q_usd = Decimal(1) if abs(implied - 1) <= Decimal("0.01") else None
            if not q_usd:  # a quote token we cannot value: not counted
                continue
            if mk.symbol in candles:  # its own candles
                turnover = candles[mk.symbol]
            elif t is not None and t.turnover_24h and mk.symbol not in uncounted:  # else the ticker, above 0
                turnover = t.turnover_24h
            else:
                unknown.append(mk.symbol)
                continue
            known = True
            volume += turnover * q_usd
            books_usd[mk.symbol] = float(turnover * q_usd)
            if k in out:
                out[k]["volume_24h_usd"] = r((out[k].get("volume_24h_usd") or 0) + float(turnover * q_usd), 2)
        if unknown:
            log.warning("rocky volume unknown for %s: no fresh candle and no ticker figure above 0", unknown)
        self.fresh["rocky"] = int(time.time())
        self.rocky_books = books_usd
        self.rocky_unknown = sorted(unknown)
        return {k: {"rocky": v} for k, v in out.items()}, kept, (float(volume) if known or not unknown else None)

    async def _rocky_cc(self, usdcx_usd) -> m.BookVenue | None:
        """Rocky's CC-USDCX book (15 levels and about $1.8K a side on 2026-11-30), which joins every CC/USDCx
        comparison and the CC price by its depth as Temple's and Kora's do (``m.CCBook``). It is read
        apart from ``_rocky_spot``, which needs the CC price this book is part of, and it fails alone:
        Rocky's other books are read and judged there. ``_rocky_spot`` left it out of everything (it
        reads only tokens with a CC pool, and CC is none)."""
        self.rocky_cc_book = False
        rocky = await self._venue("rocky")
        if rocky is None:
            return None

        async def read():
            mk = next((x for x in await rocky.markets() if m.key(x.base) == CC and m.key(x.quote) == USDCX), None)
            return (mk, await rocky.order_book(mk.symbol, 100)) if mk is not None else None
        try:
            got = await _within(read(), READ_S, "rocky CC book")
        except Exception as exc:  # noqa: BLE001
            log.warning("rocky CC book: %r", exc)
            return None
        if got is None:
            return None
        mk, book = got
        if book.mid_price is None:  # a side empty: no market to compare
            return None
        if book.best_bid.price >= book.best_ask.price:  # a crossed book is no market
            log.warning("rocky book %s: crossed, left out", mk.symbol)
            return None
        if self._stale_book("rocky", mk.symbol, book):
            return None
        self.watch.note("rocky", mk.symbol, book, time.time())
        if self.watch.since("rocky", time.time()):  # said once, by ``_rocky_read``
            return None
        # its sides that show more than exists are noted for pools.json, as Temple's and Kora's are
        self._depth_backed("rocky", mk.symbol, book, CC, USDCX, book.mid_price, usdcx_usd)
        self.rocky_cc_book = True
        return m.BookVenue("rocky", mk.symbol, tuple((lv.price, lv.size) for lv in book.bids),
                           tuple((lv.price, lv.size) for lv in book.asks), usdcx_usd, m.BOOK_TAKER_FEE["rocky"])

    def _stale_book(self, venue: str, symbol: str, book) -> bool:
        """Whether ``book``'s own time, as its venue stamped it, is over ``BOOK_MAX_AGE_S`` old: then it is
        named in summary.json ``stale_feeds`` and logged, and the caller leaves it out as it would a book
        that failed. A frozen book walked as live is the frozen Pool Party feed's bug again. A book with
        no stamp of the venue's own carries the time of the read and is never stale."""
        ts = getattr(book, "timestamp", None)
        if not isinstance(ts, datetime):
            return False
        age = time.time() - ts.timestamp()
        if age <= BOOK_MAX_AGE_S:
            return False
        self.stale_feeds[f"{venue}:{symbol}"] = int(ts.timestamp())
        log.warning("%s book %s: stamped %s by the venue, %.0f min old: left out", venue, symbol,
                    ts.isoformat(timespec="seconds"), age / 60)
        return True

    def _moving(self, venue: str) -> None:
        """Raises when every book of ``venue`` has stood still for over an hour (feed_watch.py): the venue is then
        out as one whose read failed, and ``stale_feeds`` says since when."""
        if since := self.watch.since(venue, time.time()):
            self.stale_feeds[venue] = since
            raise ValueError(f"books unchanged since {datetime.fromtimestamp(since, UTC):%Y-%m-%d %H:%M} UTC "
                             f"(limit {feed_watch.STILL_S // 60} min)")

    async def _temple_spot(self, books, usdcx_usd) -> tuple[dict, dict, dict | None, m.BookVenue | None]:
        """Temple's books (in USDC since 29 Dec 2026, in USDCx before, and those quoted in a token that has a
        dollar book of its own there, such as cSOL/SBC), in the same shape as Rocky's, plus its CC quote for the premium and its CC book, which joins every CC/USDCx comparison (``m.CCBook``).

        Needs TEMPLE_API_KEY; without it Temple stays volume-only (settled volume needs no key).
        Volume is not taken from here: the keyless settled-volume route already counts it.

        A token with no CC pool anywhere is read too: BETH/USDCx, listed on 19 Oct 2026, traded $18.1M in
        23-29 Oct (12% of Temple's volume) and was in no file while only pooled tokens were read.
        """
        temple = await self._venue("temple")
        self.temple_priced = self.temple_cc_book = False
        self.temple_read = set()
        self.temple_two = None
        self.usdc_par = True
        if temple is None or not (temple.has_key or temple_routes.ON):
            return {}, {}, None, None
        try:  # every book within one limit: past it, Temple is not read this tick, as when it errors
            return await _within(self._temple_read(temple, usdcx_usd), TEMPLE_READ_S, "temple books")
        except Exception as exc:  # noqa: BLE001
            self.temple_priced = self.temple_cc_book = False
            self.temple_error = f"{type(exc).__name__}: {exc}"[:200]  # a key that stops working is seen
            self._drop("temple", exc)
            return {}, {}, None, None

    async def _temple_read(self, temple, usdcx_usd) -> tuple[dict, dict, dict | None, m.BookVenue | None]:
        found: dict[str, list[dict]] = {}
        kept: dict[str, dict[str, m.BookVenue]] = {}
        cc, cc_book, errors, read, levels, near = None, None, [], [], {}, {}
        # its books by the keyed route and the public one, each held against the other (temple_routes.py; off until the
        # two were compared on the server)
        two = temple_routes.Routes(temple, load_json(self.state / "temple_routes.json", {}), BOOK_MAX_AGE_S) if temple_routes.ON else None

        async def ask(symbol: str):
            """One market's book, or None: closed, a side empty, or left out with its reason in ``errors``."""
            book = None
            for attempt in range(0 if two else 2):  # one book that fails is asked again, then left out alone (one
                try:                  # 502 dropped every Temple book, its CC book included)
                    book = await temple.order_book(symbol, 0)  # every level: 200 a side cut large sizes short
                    break
                except Exception as exc:  # noqa: BLE001
                    if TEMPLE_CLOSED in str(exc):  # listed still, closed (its USDCx books since 29 Dec 2026):
                        break                      # no failed read; one that trades anyway is ``_temple_unread``
                    if attempt:
                        self._book_unread("temple", symbol)
                        errors.append(f"{symbol}: {type(exc).__name__}: {exc}"[:120])
                    elif "429" in str(exc):
                        await asyncio.sleep(TEMPLE_WAIT_S)
            if two:
                try:
                    book = await two.book(symbol)
                except Exception as exc:  # noqa: BLE001
                    self._book_unread("temple", symbol)
                    errors.append(f"{symbol}: {type(exc).__name__}: {exc}"[:120])
            if book is None or book.mid_price is None:
                if book is not None:
                    self._book_state("temple", symbol, _side_empty(book))
                return None
            if book.best_bid.price >= book.best_ask.price:  # a crossed book is no market
                self._book_unread("temple", symbol)
                errors.append(f"{symbol}: crossed book")
                return None
            if self._stale_book("temple", symbol, book):  # a frozen book is no market either
                self._book_unread("temple", symbol)
                errors.append(f"{symbol}: book stamped over {BOOK_MAX_AGE_S // 60} min ago")
                return None
            self.watch.note("temple", symbol, book, time.time())
            levels[symbol] = max(len(book.bids), len(book.asks))
            return book

        async def settled(rows: list) -> list:
            """The books just asked for; those that were thin, or not the same by both routes, as read again (``Routes.again``)."""
            if two:
                rows = [(t, k, q, await two.again(t.symbol, book)) for t, k, q, book in rows]
                levels.update({t.symbol: max(len(book.bids), len(book.asks)) for t, _, _, book in rows})
            return rows

        # each token's USDC book first, its USDCx one only where that was not read: Temple still lists the
        # pairs it closed on 29 Dec 2026, and asked for all of them it answers "too many requests" (HTTP 429)
        listed = [(t, m.key(b), m.key(q)) for t in await (two or temple).tickers() for b, _, q in [t.symbol.partition("/")]]
        self.guards.listed("temple", {t.symbol: t.symbol for t, _, _ in listed})
        for t, k, q in sorted((x for x in listed if x[2] in TEMPLE_DOLLARS), key=lambda x: x[2] == USDCX):
            if any(k == have for _, have, _, _ in read):
                continue
            if (book := await ask(t.symbol)) is not None:
                read.append((t, k, q, book))
        read = await settled(read)
        # USDC is worth USDCx, the same dollar, while the two trade within 1% of each other: on Temple's
        # USDC/USDCx book with $1K or more near its mid, else by CoinGecko's prices of both, else par. Past
        # that its books are valued at that rate and count as nothing but USDC (``m.COUNTS_AS``).
        usdc = next((b.mid_price for _, k, q, b in read if k == "USDC" and q == USDCX
                     and m.book_depth_usd(b.bids, b.asks, b.mid_price, usdcx_usd) >= MIN_MARKET_USD),
                    self.usdc_usd / usdcx_usd if self.usdc_usd else Decimal(1))
        self.usdc_par = abs(usdc - 1) <= Decimal("0.01")
        # outside $0.90 to $1.10 it is no dollar: nothing is valued through it (``guards.Guards.dollar``)
        if not self.usdc_par and not self.guards.dollar("temple", "USDC", float(usdc * usdcx_usd), [t.symbol for t, _, q, _ in read if q == "USDC"]):
            read = [x for x in read if x[2] != "USDC"]
        # what a quote token is worth, and the dollars its own book here trades within 1%
        worth: dict[str, Decimal] = {}
        way: dict[str, Decimal] = {}

        def keep(symbol: str, k: str, q: str, book, quote_usd: Decimal) -> tuple[dict, m.BookVenue]:
            depth = self._depth_backed("temple", symbol, book, k, q, book.mid_price, quote_usd)
            near[symbol] = float(depth)
            info = {"symbol": symbol, "quote": q, "price_usd": r(book.mid_price * quote_usd, 8),
                    "depth_usd": r(min(depth, way.get(q, depth)), 2),
                    "spread_bps": r((book.best_ask.price / book.best_bid.price - 1) * 10_000, 2),
                    "volume_24h_usd": None}
            bv = m.BookVenue("temple", symbol, tuple((lv.price, lv.size) for lv in book.bids),
                             tuple((lv.price, lv.size) for lv in book.asks), quote_usd,
                             m.BOOK_TAKER_FEE["temple"])
            self.temple_read.add(symbol)
            if k != CC:
                found.setdefault(k, []).append(info)
                kept.setdefault(k, {})[symbol] = bv
            return info, bv

        for t, k, q, book in read:
            quote_usd = usdcx_usd if q == USDCX or self.usdc_par else usdc * usdcx_usd
            if self._off_market("temple", t.symbol, k, book.mid_price * quote_usd):
                errors.append(f"{t.symbol}: unchanged for over {feed_watch.QUIET_S // 60} min and off the other venues' price")
                continue
            info, bv = keep(t.symbol, k, q, book, quote_usd)
            if k == CC:
                if q == USDCX or self.usdc_par:  # off its peg, a book in USDC is no CC/USDCx market
                    cc, cc_book = info, bv
                continue
            worth[k], way[k] = book.mid_price * quote_usd, Decimal(str(info["depth_usd"]))
        for q in [q for q in worth if m.is_dollar(q)]:  # one that is no dollar now turns nothing into dollars
            quoted = [t.symbol for t, k, x in listed if x == q and k != CC and q not in TEMPLE_DOLLARS]
            if not self.guards.dollar("temple", q, float(worth[q]), quoted):
                way.pop(q)
        # then the books quoted in a token that has such a dollar book here (cSOL/SBC, open since 8 Dec 2026 and in
        # no figure of ours until 30 Dec: most of cSOL's depth): worth that book's mid, and as deep as the thinner
        # of the two, since a trade against USDC is an order on each. As Kora's trUSD books (``_clob_read``)
        cross = []
        for t, k, q in listed:
            if q in TEMPLE_DOLLARS or k == CC or way.get(q, Decimal(0)) < MIN_MARKET_USD:
                if q not in TEMPLE_DOLLARS and k != CC and any(have == q for _, have, _ in listed):  # there is such a book, and it is empty,
                    self._book_state("temple", t.symbol, f"in {t.symbol.partition('/')[2]}")  # too thin or not usable (SBC/USDC, case d1)
                continue
            if (book := await ask(t.symbol)) is not None:
                cross.append((t, k, q, book))
        for t, k, q, book in await settled(cross):
            if not self._off_market("temple", t.symbol, k, book.mid_price * worth[q]):
                keep(t.symbol, k, q, book, worth[q])
        self._moving("temple")
        if two:
            two.said(self.guards)
            for note in two.notes:
                log.info("temple by two routes: %s", note)
            write_json(self.state / "temple_routes.json", two.state)
            self.temple_two = two
        self.guards.levels("temple", levels, near)
        self.infos["temple"] = found
        out = {k: {"temple": {**_over_books(bs), "volume_24h_usd": None}} for k, bs in found.items()}
        # USDC's own book prices no token: on 29 Dec 2026 it alone still answered, and Temple passed for read
        self.temple_priced, self.temple_cc_book = bool(set(out) - {"USDC"}), cc_book is not None
        now = int(time.time())
        if self.temple_priced:  # the keyed read, stamped apart from the keyless settled volume
            self.sources["temple_book"] = now
        if self.temple_cc_book:  # the deepest CC/USDCx market: without it CC is priced by the pools
            self.sources["temple_cc_book"] = now
        self.temple_error = "; ".join(errors)[:200] or None
        return out, kept, cc, cc_book

    async def _clob_spot(self, name: str, books, usdcx_usd) -> tuple[dict, dict, m.BookVenue | None]:
        """A public order book's dollar books (Kora's, Edel's: ``CLOB``), in Temple's shape, plus its CC/USDCx
        book, which joins every CC/USDCx comparison and the CC price as Temple's does (``m.CCBook``).

        Each book takes the taker fee the venue states for that market (Kora: 2.5 bps on all seven,
        2026-11-23; Edel: 2.5 bps, 5 on EDELx, 2026-12-15); ``model.BOOK_TAKER_FEE[name]`` stands in only
        for a market that states none. Books quoted in anything but a dollar token (Kora's CBTC-eXAU,
        cETH-eXAU, closed since) are left out of our routes, depth and prices. The
        venue's own 24h volume is read into ``self.clob_volume[name]`` and counted only under its switch
        (``_volume_published``).
        """
        self.clob_cc_book[name] = False
        self.clob_volume[name] = {}
        self.clob_missing[name] = []
        self.clob_rules[name] = {}
        self.halted.pop(name, None)
        venue = await self._venue(name)
        if venue is None:
            return {}, {}, None
        try:
            return await _within(self._clob_read(name, venue, usdcx_usd), READ_S, name)
        except Exception as exc:  # noqa: BLE001
            self.clob_cc_book[name], self.clob_volume[name], self.clob_missing[name] = False, {}, []
            self._drop(name, exc)
            return {}, {}, None

    async def _clob_read(self, name: str, venue, usdcx_usd) -> tuple[dict, dict, m.BookVenue | None]:
        markets = await venue.markets()
        fees = await venue.taker_fees()
        if hasattr(venue, "order_rules"):
            try:  # its taker delay and order caps, for its page (Kora, 4 Dec 2026): unread, the books still count
                self.clob_rules[name] = await venue.order_rules()
            except Exception as exc:  # noqa: BLE001
                log.warning("%s: order rules not read: %r", name, exc)
        found: dict[str, list[dict]] = {}
        kept: dict[str, dict[str, m.BookVenue]] = {}
        cc_book, cc_depth, errors, tried, levels, near = None, Decimal(0), [], 0, {}, {}
        self.guards.listed(name, {mk.symbol: mk.symbol for mk in markets})
        # what a quote token is worth, and the dollars its own market here trades within 1%. trUSD is worth
        # the mid of the venue's own book of it, so its books are read first: what a sale there really
        # becomes, never $1 by its name. With no such market this tick (or under $1K in it) there is no way
        # from trUSD to a dollar on the venue, and its trUSD books are not read, which the site then says
        worth = {USDCX: usdcx_usd, **({"USDC": usdcx_usd} if self.usdc_par else {})}
        way: dict[str, Decimal] = {}
        listed = [(mk, m.key(mk.base), m.key(mk.quote)) for mk in markets if mk.is_trading]
        for mk in markets:
            if not mk.is_trading:
                self._book_state(name, mk.symbol, "halted")
        if markets and not listed:  # 30 Dec 2026, 12:01 UTC: Kora halted all nine of its markets and went on
            # answering; the site showed it as priced, with no price of its in anything and nothing said. The
            # venue was read, so its own 24h volume stands; since when: the last time a book of its moved here
            self.halted[name] = (self.watch.state.get(name) or {}).get("moved") or int(time.time())
            log.warning("%s: every one of its %d markets is halted", name, len(markets))
        for mk, k, q in sorted((x for x in listed if x[2] in CLOB_QUOTES),
                               key=lambda x: (x[1] not in m.OWN_DOLLARS, CLOB_QUOTES.index(x[2]))):
            tried += 1
            if mk.symbol in self.guards.books_out().get(name, ()):  # its quote token is no dollar now: named with that
                continue
            if q not in worth:
                self._book_unread(name, mk.symbol)
                errors.append(f"{mk.symbol}: no dollar price for {mk.quote}")
                continue
            try:  # one book that fails is left out alone, not every book of the venue
                book = await venue.order_book(mk.symbol)
            except Exception as exc:  # noqa: BLE001
                if CLOB_NOT_OPEN in str(exc):  # no failed read; one that trades all the same is named (``_traded_unread``)
                    continue
                self._book_unread(name, mk.symbol)
                errors.append(f"{mk.symbol}: {type(exc).__name__}: {exc}"[:120])
                continue
            if book.mid_price is None:  # a side empty: no market to compare
                self._book_state(name, mk.symbol, _side_empty(book))
                continue
            if book.best_bid.price >= book.best_ask.price:  # a crossed book is no market
                self._book_unread(name, mk.symbol)
                errors.append(f"{mk.symbol}: crossed book")
                continue
            if self._stale_book(name, mk.symbol, book):  # its stamp over 10 min old: a frozen book
                self._book_unread(name, mk.symbol)
                errors.append(f"{mk.symbol}: book stamped over {BOOK_MAX_AGE_S // 60} min ago")
                continue
            self.watch.note(name, mk.symbol, book, time.time())
            levels[mk.symbol] = max(len(book.bids), len(book.asks))
            if self._off_market(name, mk.symbol, k, book.mid_price * worth[q]):
                errors.append(f"{mk.symbol}: unchanged for over {feed_watch.QUIET_S // 60} min and off the other venues' price")
                continue
            fee = self.guards.fee(name, mk.symbol, mk.symbol, fees.get(mk.symbol, m.BOOK_TAKER_FEE[name]), mk.symbol in fees)
            if fee is None:
                fee = m.BOOK_TAKER_FEE[name]
            depth = self._depth_backed(name, mk.symbol, book, k, q, book.mid_price, worth[q])
            near[mk.symbol] = float(depth)
            bv = m.BookVenue(name, mk.symbol, tuple((lv.price, lv.size) for lv in book.bids),
                             tuple((lv.price, lv.size) for lv in book.asks), worth[q], fee)
            if k == CC:  # one CC book a venue, the deeper: another that trades is named as not read
                if q not in m.OWN_DOLLARS and (cc_book is None or depth > cc_depth):
                    cc_book, cc_depth = bv, depth
                continue
            if k in m.OWN_DOLLARS and depth >= MIN_MARKET_USD and self.guards.dollar(
                    name, k, float(book.mid_price * worth[q]), [x.symbol for x, _, quote in listed if quote == k]):
                worth.setdefault(k, book.mid_price * worth[q])
                way[k] = way.get(k, Decimal(0)) + depth
            # a book against trUSD weighs what the thinner of the two trades within 1%, the book or trUSD's
            # own, as a pool of two other tokens does (``_with_other_pools``)
            found.setdefault(k, []).append({
                "symbol": mk.symbol, "quote": q, "price_usd": book.mid_price * worth[q],
                "depth_usd": min(depth, way.get(q, depth)),
                "spread_bps": r((book.best_ask.price / book.best_bid.price - 1) * 10_000, 2)})
            kept.setdefault(k, {})[mk.symbol] = bv
        out = {k: {name: {**_over_books(bs), "volume_24h_usd": None}} for k, bs in found.items()}
        if tried and not out and cc_book is None:  # every book failed or one-sided: the venue was not read
            raise ValueError(f"no usable book ({'; '.join(errors)[:200]})")
        if name not in self.halted:
            self._moving(name)
        self.guards.levels(name, levels, near)
        self.infos[name] = found
        for e in errors:
            log.warning("%s book %s", name, e)
        try:  # its own dollar figure per market, kept apart (``_volume_published``)
            vols = await venue.volumes_usd()
            # a figure in USDCx (Edel's ``unit``) at our USDCx price; Kora's is in dollars already
            got = {s: float(v["usd"]) * (float(usdcx_usd) if m.key(v.get("unit") or "") == USDCX else 1.0)
                   for s, v in vols.items() if v["usd"] is not None and not v["stale"]}
            # a market whose figure the venue marks stale (or sends none) is left out of the total, which then
            # says so: it was a partial sum published as the whole (adapters audit, 30 Nov 2026)
            listed = {mk.symbol for mk in markets if mk.is_trading} | set(vols)
            # a market the venue sends no figure for, and does not call stale, whose own trade list has no
            # trade in the last 24h traded nothing: 0, not unknown (Kora's eXAU-trUSD, listed 3 Dec 2026 ~12:09
            # UTC with no trade yet, made the whole total read as partial). A trade list that fails to read
            # leaves the market missing.
            day_ago = time.time() - 86_400
            for s in sorted(listed - set(got)):
                if (vols.get(s) or {}).get("stale"):
                    continue
                try:
                    last = await venue.newest_trade_at(s)
                except Exception as exc:  # noqa: BLE001
                    log.warning("%s trades %s: %r", name, s, exc)
                    continue
                if last is None or last.timestamp() < day_ago:
                    got[s] = 0.0
            self.clob_volume[name] = got
            self.clob_missing[name] = sorted(listed - set(got))
        except Exception as exc:  # noqa: BLE001
            log.warning("%s volume: %r", name, exc)
        for k, v in out.items():  # over every book of the token here
            v[name]["volume_24h_usd"] = self._books_volume(name, found[k])
        self.clob_cc_book[name] = cc_book is not None
        self.fresh[name] = int(time.time())
        return out, kept, cc_book

    def _metal(self, base: str, index: Decimal | None, now: int) -> Decimal | None:
        """Ekiden's index for a metal as its spot price, or None: market closed, no index, or an index
        that has not moved for ``METAL_STILL_MAX_S`` while the market trades."""
        if not index:
            return None
        last = self.metal_seen.get(base)
        if last is None or last[0] != index:
            self.metal_seen[base] = last = (index, now)
        if not m.metals_open(now) or now - last[1] > METAL_STILL_MAX_S:
            return None
        self.metal_spot[base] = index
        return index

    async def _perps(self, gecko, cc_usd, now: int | None = None) -> list[dict]:
        """Every perp market on Rocky, those of Ekiden's two versions and Canborsa's markets that traded or hold open interest
        (``_canborsa_perps``), each with its basis to an outside spot price where there is one."""
        rows = []
        now = now or int(time.time())
        self.metal_spot = {}

        def spot(base: str):
            if base == "CC":
                return float(cc_usd)
            if base in METALS:  # only Ekiden lists them; its own index, below
                return None
            return _gecko_usd(gecko, PERP_SPOT.get(base, ""), now)

        rocky = await self._venue("rocky_perp")
        if rocky is not None:
            async def read_rocky() -> list[dict]:
                markets = {mk.symbol: mk for mk in await rocky.markets()}
                read = []  # kept only once the whole read succeeds: a failure halfway shows the venue down
                tickers = await rocky.tickers()
                if not tickers:  # an empty answer is no reading: its markets were gone from the site, unsaid
                    raise ValueError("no tickers returned")
                for t in tickers:
                    mk = markets.get(t.symbol)
                    if mk is None:
                        continue
                    book = await rocky.order_book(t.symbol, 20)
                    bid, ask = book.best_bid, book.best_ask
                    # a crossed or frozen book gives no top of book (Rocky's perp books were not checked)
                    if bid and ask and bid.price >= ask.price:
                        log.warning("rocky_perp book %s: crossed, no bid or ask taken", t.symbol)
                        bid = ask = None
                    elif self._stale_book("rocky_perp", t.symbol, book):
                        bid = ask = None
                    read.append(self._perp_row("rocky_perp", t.symbol, mk.base, mk.quote or "?", t.last_price,
                                               None, None, None, None, t.turnover_24h, bid, ask,
                                               spot(mk.base), None))
                return read
            try:
                rows += await _within(read_rocky(), READ_S, "rocky perps")
                self.fresh["rocky_perp"] = int(time.time())
            except Exception as exc:  # noqa: BLE001
                self._drop("rocky_perp", exc)
        self.ekiden_unread = []
        ekiden = await self._venue("ekiden")
        if ekiden is not None:
            async def read_version(version: str | None, adapter) -> list[tuple]:
                if version is not None:
                    adapter = await ekiden.ready(version)
                # its funding rate is per its own interval, in minutes (10 on every market on 2026-11-30;
                # ekiden.py): read with its markets each tick, unknown (null) when that read fails
                interval: dict[str, int] = {}
                try:
                    interval = {mk.symbol: mk.funding_interval_minutes * 60 for mk in await adapter.markets()
                                if mk.funding_interval_minutes and mk.funding_interval_minutes > 0}
                except Exception as exc:  # noqa: BLE001
                    log.warning("ekiden funding intervals: %r", exc)
                tickers = await adapter.tickers()
                if not tickers:
                    raise ValueError("no tickers returned")
                # kept only once the version's whole read succeeds, as Rocky's perps are
                return [(version, t, await adapter.order_book(t.symbol, 200), interval.get(t.symbol)) for t in tickers]

            # both of its exchanges, each failing alone: V2 first, whose index prices gold and silver
            versions = getattr(ekiden, "versions", None) or {None: ekiden}
            got = await asyncio.gather(*(_within(read_version(v, a), READ_S, f"ekiden {v or ''}".strip())
                                         for v, a in versions.items()), return_exceptions=True)
            failed = {v: x for v, x in zip(versions, got, strict=True) if isinstance(x, BaseException)}
            for v, exc in failed.items():
                log.warning("ekiden %s: %r", v or "", exc)
                if v is not None:
                    ekiden.lost(v)
            if len(failed) == len(versions):
                self._drop("ekiden", next(iter(failed.values())))
            else:
                self.ekiden_unread = [v for v in versions if v in failed]
                self.fresh["ekiden"] = int(time.time())
            for v, xs in zip(versions, got, strict=True):
                if v not in failed:
                    self.guards.listed("ekiden", {t.symbol: t.symbol for _, t, _, _ in xs}, v or "")
            metals: dict[str, Decimal | None] = {}
            for version, t, book, interval_s in (x for xs in got if not isinstance(xs, BaseException) for x in xs):
                base, _, quote = t.symbol.partition("-")
                if base in METALS and base not in metals:
                    metals[base] = self._metal(base, t.index_price, now)
                # a market nobody traded in the 24 hours or holds a position in is no row, as Canborsa's
                if version is not None and not t.turnover_24h and not t.open_interest:
                    continue
                # dollars resting within 1% of mid, the quote token counted at $1 like turnover; a
                # crossed or frozen book measures nothing (Ekiden's was not checked before 30 Nov 2026)
                name = " ".join(filter(None, (version, t.symbol)))
                usable = bool(book.mid_price) and book.best_bid.price < book.best_ask.price
                if book.mid_price and not usable:
                    log.warning("ekiden book %s: crossed, no depth taken", name)
                usable = usable and not self._stale_book("ekiden", name, book)
                depth = m.book_depth_usd(book.bids, book.asks, book.mid_price, Decimal(1)) if usable else None
                # gold and silver are measured against Ekiden's own index, which its mark follows: a
                # basis of 0.00% there is the same number twice, not a market (1 Dec 2026). The index
                # still prices eXAU and eXAG elsewhere; this row shows no basis
                ref = None if base in METALS else spot(base)
                rows.append(self._perp_row("ekiden", t.symbol, base, quote, t.last_price, t.mark_price,
                                           t.index_price, t.funding_rate, t.open_interest * t.mark_price,
                                           t.turnover_24h, t.best_bid, t.best_ask,
                                           float(ref) if ref is not None else None, depth,
                                           funding_interval_s=interval_s,
                                           category="commodity" if base in METALS else "crypto"))
                if version is not None:
                    rows[-1]["version"] = version
        rows += await self._canborsa_perps(spot)
        # a rate no exchange charges, or far from the market's own last one, is a change of units, not a rate
        for venue, part in sorted({(x["venue"], x.get("version") or "") for x in rows}):
            mine = {_perp_market(x): x for x in rows if (x["venue"], x.get("version") or "") == (venue, part) and x["funding_rate_1h"] is not None}
            for k in self.guards.funding(venue, {k: x["funding_rate_1h"] for k, x in mine.items()}, part):
                mine[k]["funding_reported_1h"] = mine[k]["funding_rate_1h"]  # as turnover_reported_usd: only while it is held
                mine[k]["funding_rate"] = mine[k]["funding_rate_1h"] = None
        return sorted(rows, key=lambda x: -(x["turnover_24h_usd"] or 0))

    async def _canborsa_perps(self, spot) -> list[dict]:
        """Canborsa's perp markets from its open API's tickers (documented since December 2026), after
        Ekiden so gold and silver take this tick's spot index. Every market that traded or held open
        interest in the last 24 hours is a row, whatever its dollar token or asset (crypto, stocks,
        indices, commodities, FX), plus ``CANBORSA_PERPS`` always; the other listed markets have no
        trade and no position, and add $0 to its volume. Price, bid and ask are what it quotes an order
        (its index plus the market's markup); funding is its rate per settlement period (one hour); 24h
        volume and open interest are its own USD figures. Basis only where an outside spot price exists
        (``PERP_SPOT``, and gold and silver against Ekiden's index). Not published as depth: its book is
        the depth of the venue it hedges on, moved to start at its bid and ask (its docs, "Order book"),
        and one order is capped at $20K to $50K of position size (``maxAmountUSD``), so the dollars
        "within 1%" would say nothing of what fills. Its 30-day volume over every market is kept for its
        row."""
        self.canborsa_30d = None
        canborsa = await self._venue("canborsa")
        if canborsa is None:
            return []
        try:
            async def read() -> tuple:
                return await canborsa.markets(), await canborsa.tickers()
            markets, tickers = await _within(read(), READ_S, "canborsa")
            if not tickers:
                raise ValueError("no tickers returned")
            self.guards.listed("canborsa", {t.symbol: t.symbol for t in tickers})
            category = {mk.symbol: CANBORSA_CATEGORY.get(mk.category, mk.category) or None for mk in markets}
            read_rows = []
            for t in sorted(tickers, key=lambda x: x.symbol):
                if t.symbol not in CANBORSA_PERPS and t.volume_24h_usd <= 0 and t.open_interest_usd <= 0:
                    continue
                base = CANBORSA_PERPS.get(t.symbol) or CANBORSA_BASE.get(t.base) or t.base.upper()
                ref = self.metal_spot.get(base) if base in METALS else spot(base)
                bid = BookLevel(t.bid, Decimal(0)) if t.bid else None  # only .price of a bid or ask is read
                ask = BookLevel(t.ask, Decimal(0)) if t.ask else None
                read_rows.append(self._perp_row(
                    "canborsa", t.symbol, base, CANBORSA_QUOTE.get(t.quote, t.quote.upper()), t.price, None,
                    t.index, t.funding_rate, t.open_interest_usd, t.volume_24h_usd, bid, ask,
                    float(ref) if ref is not None else None,
                    funding_interval_s=t.funding_hours * 3600 if t.funding_hours and t.funding_hours > 0 else None,
                    category=category.get(t.symbol)))
            # its markets are quoted in four dollar tokens, each counted at $1 like every perp turnover
            self.canborsa_30d = float(sum(mk.volume_30d for mk in markets))
            self.fresh["canborsa"] = int(time.time())
            return read_rows
        except Exception as exc:  # noqa: BLE001
            self._drop("canborsa", exc)
            return []

    @staticmethod
    def _perp_row(venue, symbol, base, quote, last, mark, index, funding, oi_usd, turnover,
                  bid, ask, spot_usd, depth=None, funding_interval_s: int | None = None,
                  category: str | None = "crypto") -> dict:
        """One perps.json row. ``funding_rate`` is the venue's rate per its own period, as published
        since October (bots read it); ``funding_interval_s`` is that period and ``funding_rate_1h`` the
        rate scaled linearly to one hour, both null when the period is unknown. Ekiden's rate is per 10
        minutes and Canborsa's per hour, so side by side in one column Ekiden read about 9x cheaper than
        it was (adapters audit, 30 Nov 2026). ``category`` is what the underlying is: crypto, stock,
        index, commodity (Canborsa's own word for each market; gold and silver on Ekiden), or null."""
        ref = mark if mark else last
        return {
            "venue": venue, "symbol": symbol, "base": base, "quote": quote,
            "last": r(last, 8), "mark": r(mark, 8), "index": r(index, 8),
            "spot_usd": r(spot_usd, 8),
            "basis": r(float(ref) / spot_usd - 1, 6) if spot_usd and ref else None,
            "funding_rate": r(funding, 8), "open_interest_usd": r(oi_usd, 2),
            "turnover_24h_usd": r(turnover, 2),
            "bid": r(bid.price, 8) if bid else None, "ask": r(ask.price, 8) if ask else None,
            "spread_bps": r((ask.price / bid.price - 1) * 10_000, 2) if bid and ask else None,
            "depth_1pct_usd": r(depth, 2) if depth is not None else None,
            "funding_interval_s": funding_interval_s or None,
            "funding_rate_1h": (r(Decimal(str(funding)) * 3600 / funding_interval_s, 8)
                                if funding is not None and funding_interval_s else None),
            "category": category,
        }

    def _venue_usd(self, venue: str, pool, cc_usd) -> Decimal:
        """A token in a CC pool, in dollars: what it fetches in USDCx on the same venue, through that
        venue's CC/USDCx market (the route inside the venue), or at the market CC price on a venue
        without one. Valued at the market CC price instead, every stablecoin read the pools' CC gap to
        Temple's book as a peg gap (+0.5 to +0.75% on 2026-10-14, the pools 54 bp under the book)."""
        return self.cc_at.get(venue, cc_usd) / pool.mid

    # === pools that stopped trading ========================================

    def _still_since(self, books, now: int) -> dict[str, int]:
        """Every pool read this tick against its reserves (a V7 pool against its price and what it holds) at the last read: since when each has stood
        still. Returns the pools that have stood still for ``STILL_POOL_S`` or more ("venue:A/B" ->
        since). A pool not read this tick keeps its record; one unseen for a day is forgotten."""
        seen = {f"{v}:{CC}/{k}": f"{p.cc_reserve}/{p.token_reserve}" for k, pools in books.items()
                for v, p in pools.items()}
        seen |= {self._other_key(o): o["mark"] for o in self.other_pools}
        for key, fp in seen.items():
            prev = self.pool_still.get(key)
            since = prev[1] if prev and prev[0] == fp else now
            self.pool_still[key] = [fp, since, now]
        self.pool_still = {k: v for k, v in self.pool_still.items() if now - v[2] <= 86400}
        return {k: self.pool_still[k][1] for k in seen if now - self.pool_still[k][1] >= STILL_POOL_S}

    @staticmethod
    def _other_key(o: dict) -> str:
        return f"{o['venue']}:{m.key(o['a'])}/{m.key(o['b'])}{o['tag']}"

    def _px(self, prices, k: str) -> Decimal | None:
        """Token ``k`` in dollars: ``prices`` holds every token but CC, whose price is the tick's own."""
        return self.cc_usd_last if k == CC else prices.get(k)

    def _mark_still(self, venue: str, k: str, pair: str, since: int, gap: Decimal, now: int) -> None:
        self.still[(venue, k)] = {"pair": pair, "since": since, "gap": r(gap, 6)}
        log.info("%s %s not trading: still since %s, %+.2f%% off the market", venue, pair,
                 datetime.fromtimestamp(since, UTC).strftime("%H:%M"), float(gap) * 100)

    def _still_cc_markets(self, cc_markets: dict, candidates: dict[str, int], usdcx_usd, now: int) -> dict:
        """CC/USDCx markets without the pools that stood still while CC moved: each still pool against
        the CC price of the other markets. With no other market to judge by, nothing is marked."""
        still = {v: p for v, p in cc_markets.items()
                 if not isinstance(p, m.CCBook) and f"{v}:{CC}/{USDCX}" in candidates}
        rest = {v: p for v, p in cc_markets.items() if v not in still}
        if not still or not rest:
            return cc_markets
        ref = m.cc_price_usd(rest, usdcx_usd)
        out = dict(cc_markets)
        for v, p in still.items():
            gap = p.mid * usdcx_usd / ref - 1
            if abs(gap) >= STILL_POOL_GAP:
                self._mark_still(v, USDCX, f"CC/{p.token}", candidates[f"{v}:{CC}/{USDCX}"], gap, now)
                out.pop(v)
        return out

    def _still_pools(self, books, candidates: dict[str, int], cc_usd, ob, now: int) -> None:
        """CC pools of other tokens that stood still: each against the token's price on the venues
        that did not (other pools, order books). A token priced nowhere else cannot be judged."""
        for k, pools in books.items():
            if k == USDCX:
                continue
            for v, p in pools.items():
                key = f"{v}:{CC}/{k}"
                if key not in candidates:
                    continue
                quotes = [(self._venue_usd(w, q, cc_usd), m.amm_depth_usd(q, cc_usd)) for w, q in pools.items()
                          if w != v and f"{w}:{CC}/{k}" not in candidates]
                quotes += [(Decimal(str(i["price_usd"])), Decimal(str(i["depth_usd"]))) for i in ob.get(k, {}).values()]
                ref = m.weighted_usd(quotes)
                if ref:
                    gap = self._venue_usd(v, p, cc_usd) / ref - 1
                    if abs(gap) >= STILL_POOL_GAP:
                        self._mark_still(v, k, f"CC/{p.token}", candidates[key], gap, now)

    def _still_others(self, candidates: dict[str, int], prices, now: int) -> None:
        """Pools of two other tokens that stood still while their price ratio left the market's."""
        for o in self.other_pools:
            key, a, b = self._other_key(o), m.key(o["a"]), m.key(o["b"])
            pa, pb = self._px(prices, a), self._px(prices, b)
            if key in candidates and pa and pb and o["ra"] > 0:
                gap = (o["rb"] / o["ra"]) / (pa / pb) - 1
                if abs(gap) >= STILL_POOL_GAP:
                    o["still"] = {"pair": f"{o['a']}/{o['b']}{o['tag']}", "since": candidates[key], "gap": r(gap, 6)}
                    log.info("%s %s/%s not trading: still since %s, %+.2f%% off the market", o["venue"],
                             o["a"], o["b"], datetime.fromtimestamp(candidates[key], UTC).strftime("%H:%M"),
                             float(gap) * 100)

    def _still_json(self) -> list[dict]:
        """Every pool marked not trading this tick: venue, pair, since when its reserves stood still,
        and how far its price sat off the market (a fraction)."""
        rows = [{"venue": v, **info} for (v, _), info in self.still.items()]
        rows += [{"venue": o["venue"], **o["still"]} for o in self.other_pools if o.get("still")]
        return sorted(rows, key=lambda x: (x["venue"], x["pair"]))

    def _direct_quotes(self, sym, books, cc_usd, ob) -> list[tuple[Decimal, Decimal]]:
        """(price, depth within 1%) of token ``sym`` on each of its CC pools not marked not trading and
        each of its order books: the markets that price it in CC or in dollars directly."""
        quotes = [(self._venue_usd(v, p, cc_usd), m.amm_depth_usd(p, cc_usd)) for v, p in books.get(sym, {}).items()
                  if (v, sym) not in self.still]
        quotes += [(Decimal(str(i["price_usd"])), Decimal(str(i["depth_usd"]))) for i in ob.get(sym, {}).values()]
        # a V7 pool against CC prices the token as its V4 CC pool does: at the venue's own CC price
        for o, (mine, other, theirs) in self._token_others(sym):
            if other == CC and not o.get("still"):
                quotes.append((self.cc_at.get(o["venue"], cc_usd) * theirs / mine, m.cp_depth_usd(theirs * cc_usd)))
        return quotes

    def _prices(self, books, cc_usd, ob) -> dict[str, Decimal]:
        """Each token's Canton price across every venue that prices it, weighted by depth; a pool marked
        not trading weighs nothing (unless nothing else prices the token). Its CC pools and books only:
        ``_with_other_pools`` adds its pools of two other tokens."""
        out = {}
        for sym, pools in books.items():
            out[sym] = m.weighted_usd(self._direct_quotes(sym, books, cc_usd, ob)) or m.token_usd(list(pools.values()), cc_usd)
        for sym in book_only(books, ob):  # its books alone, the mid when none holds depth within 1%
            infos = list(ob[sym].values())
            out[sym] = m.weighted_usd(self._direct_quotes(sym, books, cc_usd, ob)) or Decimal(str(infos[0]["price_usd"]))
        return out

    def _with_other_pools(self, base, books, cc_usd, ob) -> dict[str, Decimal]:
        """Each token's price with its pools of two other tokens among its markets (11 Dec 2026). Such a
        pool prices the token at the other token's price (``base``: CC pools and books) times the pool's
        ratio, and weighs what the thinner leg of that path trades within 1%: the pool itself, or the
        other token on its own CC pools and books. Tradecraft's cBNB/USDXLR pool held $51K and 55 of the
        57 cBNB in existence while cBNB's price came from three CC pools holding $1.4K ($445 to $856, read
        $487); the pool said $447. USDCx is the dollar every price is read in: no pool moves it. A pool
        marked not trading is no market (``_still_others`` judges by ``base``)."""
        depth = {sym: sum(d for _, d in self._direct_quotes(sym, books, cc_usd, ob)) for sym in base}
        out = dict(base)

        def through(sym, skip=None) -> list[tuple[Decimal, Decimal]]:
            """(price, weight) of each pool of a token with no CC pool and no book, by the same thinner leg;
            the pools against ``skip`` left out."""
            got = []
            for o, (mine, other, theirs) in self._token_others(sym):
                px = self.cc_at.get(o["venue"], cc_usd) if other == CC else base.get(other)
                if o.get("still") or other == skip or not px:
                    continue
                own = m.cp_depth_usd(theirs * px)
                weight = own if other in (CC, USDCX) else min(own, depth.get(other, Decimal(0)))
                if weight > 0:
                    got.append((px * theirs / mine, weight))
            return got
        # tokens whose only markets are V7 pools (CNTN, SOLx on 26 Dec 2026)
        only = {k for o in self.other_pools if o["cl"] and o["hop"] is not None and not o.get("still")
                for k in (m.key(o["a"]), m.key(o["b"])) if k not in base and k != CC}
        for sym in base:
            if sym == USDCX:
                continue
            cross = []
            for o, (mine, other, theirs) in self._token_others(sym):
                if other in only and not o.get("still"):
                    # one step further: SOLx/USDXLR prices SOLx, and SOLx/cXAU ($254K) then prices cXAU, whose
                    # own pools held $32 and read $4,707 with gold at $3,614; never by a pool of ``sym`` itself
                    legs = through(other, skip=sym)
                    px = m.weighted_usd(legs)
                    if px:
                        cross.append((px * theirs / mine, min(m.cp_depth_usd(theirs * px), sum(d for _, d in legs))))
                    continue
                if o.get("still") or not base.get(other):
                    continue
                weight = min(m.cp_depth_usd(theirs * base[other]), depth.get(other, Decimal(0)))
                if weight > 0:
                    cross.append((base[other] * theirs / mine, weight))
            if cross:
                out[sym] = m.weighted_usd(self._direct_quotes(sym, books, cc_usd, ob) + cross) or base[sym]
        for sym in sorted(only):
            if price := m.weighted_usd(through(sym)):
                out[sym] = price
        return out

    def _pool_only(self, books, ob, prices) -> list[str]:
        """The tokens priced by V7 pools alone (``_with_other_pools``), while such a pool holds $1K or more."""
        known = {*books, *book_only(books, ob), CC}
        return sorted(k for k in prices if k not in known and any(
            (self._other_tvl(o, prices) or 0) >= MIN_MARKET_USD for o, _ in self._token_others(k)))

    def _fresh(self, source: str, now: int, limit: int = VOLUME_MAX_AGE_S) -> bool:
        return now - self.sources.get(source, 0) <= limit

    def _venues(self, cx_volume_usd, rocky_spot_vol, perps, now) -> dict:
        perp_vol: dict[str, float] = {}
        for p in perps:  # a venue that publishes no 24h figure (Canborsa until Dec 2026) has none, not $0
            if p["turnover_24h_usd"] is not None:
                perp_vol[p["venue"]] = perp_vol.get(p["venue"], 0) + p["turnover_24h_usd"]
        # a 24h volume read over an hour ago is unknown, not shown as current (it froze for days before
        # 2026-10-14 when one pool or market stopped answering)
        # Tradecraft's V4 and V7 pools together; with V7 unread it is V4's alone and its row says so
        tc_vol = self._tc_volumes(now) if self.slow.get("tc_volume") and self._fresh("tc_volume", now) else None
        own = {"cantex": cx_volume_usd, "tradecraft": sum(tc_vol.values()) if tc_vol else None,
               "rocky": rocky_spot_vol, **perp_vol}
        temple_live = self._fresh("temple_volume", now, TEMPLE_MAX_AGE_S)
        temple_usd, temple_beyond, _ = self._temple_usd(now)
        # its own total, and the markets its settled-volume report leaves out
        own["temple"] = (self.slow["temple_total"] + sum(temple_usd.get(s, 0.0) for s in temple_beyond)
                         if temple_live and self.slow.get("temple_total") is not None else None)
        for c in CLOB:  # each public order book's own figure, under its switch
            if _volume_published(c) and self.clob_volume[c] and c in self.live:
                own[c] = sum(self.clob_volume[c].values())
        if "poolparty" in self.live and self.slow.get("pp_volume") is not None:
            own["poolparty"] = self._pp_volume_usd(self.cc_usd_last)[1]
        for v, vols in self.rp_volume.items():
            if v in self.live and vols:
                own[v] = sum(vols.values())
        if "cardiv" in self.live and self.cardiv_volume:
            own["cardiv"] = sum(self.cardiv_volume.values())
        for v, c in self.counted.items():  # a figure in doubt is no figure: what is counted instead (``_judge_volumes``)
            own[v] = c["usd"]
            if v in perp_vol:
                perp_vol[v] = c["usd"] or 0
        # A venue total that leaves out markets with no figure says so (30 Nov 2026): Kora's sum skipped a
        # market Kora marks stale, Tradecraft's a pool with no 24h figure in the last hour (its total still
        # ages out after an hour), Rocky's a market with no fresh candle and no ticker figure; each was a
        # partial sum published as the whole. Each row then carries ``volume_partial`` and the markets.
        partial = {**{c: self.clob_missing[c] if own.get(c) is not None else [] for c in CLOB},
                   "tradecraft": (self.slow.get("tc_missing") or []) if own.get("tradecraft") is not None else [],
                   "rocky": self.rocky_unknown if own.get("rocky") is not None else [],
                   "temple": self._temple_unvalued(now)[0] if own.get("temple") is not None else [],
                   "cardiv": self.cardiv_missing if own.get("cardiv") is not None else [],
                   **{v: x if own.get(v) is not None else [] for v, x in self.rp_missing.items()}}
        for v, c in self.counted.items():
            partial[v] = [*((c["part"] or {}).get("markets") or ()), *c["missing_names"]] if c["usd"] is not None and v != "cantex" else []
        rows = []
        for v in VENUES:
            vol = own.get(v["id"])
            live = (v["status"] not in LIVE_ROWS or v["id"] in self.live
                    or (v["id"] in CORE and v["id"] not in self.down))
            if v["id"] == "temple":  # Temple can read down too: its settled volume not read for 45 min
                live = temple_live
            status = v["status"] if live else "down"
            note = v["note"]
            if live and v["id"] in self.halted:  # it answers, and none of its markets is open: nothing to price
                status, note = "volume", f"Every market is halted by {v['name']} right now. 24h volume per market from the public API."
            if v["id"] == "temple" and self.temple_priced:
                status = "priced"
                note = (f"Order books from Temple's API ({temple_routes.how(self.temple_two)}); settled volume per market"
                        + (f", {gaps.listed(temple_beyond)} from its public tickers" if temple_beyond else "")
                        + ". Taker fee 2.5 bps.")
            rows.append({k: v[k] for k in ("id", "name", "kind")} | {
                "note": note, "status": status,
                "volume_24h_usd": r(vol, 2) if vol is not None else None})
            if v["id"] == "tradecraft" and vol is not None and not self._fresh("tc_v7_volume", now):
                rows[-1]["volume_scope"] = "V4 pools only"  # what the figure leaves out this tick
            if v["id"] == "temple" and temple_live and self.slow.get("temple_volume"):
                # Temple's own list of markets that settled in 24h, so a page can say how many we price
                rows[-1]["markets_24h"] = sorted({*self.slow["temple_volume"], *temple_beyond})
                # and each one's settled volume in dollars (``_temple_usd``)
                rows[-1]["markets_24h_usd"] = {k: r(x, 2) for k, x in sorted(temple_usd.items())}
                if temple_beyond:  # not in its settled-volume report: read from its public tickers
                    rows[-1]["volume_from_tickers"] = temple_beyond
                if not self._fresh("temple_tickers", now, TEMPLE_MAX_AGE_S):
                    rows[-1]["volume_scope"] = TEMPLE_REPORT_ONLY
            if v["id"] == "ekiden" and self.ekiden_unread:
                read = [x for x in ("V1", "V2") if x not in self.ekiden_unread]
                rows[-1]["volume_scope"] = f"{gaps.listed(read)} alone"  # what the figure covers this tick
            if v["id"] == "canborsa" and self.canborsa_30d is not None:
                # its own 30-day figure over every perp market, the only volume it publishes
                rows[-1]["volume_30d_usd"] = r(self.canborsa_30d, 2)
            if v["id"] == "rocky" and rocky_spot_vol is not None and self.rocky_books:
                # each spot book's turnover, in dollars the same way the venue total is
                rows[-1]["markets_24h_usd"] = {k: r(x, 2) for k, x in sorted(self.rocky_books.items())}
            if v["id"] in CLOB and self.clob_rules.get(v["id"]) and v["id"] in self.live:
                # each market's taker delay and the most one order may be, as its market list states them (Kora)
                rows[-1]["order_rules"] = {k: dict(x) for k, x in sorted(self.clob_rules[v["id"]].items())}
            if v["id"] in CLOB and own.get(v["id"]) is not None:
                # each market's 24h volume in dollars as the venue reports it (only under its switch)
                rows[-1]["markets_24h_usd"] = {k: r(x, 2) for k, x in sorted(self.clob_volume[v["id"]].items())}
            if v["id"] == "cardiv" and own.get("cardiv") is not None:
                rows[-1]["markets_24h_usd"] = {k: r(x, 2) for k, x in sorted(self.cardiv_volume.items())}
            if c := self.counted.get(v["id"]):
                # what the venue reports and we have not confirmed: ``volume_24h_usd`` is what we count instead, from
                # ``counted_t`` (null: none), and ``markets`` the ones in doubt when it is not all of them
                rows[-1].pop("volume_scope", None)
                if (c["part"] or {}).get("scope") and c["usd"] is not None:
                    rows[-1]["volume_scope"] = c["part"]["scope"]
                rows[-1]["volume_doubt"] = {"reported_usd": r(c["reported"], 2), "since": c["since"], "counted_t": c["t"],
                                            **({"markets": c["names"]} if c["names"] else {})}
            if partial.get(v["id"]):  # last in the row: the total is the sum of the markets with a figure
                rows[-1]["volume_partial"] = True
                rows[-1]["volume_missing_markets"] = list(partial[v["id"]])
        spot = [x for x in rows if x["kind"] != "Perpetuals" and x["volume_24h_usd"]]
        total = sum(x["volume_24h_usd"] for x in spot)
        priced = sum(x["volume_24h_usd"] for x in spot if x["status"] == "priced")
        return {"t": now, "venues": rows, "spot_volume_24h_usd": r(total, 2),
                # our own hourly readings, a day apart (the home page's headline; no outside figure)
                "spot_volume_change_24h": r(venue_history.total_change(self.vhist, now)),
                "spot_priced_share": r(priced / total, 4) if total else None,
                "perp_volume_24h_usd": r(sum(perp_vol.values()), 2)}

    def _has_volume(self, venue: str) -> bool:
        """False while the venue's volume is in doubt and no confirmed one stands in for it."""
        return (self.counted.get(venue) or {"usd": 0}).get("usd") is not None

    def _cc_volume(self, books, tickers, tc_states, cc_usd, now) -> dict:
        """CC's own 24h volume on each DEX where it has a market we read: every pool and book with CC on
        one side, in dollars. A DEX with CC markets and no volume figure this tick is None (a read past
        its age limit), and the total is what is known. ``cantex_24h`` is all
        of Cantex; this is CC on every venue (the home page's CC card showed Cantex alone until 6 Nov)."""
        cc = float(cc_usd)
        # every AMM pool we price pairs CC with a token, so each venue in the books has CC markets
        out: dict[str, float | None] = {v: None for pools in books.values() for v in pools}
        cx = [t for t in tickers if CC in (m.key(t["base_currency"]), m.key(t["target_currency"]))]
        if cx:  # Cantex's tickers: its last read stands in for an hour, as for its venue volume
            out["cantex"] = cc * sum(float(_num(t.get("target_volume") if m.key(t["target_currency"]) == CC
                                                else t.get("base_volume")) or 0) for t in cx)
        tc_cc = [st.amm_id for st in tc_states if CC in (st.token_a, st.token_b)]
        if tc_cc and self._fresh("tc_volume", now) and self._has_volume("tradecraft"):
            tc_vol = self._tc_volumes(now)
            tc_cc += [o["pool_id"] for o in self.other_pools if o["cl"] and CC in (m.key(o["a"]), m.key(o["b"]))]
            out["tradecraft"] = sum(tc_vol.get(a, 0.0) for a in tc_cc)
        if "poolparty" in self.live and self.slow.get("pp_volume") is not None:
            out["poolparty"] = self._pp_volume_usd(cc_usd)[1]  # the CC side of every CC pool, as its total
        for venue, vols in self.rp_volume.items():
            # by name too: a pool off its list has a volume here only while the last confirmed one is counted
            with_cc = self.rp_cc[venue] | {k for k, n in self.rp_names[venue].items() if n.startswith("CC/")}
            if vols.keys() & with_cc:
                out[venue] = sum(v for k, v in vols.items() if k in with_cc)
        if ours := [v for k, v in self.cardiv_volume.items() if CC in map(m.key, k.split("/"))]:
            out["cardiv"] = sum(ours)
        if self.temple_cc_book:
            out.setdefault("temple", None)
        if self._fresh("temple_volume", now, TEMPLE_MAX_AGE_S):
            got = [v for s, v in self._temple_usd(now)[0].items() if CC in map(m.key, s.split("/"))]
            if got:
                out["temple"] = sum(got)
        # Rocky's books this tick, each one's turnover in dollars the same way as its venue total
        rk = [v for s, v in self.rocky_books.items() if CC in (m.key(s.split("-")[0]), m.key(s.split("-")[-1]))]
        if rk:
            out["rocky"] = sum(rk)
        elif self.rocky_cc_book:  # its CC book compared, its volume unknown this tick: None, not left out
            out["rocky"] = None
        for c in CLOB:  # a CC market whose volume is not counted (``_volume_published``) is unknown
            if self.clob_cc_book[c]:
                kc = [v for s, v in self.clob_volume[c].items() if CC in {m.key(x) for x in _market_sides(s)}]
                out[c] = sum(kc) if _volume_published(c) and kc else None
        known = [v for v in out.values() if v is not None]
        return {"volume_usd": r(sum(known), 2) if known else None,
                "venues": {v: r(x, 2) for v, x in sorted(out.items(), key=lambda kv: -(kv[1] or 0))}}

    async def _gecko(self) -> dict:
        ids = sorted({g for g, _ in m.REFERENCES.values() if not g.startswith("spot:")}
                     | {USDCX_GECKO, USDC_GECKO} | set(PERP_SPOT.values()))
        try:
            got = await _within(self._json(GECKO, {"ids": ",".join(ids), "vs_currencies": "usd",
                                                   "include_24hr_change": "true", "include_last_updated_at": "true"}),
                                READ_S, "coingecko")
            # an answer without CC's or USDCx's price is no read: every premium and peg hangs on them
            usable = isinstance(got, dict) and all(
                isinstance((got.get(g) or {}).get("usd"), int | float) and math.isfinite(got[g]["usd"])
                for g in ("canton-network", USDCX_GECKO))
            if usable:
                self.sources["gecko"] = int(time.time())
                return got
            raise ValueError("an answer without CC's or USDCx's price")
        except Exception as exc:  # noqa: BLE001
            log.warning("coingecko: %s", exc)
            # the last answer stands in for a few minutes only; past that every reference is missing
            fresh = time.time() - self.sources.get("gecko", 0) <= GECKO_MAX_AGE_S
            return self.slow.get("gecko_last", {}) if fresh else {}

    # === building the books ================================================

    def _books(self, cx_states, tc_states, tc_pools, lp_share_cx):
        """symbol -> venue -> VenuePool, CC-paired pools only, matched by instrument. Starts this read's
        list of other pools (``other_pools``) with Tradecraft's pools of two tokens."""
        self.other_pools = []
        cc_inst = self._cc_instrument(cx_states)
        names: dict = {}
        for t in self.slow.get("tokens_info", []):
            names[(t["instrument_admin"], t["instrument_id"])] = t["instrument_symbol"]
        books: dict[str, dict[str, VenuePool]] = {}
        symbol_of: dict = {}

        for s in cx_states:
            if cc_inst not in (s.token_a, s.token_b):
                continue
            cc_is_a = s.token_a == cc_inst
            tok_inst, sym = (s.token_b, s.symbol_b) if cc_is_a else (s.token_a, s.symbol_a)
            sym = names.get((tok_inst.admin, tok_inst.id), sym)
            symbol_of[tok_inst] = sym
            cc_res, tok_res = (s.reserve_a, s.reserve_b) if cc_is_a else (s.reserve_b, s.reserve_a)
            if cc_res <= 0 or tok_res <= 0:
                continue

            pool = VenuePool("cantex", sym, cc_res, tok_res, s.fee, lp_share_cx,
                             m.FORMULAS["cantex"](cc_res, tok_res, s.fee), "cantex", s.fee)
            prev = books.setdefault(m.key(sym), {}).get("cantex")
            if prev is None or pool.cc_reserve > prev.cc_reserve:
                books[m.key(sym)]["cantex"] = pool
            if prev is not None:  # one pool per token is quoted; the other still holds liquidity
                self._unquoted("cantex", sym, min(prev.cc_reserve, pool.cc_reserve), SECOND_POOL)

        tc_inst = {p.contract_id: (p.token_a, p.token_b) for p in tc_pools}
        for st in tc_states:
            if CC not in (st.token_a, st.token_b):
                if st.amm_id in tc_inst and st.reserve_a > 0 and st.reserve_b > 0:
                    a, b = (symbol_of.get(i) or names.get((i.admin, i.id), s)
                            for i, s in zip(tc_inst[st.amm_id], (st.token_a, st.token_b)))
                    self._other("tradecraft", a, b, st.reserve_a, st.reserve_b, _tc_swap(st),
                                formula="tradecraft", fee=st.total_fee, pool_id=st.amm_id)
                continue
            tok_sym = st.token_b if st.token_a == CC else st.token_a
            cc_res, tok_res = st.reserves_for(CC, tok_sym)
            if cc_res <= 0 or tok_res <= 0:
                continue
            if st.amm_id not in tc_inst:  # no instrument to match the token by
                self._unquoted("tradecraft", tok_sym, cc_res, UNNAMED)
                continue
            ia, ib = tc_inst[st.amm_id]
            tok_inst = ib if st.token_a == CC else ia
            sym = symbol_of.get(tok_inst) or names.get((tok_inst.admin, tok_inst.id), tok_sym)
            prev = books.get(m.key(sym), {}).get("tradecraft")
            if prev is not None:
                self._unquoted("tradecraft", sym, min(prev.cc_reserve, cc_res), SECOND_POOL)
                if prev.cc_reserve >= cc_res:
                    continue

            share = st.lp_fee / st.total_fee if st.total_fee else Decimal(0)
            books.setdefault(m.key(sym), {})["tradecraft"] = VenuePool(
                "tradecraft", sym, cc_res, tok_res, st.realized_fee, share,
                m.FORMULAS["tradecraft"](cc_res, tok_res, st.total_fee), "tradecraft", st.total_fee)
        for st in tc_states:  # V4's own names, for the V7 pools of tokens Cantex does not list
            for inst, s in zip(tc_inst.get(st.amm_id, ()), (st.token_a, st.token_b)):
                names.setdefault((inst.admin, inst.id), s)
        self._v7(cc_inst, {(i.admin, i.id): s for i, s in symbol_of.items()}, names)
        return books

    def _v7(self, cc_inst, symbol_of: dict, names: dict) -> None:
        """Tradecraft's V7 pools into ``other_pools``: priced from their liquidity by price range, beside the
        V4 pool of the same pair, never in its place. A token is named by its instrument; one nobody else
        names goes by its own id, unless another token already has that name (then it is no market)."""
        taken = {m.key(s) for s in (*symbol_of.values(), *names.values(), CC)}

        def name(i) -> tuple[str, bool]:
            if i == cc_inst:
                return CC, True
            if s := symbol_of.get((i.admin, i.id)) or names.get((i.admin, i.id)):
                return s, True
            return i.id, m.key(i.id) not in taken
        v7 = [(p, *name(p.a), *name(p.b)) for p in self.tc_v7]
        self.pool_usd["tradecraft:v7"] = {p.pool_id: (f"{a}/{b}{venue_history.V7_TAG}", self._held_usd(a, b, *p.holdings))
                                          for p, a, _, b, _ in v7}
        out = self.guards.sizes("tradecraft", self.pool_usd["tradecraft:v7"], "v7")
        for p, a, known_a, b, known_b in v7:
            ra, rb = m.cl_reserves(p)
            if ra > 0 and rb > 0 and p.pool_id not in out:
                self._other("tradecraft", a, b, ra, rb, None, named=known_a and known_b, fee=p.fee, pool_id=p.pool_id, cl=p)

    async def _reserve_venues(self, books, cx_states) -> None:
        """OneSwap, Pool Party and Supanova CC pools into ``books``; each venue fails alone.

        OneSwap and Supanova name issuers, so their tokens match by instrument. Pool Party names only
        instrument ids, so its tokens match by id, and only where that id is unambiguous across Cantex tokens.
        Cantex lists only some of an issuer's tokens (Edel's ANTe and TTWOe are not on it, 30 Dec 2026): on
        Supanova a token signed by the same key as one we know goes by the id its issuer gave it.
        """
        cc_inst = self._cc_instrument(cx_states)
        by_inst, by_id = {}, {}
        for t in self.slow.get("tokens_info", []):
            by_inst[(t["instrument_admin"], t["instrument_id"])] = t["instrument_symbol"]
            by_id.setdefault(t["instrument_id"], set()).add(t["instrument_symbol"])
        issuers = {t["instrument_admin"].partition("::")[2] for t in self.slow.get("tokens_info", [])} - {""}
        self.slow["pp_pool_of"] = {}
        self.rp_volume, self.rp_missing = {v: {} for v in POOL_VOLUME}, {v: [] for v in POOL_VOLUME}
        self.rp_cc = {v: set() for v in POOL_VOLUME}
        for venue in ("oneswap", "poolparty", "supanova"):
            src = await self._venue(venue)
            if src is None:
                continue
            if venue == "supanova":  # its route names no issuer for the CC side of a pool
                src.cc_admin = cc_inst.admin
            try:
                async def read(src=src, venue=venue) -> tuple:
                    return await src.pools(), (await src.volume() if venue == "poolparty" else None)
                pools, got = await _within(read(), READ_S, venue)
                # a feed frozen at its source is a failed read: its pools leave every price and table
                self._feed_fresh(venue, src)
                every, pools = pools, self._guarded(venue, pools)
                if venue == "poolparty":  # a pool whose volume will not parse keeps its last good one
                    vols, _ = self._volume_seen("pp", got, list(got))
                    self.slow["pp_volume"] = vols
                self.fresh[venue] = int(time.time())
                if venue in POOL_VOLUME:
                    await self._pool_volumes(venue, src, every)  # one left out for its reserves traded what it says
            except Exception as exc:  # noqa: BLE001
                self._drop(venue, exc)
                continue
            def name(tok, venue=venue):
                if tok.admin:
                    if (tok.admin, tok.id) in by_inst:
                        return by_inst[(tok.admin, tok.id)]
                    ours = tok.admin.partition("::")[2] in issuers and tok.id not in by_id
                    return tok.id if venue == "supanova" and ours else None
                ids = by_id.get(tok.id, set())
                return next(iter(ids)) if len(ids) == 1 else None

            for p in pools:
                if cc_inst.id not in (p.token_a.id, p.token_b.id):
                    if p.reserve_a > 0 and p.reserve_b > 0:  # a pool of two other tokens
                        self._other(venue, name(p.token_a) or (p.symbol_a or "?")[:8], name(p.token_b) or (p.symbol_b or "?")[:8],
                                    p.reserve_a, p.reserve_b, p.output, named=bool(name(p.token_a) and name(p.token_b)),
                                    formula="cp", fee=p.fee, pool_id=p.pool_id)
                    continue
                cc_is_a = p.token_a.id == cc_inst.id
                if venue in POOL_VOLUME:
                    if (p.token_a if cc_is_a else p.token_b) != cc_inst:
                        continue  # an "Amulet" from another issuer is not CC
                    self.rp_cc[venue].add(p.pool_id)
                sym = name(p.token_b if cc_is_a else p.token_a)
                cc_res, tok_res = (p.reserve_a, p.reserve_b) if cc_is_a else (p.reserve_b, p.reserve_a)
                if cc_res <= 0 or tok_res <= 0:  # listed before it is funded, or drained: no price
                    continue
                if sym is None:  # a token no venue we price can name: not quoted, still liquidity
                    self._unquoted(venue, ((p.symbol_b if cc_is_a else p.symbol_a) or "?")[:8], cc_res, UNNAMED)
                    continue
                prev = books.get(m.key(sym), {}).get(venue)
                if prev is not None:
                    self._unquoted(venue, sym, min(prev.cc_reserve, cc_res), SECOND_POOL)
                    if prev.cc_reserve >= cc_res:
                        continue
                # lp_share 0: what part of the fee a pool's providers keep is not confirmed for any of
                # them, so no fee APR is shown
                curve = "cp_cc" if venue == "supanova" else "cp"
                books.setdefault(m.key(sym), {})[venue] = VenuePool(
                    venue, sym, cc_res, tok_res, p.fee, Decimal(0),
                    m.FORMULAS[curve](cc_res, tok_res, p.fee), curve, p.fee)
                self.slow.setdefault("pp_pool_of", {})[(venue, m.key(sym))] = p.pool_id

    async def _pool_volumes(self, venue: str, src, pools) -> None:
        """Each pool's own 24h volume on ``venue`` in dollars (``self.rp_volume``: pool id -> USD), and the pools
        with none it gives (``self.rp_missing``): OneSwap's in dollars from a ticker per pool, Supanova's in
        Canton Coin with its reserves, turned into dollars once this tick's CC price is known (``_tick``). It
        failing leaves the pools read and the volume unknown."""
        try:
            if venue == "oneswap":
                got = await _within(src.volumes_usd([p.pool_id for p in pools]), READ_S, "oneswap volume")
            else:
                got = dict(src.volume_cc)
            if got:
                self.sources[POOL_VOLUME[venue]] = int(time.time())
        except Exception as exc:  # noqa: BLE001
            log.warning("%s volume: %r", venue, exc)
            got = {}
        vols, missing = self._volume_seen(venue, {k: float(v) for k, v in got.items()}, [p.pool_id for p in pools])
        names = {p.pool_id: n if not (n := f"{p.symbol_a}/{p.symbol_b}").startswith("Amulet/") else "CC/" + n.removeprefix("Amulet/")
                 for p in pools}
        self.rp_names[venue] |= names  # a pool taken off its list keeps its name for the words about it
        self.rp_volume[venue] = {k: v for k, v in vols.items() if k in names}  # not a pool taken off its list
        self.rp_missing[venue] = sorted(names[k] for k in missing) if self.rp_volume[venue] else []

    async def _cardiv(self, prices) -> None:
        """Cardiv's own 24h volume per market, in dollars at our price of the token each is quoted in (CC, cETH and
        USDXLR on 30 Dec 2026). Volume alone: its books held about $3K within 1% of their prices that day and every
        order costs $1, so they are in no price, depth or comparison, and its page says so."""
        self.cardiv_volume, self.cardiv_missing = {}, []
        venue = await self._venue("cardiv")
        if venue is None:
            return
        try:
            got = await _within(venue.quote_volumes(), READ_S, "cardiv")
        except Exception as exc:  # noqa: BLE001
            self._drop("cardiv", exc)
            return
        for pair, vol in got.items():
            unit = self._px(prices, m.key(pair.partition("/")[2]))
            if vol is None or not unit and vol:
                self.cardiv_missing.append(pair)
            else:
                self.cardiv_volume[pair] = float(vol * unit) if vol else 0.0
        self.fresh["cardiv"] = int(time.time())
        if self.cardiv_volume:
            self.sources["cardiv_volume"] = int(time.time())

    def _coins(self, prices, now: int) -> dict:
        """The 24h volume of the coins launched on Supanova in dollars, from its own list, each sum at our price of the token
        it is in (Canton Coin, EDELx, NEOPRIME...), the tokens it is in, and those we have no price of. No ``usd`` when the
        list was not read within the hour. They are no market here: new coins on their own curves, $240K on 31 Dec 2026
        against the $168K of the pools we read, and nothing on the site said so."""
        got = self.slow.get("coins") or {}
        if not got or now - got["t"] > VOLUME_MAX_AGE_S:
            return {}
        by_inst = {(t["instrument_admin"], t["instrument_id"]): t["instrument_symbol"] for t in self.slow.get("tokens_info", [])}
        issuers = {a.partition("::")[2] for a, _ in by_inst} - {""}
        usd, names, unpriced = 0.0, [], []
        for (admin, i), v in sorted(got["by"].items(), key=lambda x: x[0][1]):
            # by issuer, as its pools' tokens are (``_reserve_venues``): an id alone is anyone's to choose
            sym = "CC" if i == "Amulet" else by_inst.get((admin, i)) or (i if admin.partition("::")[2] in issuers else None)
            px = self._px(prices, m.key(sym)) if sym else None
            names.append(sym or i)
            if px:
                usd += float(v * px)
            else:
                unpriced.append(sym or i)
        return {"usd": usd, "tokens": names, "unpriced": unpriced}

    def _rp_volume(self, venue: str, sym: str) -> float | None:
        """The 24h volume of ``sym``'s CC pool on a ``POOL_VOLUME`` venue, None when it is not known."""
        return self.rp_volume[venue].get((self.slow.get("pp_pool_of") or {}).get((venue, sym)))

    def _feed_fresh(self, venue: str, src) -> None:
        """Raise when an adapter's feed carries its own as-of time (``as_of``: route -> time; Pool Party's
        ``asOf``) and the oldest is over ``FEED_MAX_AGE_S`` old. The read then fails like any other (left
        out of the tick, its row "down", its volume unknown, ``optional_down`` names it for the
        watchdog), and summary.json ``stale_feeds`` gives that time. On 30 Nov 2026 Pool Party's routes
        both answered as of 2 Nov 06:26 UTC and the site showed it priced, $0.00 traded, four weeks of
        standing reserves as live liquidity. A feed with no as-of time is not judged."""
        stamps = [t for t in (getattr(src, "as_of", None) or {}).values() if isinstance(t, datetime)]
        if not stamps:
            return
        oldest = min(stamps)
        age = time.time() - oldest.timestamp()
        if age > FEED_MAX_AGE_S:
            self.stale_feeds[venue] = int(oldest.timestamp())
            raise ValueError(f"feed frozen: as of {oldest.astimezone(UTC):%Y-%m-%d %H:%M} UTC, "
                             f"{age / 3600:.0f} h old (limit {FEED_MAX_AGE_S // 3600} h)")

    def _pp_volume_usd(self, cc_usd) -> tuple[dict[str, float], float | None]:
        """Pool Party volume per CC-paired token key, and its total, in dollars.

        The total is the CC side of every CC pool (``Amulet`` legs, named token or not) at our CC
        price: Pool Party reports token amounts, not dollars. Its other legs (EDELx, USDC.B, ...)
        may be the other side of the same trades, so adding them could count a trade twice. A pool
        with no figure is unknown, not 0 (the adapter leaves it out), so the total is None when no
        pool has a CC figure: every pool read {} on the frozen feed and the venue showed $0.00.
        """
        per_pool = self.slow.get("pp_volume") or {}
        legs = [float(vol["Amulet"]) for vol in per_pool.values() if "Amulet" in vol]
        total, by_key = (sum(legs) * float(cc_usd) if legs else None), {}
        for (venue, key), pool_id in (self.slow.get("pp_pool_of") or {}).items():
            vol = per_pool.get(pool_id) or {}
            if venue == "poolparty" and "Amulet" in vol:
                by_key[key] = float(vol["Amulet"]) * float(cc_usd)
        if (c := self.counted.get("poolparty")) is not None:  # as in ``_temple_usd``
            return {}, c["usd"]
        return by_key, total

    def _other(self, venue: str, a: str, b: str, ra, rb, swap, named: bool = True, formula: str = "",
               fee=Decimal(0), pool_id: str = "", cl=None) -> None:
        """A pool of two tokens other than CC: a market for the routes inside its venue (when both
        tokens are named), liquidity on its venue (``_other_json``) and, since 11 Dec 2026, a market of
        each of its tokens (``_with_other_pools``, ``_other_rows``). ``formula`` and ``fee`` rebuild its
        pricing from pools.json (``m.FORMULAS``, ``m.venue_hops``); ``pool_id`` is the venue's own name
        for it, what its 24h volume is read by (Tradecraft's). ``cl`` is a V7 pool: ``ra`` and ``rb`` are then
        the constant-product reserves of its price and depth (``m.cl_reserves``), what it holds is
        ``holds``, and its pair is named with ``tag`` beside the V4 pool of the same two tokens."""
        hop = None
        if named:
            hop = m.cl_hop(venue, m.key(a), m.key(b), cl) if cl else m.Hop(venue, m.key(a), m.key(b), rb / ra, swap)
        holds = cl.holdings if cl else (ra, rb)
        self.other_pools.append({"venue": venue, "a": a, "b": b, "ra": ra, "rb": rb, "formula": formula, "fee": fee,
                                 "pool_id": pool_id, "hop": hop, "cl": cl, "holds": holds, "tag": " V7" if cl else "",
                                 "mark": f"{cl.sqrt_price}/{holds[0]}/{holds[1]}" if cl else f"{ra}/{rb}"})

    @staticmethod
    def _sides(o: dict, sym: str) -> tuple | None:
        """(its reserve, the other token's key, that token's reserve) for token ``sym`` in a pool of two
        other tokens, or None when ``sym`` is not one of them."""
        a, b = m.key(o["a"]), m.key(o["b"])
        if sym == a and sym != b:
            return o["ra"], b, o["rb"]
        if sym == b and sym != a:
            return o["rb"], a, o["ra"]
        return None

    def _token_others(self, sym: str) -> list[tuple[dict, tuple]]:
        """Token ``sym``'s pools of two other tokens with both tokens named (an unnamed side matches no
        token for sure), each with its ``_sides``; one marked not trading among them."""
        out = []
        for o in self.other_pools:
            if o["hop"] is not None and (s := self._sides(o, sym)) is not None and s[0] > 0 and s[2] > 0:
                out.append((o, s))
        return out

    def _other_tvl(self, p, prices) -> Decimal | None:
        """A pool of two other tokens at our prices: both sides when both are priced, twice the priced
        side when one is, None when neither is."""
        sides = [res * px for t, res in zip((p["a"], p["b"]), p["holds"]) if (px := self._px(prices, m.key(t)))]
        return sum(sides) if len(sides) == 2 else 2 * sides[0] if sides else None

    def _other_depth(self, p, prices) -> Decimal | None:
        """What such a pool trades within 1% of its price, in dollars; None when neither token has a price."""
        for t, res in ((p["b"], p["rb"]), (p["a"], p["ra"])):
            if px := self._px(prices, m.key(t)):
                return m.cp_depth_usd(res * px)
        return None

    def _other_json(self, prices) -> list[dict]:
        """Pools without CC (lp.json other_pools), valued by ``_other_tvl``, each with its fee, what it holds of each token in the
        pair's order and, where the venue gives one per pool, its volume. 31 Dec 2026: Tradecraft's four V4 ones had no volume
        here ($146K the day before, read and in the venue's total), and a pool out of pools.json, not trading or of a token we
        cannot name, was shown as one whose reserves are not published."""
        vols = self._tc_volumes(int(time.time()))
        rows = [{"venue": p["venue"], "pair": f"{p['a']}/{p['b']}{p['tag']}",
                 "reason": "V7: concentrated liquidity" if p["cl"] else "pairs two tokens, not CC",
                 "tvl_usd": r(self._other_tvl(p, prices), 2),
                 "fee": float(p["cl"].fee + p["cl"].extra_fee if p["cl"] else p["fee"]), "reserves": [float(x) for x in p["holds"]],
                 # what its price is made of: the constant product's own reserves are the ones above, a V7 pool's are not
                 **({"version": "V7", "price": float(p["cl"].mid), "depth_1pct_usd": r(self._other_depth(p, prices), 2)} if p["cl"]
                    else {"formula": p["formula"]}),
                 **({"volume_24h_usd": r(vols.get(p["pool_id"]), 2)} if p["venue"] == "tradecraft" else {}),
                 **({"volume_24h_usd": r(self.rp_volume[p["venue"]].get(p["pool_id"]), 2)} if p["venue"] in POOL_VOLUME else {}),
                 **({"not_trading_since": p["still"]["since"]} if p.get("still") else {})} for p in self.other_pools]
        return sorted(rows, key=lambda x: -(x["tvl_usd"] or 0))

    def _unquoted(self, venue: str, token: str, cc_reserve, reason: str) -> None:
        if cc_reserve and cc_reserve > 0:
            self.unpriced.append({"venue": venue, "pair": f"CC/{token}", "cc_reserve": cc_reserve,
                                  "reason": reason})

    def _unpriced_json(self, cc_usd) -> list[dict]:
        return sorted(({"venue": p["venue"], "pair": p["pair"], "reason": p["reason"],
                        "tvl_usd": round(float(2 * p["cc_reserve"] * cc_usd), 2)} for p in self.unpriced),
                      key=lambda x: -x["tvl_usd"])

    def _usdcx(self, gecko: dict) -> Decimal:
        """USDCx in dollars from CoinGecko: a positive number, else the last good one (a null or a 0
        stopped every tick before 2026-10-14)."""
        got = _num((gecko.get(USDCX_GECKO) or {}).get("usd"))
        if got is not None and got > 0:
            self.usdcx_last = got
        return self.usdcx_last

    def _usd_series(self, now_ms: int, usdcx_usd: Decimal) -> dict[str, list]:
        """Hourly dollar series per token from Cantex candles (X-CC times CC-USDCX). A market whose last
        bar ended over ``m.CHANGE_MAX_AGE_MS`` ago is left out, so its token falls back to our own
        five-minute samples: a pool that stopped trading keeps its last candle for days."""
        fresh_read = time.time() - self.sources.get("candles", 0) <= VOLUME_MAX_AGE_S
        candles = (self.slow.get("candles") or {}) if fresh_read else {}
        base = next((v for k, v in candles.items() if k.upper() == "CC-USDCX"), None)
        fresh = lambda bars: bars and now_ms - (max(c.start_ms for c in bars) + 3_600_000) <= m.CHANGE_MAX_AGE_MS  # noqa: E731
        if not fresh(base):
            return {}
        # a close belongs to the END of its bar
        cc_at = {c.start_ms + 3_600_000: c.close for c in base}
        series = {CC: [(t, float(p * usdcx_usd)) for t, p in sorted(cc_at.items())]}
        for market, bars in candles.items():
            b, _, q = market.upper().rpartition("-")
            if q != CC or not b or not fresh(bars):
                continue
            pts = [(c.start_ms + 3_600_000, float(c.close * cc_at[c.start_ms + 3_600_000] * usdcx_usd))
                   for c in sorted(bars, key=lambda c: c.start_ms) if c.start_ms + 3_600_000 in cc_at]
            if pts:
                series[b] = pts
        return series

    # === one tick ==========================================================

    async def tick(self) -> None:
        """One tick. ``tick_no`` advances even when it fails: a failed slow tick used to repeat the slow
        refresh (40 s of candles, a call per Tradecraft pool) on every tick until it passed. A tick that
        runs past ``TICK_WARN_S`` is logged as a warning, failed or not: each venue's read has its own
        limit (``READ_S``), and this says when they add up to more than the five minutes between ticks."""
        began = time.monotonic()
        try:
            await self._tick()
        finally:
            self.tick_no += 1
            if (took := time.monotonic() - began) > TICK_WARN_S:
                log.warning("tick %d took %.0f s, over %d s: the next one starts late", self.tick_no, took,
                            TICK_WARN_S)

    def _file_record(self, path: Path) -> dict:
        """A file weekly.py writes at 00:20 and 06:20 UTC (weekly/days.json, api/v1/volume.json), for the
        venue pages' Overview: read again when it changes; the last good read while it cannot be read; {}
        when there has been none (the Overview then says it had no ledger, never another figure quietly)."""
        held = self.file_records.get(str(path)) or {}
        try:
            mt = path.stat().st_mtime_ns
        except OSError:
            return held.get("doc") or {}
        if held.get("mt") != mt:
            doc = load_json(path, None)
            if isinstance(doc, dict):
                held = self.file_records[str(path)] = {"mt": mt, "doc": doc}
        return held.get("doc") or {}

    def _section_failed(self, section: str) -> None:
        """Inside an ``except``: log the failure with its traceback and name ``section`` in summary.json
        ``sections_failed``. The section is left out of this tick; the rest is published."""
        log.exception("%s: failed, left out of this tick", section)
        self.sections_failed.append(section)

    def _pair_fees(self, now: int) -> None:
        """Cantex's network fee per pair, as its own quotes named it (``<state>/quote_check.json``),
        while the record is fresh; otherwise every pair takes the venue's point (model.NETWORK_FEE)."""
        rec = load_json(self.state / "quote_check.json", {})
        m.PAIR_FEE_CC.clear()
        if now - rec.get("t", 0) <= PAIR_FEE_MAX_AGE_S:
            for tok, fee in (rec.get("cantex_fee_cc") or {}).items():
                if (d := _num(fee)) is not None and d > 0:
                    m.PAIR_FEE_CC[("cantex", frozenset((CC, m.key(tok))))] = d
            # OneSwap's differs by direction (carved from what is sold): "CC>USDCX", "USDCX>CC"
            for pair, fee in (rec.get("oneswap_fee_cc") or {}).items():
                frm, _, to = pair.partition(">")
                if to and (d := _num(fee)) is not None and d > 0:
                    m.PAIR_FEE_CC[("oneswap", frm, to)] = d

    async def _tick(self) -> None:
        started = time.monotonic()
        now = int(time.time())
        now_ms = now * 1000
        self._pair_fees(now)
        self.stale_feeds, self.pairs_failed, self.sections_failed, self.connect_failed = {}, [], [], set()
        self.books_unread, self.book_states = {}, {}
        self.infos, self.pool_usd, self.cc_near = {}, {}, {}
        self.guards.begin(now)
        self.counted = {}
        # A core venue that does not answer is left out of this tick: none of its prices are shown (an
        # older read is never passed off as current), its row says down, and the rest is published.
        cx_states, cx_volume, tickers = [], {}, []
        try:
            async def read_cantex() -> tuple:
                return await self.cantex.pool_states(), await self.cantex.volume(), await self.cantex.tickers()
            cx_states, cx_volume, tickers = await _within(read_cantex(), CORE_READ_S, "cantex")
            cx_states = self._guarded("cantex", cx_states)
            self.cx_stats = {"t": now, "volume": cx_volume, "tickers": tickers}
            self.fresh["cantex"] = now
            self._core_up("cantex", now)
        except Exception as exc:  # noqa: BLE001
            self._core_down("cantex", now, exc)
            cx_states = []
            # its 24h volume and tickers are rolling day figures: the last read stands in for an hour
            if self.cx_stats and now - self.cx_stats["t"] <= CX_STATS_MAX_AGE_S:
                cx_volume, tickers = self.cx_stats["volume"], self.cx_stats["tickers"]
        try:
            async def read_tradecraft() -> tuple:
                return await self.tradecraft.pool_states(), await self.tradecraft.pools()
            tc_states, tc_pools = await _within(read_tradecraft(), CORE_READ_S, "tradecraft")
            tc_states = self._guarded("tradecraft", tc_states)
            self._core_up("tradecraft", now)
        except Exception as exc:  # noqa: BLE001
            self._core_down("tradecraft", now, exc)
            tc_states, tc_pools = [], []
        self.tc_v7 = []
        if "tradecraft" not in self.down and (read_v7 := getattr(self.tradecraft, "v7_pools", None)):
            try:  # its V7 pools fail alone: the V4 pools stand without them, and summary.json names what failed
                self.tc_v7, unread = await _within(read_v7(), CORE_READ_S, "tradecraft v7")
                self.sections_failed += [f"tradecraft_v7:{i.partition(' #')[0]}" for i in unread]
                if not unread:  # a pool that failed to read is not off its list
                    self.guards.listed("tradecraft", {p.pool_id: f"{p.a.id}/{p.b.id}{venue_history.V7_TAG}" for p in self.tc_v7}, "v7")
                fee = lambda p: self.guards.fee("tradecraft", p.pool_id, f"{p.a.id}/{p.b.id}{venue_history.V7_TAG}", p.fee)  # noqa: E731
                self.tc_v7 = [p if f == p.fee else dataclasses.replace(p, fee=f) for p in self.tc_v7 if (f := fee(p)) is not None]
            except Exception:  # noqa: BLE001
                self._section_failed("tradecraft_v7")
        write_json(self.state / "core_out.json", self.core_out)
        self.unpriced = []
        slow = self.tick_no % SLOW_EVERY == 0 or not self.slow
        if slow:
            markets = []
            if "cantex" not in self.down:
                try:
                    markets = await _within(self.cantex.markets(), READ_S, "cantex markets")
                except Exception as exc:  # noqa: BLE001
                    log.warning("cantex markets: %s", exc)
            await self._refresh_slow(tc_states, markets)
        gecko = await self._gecko()
        if gecko:
            self.slow["gecko_last"] = gecko

        # What every figure is computed from fails the tick on purpose: CC's instrument and the pools
        # (``_books``, ``_reserve_venues``), the pools marked not trading, the CC price, each token's
        # price (``_prices``) and every venue's markets (``_hops``). Published without them every number
        # would be wrong; the last good files stay up and summary.json says the tick failed. Everything
        # computed from them below is isolated, a token, a pair or a section at a time, so one bad value
        # leaves out only itself: on 29 Nov 2026 one CC pair no venue could fill at $500K raised in the
        # ladder and 14 ticks failed, nothing published for an hour.
        fees_cc, lp_fees_cc = _num(cx_volume.get("fees_cc")), _num(cx_volume.get("lp_fees_cc"))
        lp_share_cx = lp_fees_cc / fees_cc if fees_cc and lp_fees_cc is not None else Decimal("0.9")
        books = self._books(cx_states, tc_states, tc_pools, lp_share_cx)
        await self._reserve_venues(books, cx_states)
        candidates = self._still_since(books, now)
        usdcx_usd = self._usdcx(gecko)
        got = _num((gecko.get(USDC_GECKO) or {}).get("usd"))
        self.usdc_usd = got if got is not None and got > 0 else None
        stable = books.get(USDCX)
        if not stable:
            raise RuntimeError("no CC/USDCx pool on any venue")
        self.over = {}
        t_ob, t_books, _, temple_cc_book = await self._temple_spot(books, usdcx_usd)
        k_ob, k_books, kora_cc_book = await self._clob_spot("kora", books, usdcx_usd)
        e_ob, e_books, edel_cc_book = await self._clob_spot("edel", books, usdcx_usd)
        cc_read = {"temple": temple_cc_book, "kora": kora_cc_book, "edel": edel_cc_book, "rocky": await self._rocky_cc(usdcx_usd)}
        try:
            self._judge_prices(books, usdcx_usd, (t_ob, k_ob, e_ob), (t_books, k_books, e_books), cc_read)
        except Exception:  # noqa: BLE001  # a check that fails takes no price off the site
            self._section_failed("book_prices")
        # Temple's CC/USDCx book is one of the CC/USDCx markets: it weighs in the CC price by its depth
        # (as every token's price weighs its venues) and joins every CC/USDCx comparison (best
        # execution, the scanner, the paper router, the dollar routes' CC leg); the token list and the
        # pool tables stay the pools'. Kora's CC/USDCx book the same way, from 2026-11-23, Edel's from
        # 2026-12-15 (empty on both sides that day, so in nothing until it quotes), and Rocky's
        # CC-USDCX book from 2026-11-30 (about $3.2K within 1% of its mid that day, past the $1K floor a
        # two-swap route through it needs; asked directly it fills small sizes and "cannot fill" the rest).
        cc_books = {v: b for v, b in cc_read.items() if b is not None and b.bids and b.asks}
        cc_markets = {**stable, **{v: m.CCBook(v, next(iter(stable.values())).token, b) for v, b in cc_books.items()}}
        self.still_prev, self.still = self.still, {}  # last tick's marks: what Rocky's pegged books are read by
        cc_markets = self._still_cc_markets(cc_markets, candidates, usdcx_usd, now)
        cc_usd = m.cc_price_usd(cc_markets, usdcx_usd)
        self.cc_usd_last = cc_usd
        self.rp_volume["supanova"] = {k: v * float(cc_usd) for k, v in self.rp_volume["supanova"].items()}  # was in CC
        self.cc_depth = m.cc_depths_usd(cc_markets, usdcx_usd)  # what that price was weighed by
        # a venue's tokens are valued through its own CC/USDCx market only when that market holds $1K or
        # more: a $47 pool 20% off moved every price on its venue 20% (replay, 2026-10-15). A CC book is
        # kept whatever its size: a book venue has no pools to value through it, so its entry shows only
        # in CC's premium by venue (checked for Rocky's small CC book, 30 Nov 2026)
        self.cc_at = {v: p.mid * usdcx_usd for v, p in cc_markets.items()
                      if isinstance(p, m.CCBook) or 2 * p.cc_reserve * cc_usd >= MIN_MARKET_USD}

        ob, ob_books, rocky_spot_vol = await self._rocky_spot(books, cc_usd, usdcx_usd, (t_ob, k_ob, e_ob),
                                                              candidates)
        for src in (t_ob, k_ob, e_ob):
            for k, v in src.items():
                ob.setdefault(k, {}).update(v)
        for src in (t_books, k_books, e_books):  # Temple's, Kora's and Edel's token books, in Rocky's shape
            for k, v in src.items():
                for b in v.values():
                    held = ob_books.setdefault(k, {})
                    held[_book_name(held, b)] = (b, m.quote_key(b.symbol))
        try:  # each perp venue fails alone inside; a failure of the whole leaves perps.json as it was
            perps = await self._perps(gecko, cc_usd, now)
        except Exception:  # noqa: BLE001
            self._section_failed("perps")
            perps = None
        self._still_pools(books, candidates, cc_usd, ob, now)
        # the comparisons leave out every pool marked not trading (its rows still list it)
        cmp_books = {k: {v: p for v, p in pools.items() if (v, k) not in self.still}
                     for k, pools in {**books, USDCX: cc_markets}.items()}
        base = self._prices(books, cc_usd, ob)
        self._still_others(candidates, base, now)
        prices = self._with_other_pools(base, books, cc_usd, ob)
        await self._cardiv(prices)
        self.coins = self._coins(prices, now) if self.optional.get("supanova") else None
        # from here on every figure is made of the volumes that hold (31 Dec 2026)
        cx_volume, tickers, rocky_spot_vol = await self._judge_volumes(
            cc_usd, cx_volume, tickers, rocky_spot_vol, perps or [], ob, {"kora": k_books, "edel": e_books}, now)
        hops = self._hops(books, cc_markets, ob_books, prices)

        try:  # without it each token's history falls back to our own samples
            series = self._usd_series(now_ms, usdcx_usd)
        except Exception:  # noqa: BLE001
            self._section_failed("candle_series")
            series = {}
        self._mark_steps(now)
        self.marketless = self._marketless(books, ob, cc_usd, prices)
        self._record(now, cc_usd, prices)
        own = self._own_series()

        self.book_only = book_only(books, ob)
        self.pool_only = self._pool_only(books, ob, prices)
        tokens = self._tokens(books, cc_usd, tickers, series, own, now_ms, ob, prices)  # a token at a time
        premium = self._premium(books, cc_usd, gecko, ob, prices, now, quiet=m.idle(tokens))  # likewise
        dollar = self._dollar_routes(books, hops, ob_books, prices, usdcx_usd)
        cc_pairs = self._execution(self._cc_routes(books, hops), cc_usd, prices)  # a pair at a time
        # CC/USDCx stays the default view; order-book tokens in dollars come right after it
        head = cc_pairs[:1] if cc_pairs and cc_pairs[0]["key"] == USDCX else []
        execution = head + self._usd_execution(books, dollar, prices, cc_usd) + cc_pairs[len(head):]
        scan = []
        for k, v in cmp_books.items():  # a token at a time: one that fails leaves out its own trips
            if len(v) > 1:
                try:
                    scan += m.scan({k: v}, cc_usd)
                except Exception:  # noqa: BLE001
                    self._section_failed(f"scan:{k}")
        for k, routes in dollar.items():
            try:
                scan += m.usd_scan(k, routes, cc_usd)
            except Exception:  # noqa: BLE001
                self._section_failed(f"scan:{k}:USD")
        scan.sort(key=lambda x: -x["net_usd"])
        if not self._posts_wait(now):  # the paper desk trades on a full view of the venues that answer
            saved = copy.deepcopy(self.desk)  # a desk that fails halfway is put back as it was
            try:
                self._paper(cmp_books, cc_usd, cc_usd / prices[USDCX], scan, now)
            except Exception:  # noqa: BLE001
                self.desk = saved
                self._section_failed("paper")
        try:  # failed, lp.json keeps its last content (its own ``t`` says when)
            lp_doc = {"t": now, "pools": self._lp(books, cc_usd, tickers, tc_states),
                      "unpriced_pools": self._unpriced_json(cc_usd), "other_pools": self._other_json(prices)}
        except Exception:  # noqa: BLE001
            self._section_failed("lp")
            lp_doc = None
        try:
            cc_24h = self._cc_volume(books, tickers, tc_states, cc_usd, now)
        except Exception:  # noqa: BLE001
            self._section_failed("cc_volume")
            cc_24h = None
        # the heartbeat itself: a summary that cannot be built fails the tick on purpose
        summary = self._summary(cc_usd, cx_volume, gecko, series, now_ms, books, now,
                                time.monotonic() - started, cc_24h=cc_24h, tokens=tokens)
        try:  # failed, venues.json keeps its last content, and the venue pages and their history wait
            venues = self._venues(summary["cantex_24h"]["volume_usd"], rocky_spot_vol, perps or [], now)
        except Exception:  # noqa: BLE001
            self._section_failed("venues")
            venues = None
        try:
            self._judge_depths(tokens)
        except Exception:  # noqa: BLE001
            self._section_failed("depths")
        self.odd = self.guards.end()
        if self.odd:
            summary["odd"] = self.odd  # what a venue answered that cannot be so (guards.py; the watchdog tells the owner)
        if changed := self.guards.fee_changes():  # taken at once, and told to the owner (watchdog.py)
            summary["fee_changes"] = changed
        if self.guards.state["ended"]:  # volumes that were in doubt in the last two days, and how it ended
            summary["volume_doubts_ended"] = self.guards.state["ended"]
        self.seen_at = {t["key"]: {v: (float(x["price_usd"]), float(x.get("depth_1pct_usd") or 0)) for v, x in t["venues"].items()
                                   if x.get("price_usd") and not x.get("not_trading_since")} for t in tokens}
        # CC has no row among the tokens, so until 31 Dec 2026 a frozen CC book was held against nothing (``_off_market``)
        self.seen_at[CC] = {v: (float(p.mid * usdcx_usd), float(self.cc_depth[v])) for v, p in cc_markets.items()}
        self.guards.state |= {"seen": self.seen_at, "cc_usd": float(cc_usd)}
        try:
            self._weigh_lists(lp_doc, venues, perps or [])
        except Exception:  # noqa: BLE001
            self._section_failed("list_weights")
        write_json(self.state / "guards.json", self.guards.state)
        try:  # what the figures below leave out, said in every file they go to (29 Dec 2026)
            self.not_read = self._gaps(venues, now, [
                *cc_books.values(), *(b for vs in (*ob_books.values(), *self.rocky_pegged.values()) for b, _ in vs.values())])
        except Exception:  # noqa: BLE001
            self._section_failed("gaps")
        left = gaps.of(self.not_read, "prices")
        summary["not_read"] = self.not_read
        if any(self.unread_elsewhere.values()):  # Temple's have a field of their own; the watchdog tells the owner of both
            summary["unread_markets"] = {v: u for v, u in self.unread_elsewhere.items() if u}
        if venues is not None:
            venues["not_read"] = self.not_read
            venues["spot_volume_leaves_out"] = gaps.outside_total(self.not_read)
        if lp_doc is not None:
            lp_doc["not_read"] = left
        for c in CLOB:
            if self.clob_volume[c] and not _volume_published(c):  # read, not published: for our own look only
                log.info("%s 24h volume as the venue reports it (not published): %s", c,
                         {s: round(v) for s, v in sorted(self.clob_volume[c].items())})

        write_json(self.api / "tokens.json", {"t": now, "tokens": tokens, "supply_source": SUPPLY_SOURCE,
                                              "not_read": self.not_read})
        write_json(self.api / "premium.json", {"t": now, "assets": premium, "not_read": left})
        # ``pairs_failed`` (from 2026-11-30, last): the pairs that could not be computed this tick, left out
        # of ``pairs`` with the error, so a reader can tell a pair that failed from one no longer compared
        try:  # each pair against outside prices (model.reference_marks; 4 Dec 2026)
            m.reference_marks(execution, premium)
        except Exception:  # noqa: BLE001
            self._section_failed("reference_marks")
        write_json(self.api / "execution.json", {"t": now, "sizes_usd": list(m.SIZES_USD),
                                                  "network_fee": m.fee_table_json(), "pairs": execution,
                                                  "pairs_failed": self.pairs_failed,
                                                  "off_reference_limit": m.OFF_REFERENCE, "not_read": left})
        try:
            # an hour a core venue just dropped out of is left unrecorded: it would credit its rivals with it.
            # In an outage (``OUTAGE_S``) the hours are recorded without it, and ``read`` says so.
            # ``read``: the venues read this tick, so a reader can drop an hour that compared a venue
            # whose books were not read (Temple counted only when its keyed books were)
            if not self._posts_wait(now):
                read = ({v for v in self.live if v != "temple"} | {v for v in CORE if v not in self.down}
                        | ({"temple"} if self.temple_priced or self.temple_cc_book else set()))
                exec_history.record(self.state / "exec", now, execution, m.fee_table_json(), read=sorted(read))
        except Exception:  # noqa: BLE001
            self._section_failed("execution_history")
        # each route carries its own cost_cc: every venue's network fee, plus the CC/USDCx leg's on a
        # route through a pool
        write_json(self.api / "scan.json", {"t": now,
                                            "swap_cost_cc": {v: float(m.swap_cost_cc(v, cc_usd)) for v in
                                                             ("cantex", "tradecraft", "oneswap", "poolparty", "rocky",
                                                              "temple", "kora", "edel")},
                                            "min_usd": float(m.MIN_ROUTE_USD), "routes": scan})
        write_json(self.api / "desk.json", self.desk)
        write_json(self.state / "pools_still.json", self.pool_still)
        write_json(self.state / "books_still.json", self.watch.state)
        if lp_doc is not None:
            write_json(self.api / "lp.json", lp_doc)
        pools_doc = {
            "t": now, "cc_usd": float(cc_usd),
            "pools": {k: {v: m.pool_to_json(p) for v, p in pools.items()} for k, pools in books.items()},
            # every dollar-quoted book by token and market (Rocky's in USDCx and USDC.B, Temple's in USDC,
            # Kora's in USDCx and trUSD; ``counts_as``: the token its quote counts as while the two trade within 1%,
            # ``m.COUNTS_AS``); CC's own books on Temple and Kora sit under CC, so the MCP quote prices
            # CC/USDCx on them too. A market name another venue's book already holds is listed with its
            # venue in front (``_book_name``).
            # ``over_supply``: its sides that show more than exists (supply.py), out of depth and exit
            "books": {k: {name: self._book_json(b, q) for name, (b, q) in vs.items()} for k, vs in ob_books.items()}
            | ({CC: _cc_books_json(self, cc_books)} if cc_books else {}),
            # books quoted in a dollar token their venue has no USDCx market for (Rocky's USDM1 books): a
            # token's market there at $1 a unit while its price holds within 1% of the token's price
            # elsewhere, in its depth and its venue's; no route takes them, so they are not under ``books``
            "pegged_books": {k: {name: self._book_json(b, q) for name, (b, q) in vs.items()}
                             for k, vs in self.rocky_pegged.items()},
            "pegged_left_out": list(self.rocky_off_peg),
            # pools of two other tokens a route can take (named, priced the venue's way: m.venue_hops)
            "other_pools": [{"venue": o["venue"], "a": m.key(o["a"]), "b": m.key(o["b"]), "ra": str(o["ra"]),
                             "rb": str(o["rb"]), "formula": o["formula"], "fee": str(o["fee"]),
                             "usd": r(self._other_tvl(o, prices), 2)}
                            for o in self.other_pools if o["hop"] is not None and o["formula"] and not o.get("still")
                            and (self._other_tvl(o, prices) or 0) >= MIN_MARKET_USD],
            # Tradecraft's V7 pools a route can take: price, liquidity by tick and what each holds
            # (m.cl_from_json); apart from ``other_pools``, which two reserves and a formula price
            "cl_pools": [{"venue": o["venue"], "pair": f"{m.key(o['a'])}/{m.key(o['b'])}{o['tag']}", "version": "V7",
                          **m.cl_to_json(o["cl"], m.key(o["a"]), m.key(o["b"])), "usd": r(self._other_tvl(o, prices), 2)}
                         for o in self.other_pools if o["cl"] and o["hop"] is not None and not o.get("still")
                         and (self._other_tvl(o, prices) or 0) >= MIN_MARKET_USD],
            # pools whose reserves stood still while their price left the market: listed above, priced
            # by nothing, in no route
            "not_trading": self._still_json(),
            # the venues and books in none of the above because they could not be read (gaps.py)
            "not_read": left}
        write_json(self.api / "pools.json", pools_doc)
        try:  # the market as it stood this tick, so a trade can be checked afterwards (market_archive.py)
            market_archive.record(self.state / "market",
                                  _finite(market_archive.reading(pools_doc, tokens, m.fee_table_json()), []))
            if slow:
                market_archive.prune(self.state / "market", now)
        except Exception:  # noqa: BLE001
            self._section_failed("market_archive")
        try:  # what selling each token for dollars nets at any size (exit_cost.py)
            exit_doc = exit_cost.build(_finite(pools_doc, []), tokens, now)
            # the worst so far counts only ticks that read the venues holding most of the depth (both
            # core venues, Temple's books and Rocky's): one not read would make the market look thinner
            # than it was. Pool Party and OneSwap are small; their absence is not waited for
            if not self.down and self.temple_priced and now - self.fresh.get("rocky", 0) <= 600:
                self.exit_worst.update(exit_doc)
            write_json(self.api / "exit.json", self.exit_worst.attach(exit_doc) | {"not_read": left})
        except Exception:  # noqa: BLE001
            self._section_failed("exit")
        write_json(self.api / "history.json", self.history)
        if venues is not None:
            write_json(self.api / "venues.json", venues)
        if perps is not None:
            write_json(self.api / "perps.json", {"t": now, "markets": perps, "not_read": gaps.of(self.not_read, "perps")})
        # a section that failed this tick is shown on the pages as its file last had it
        pages = {"venues": venues, "tokens": {"t": now, "tokens": tokens},
                 "execution": {"t": now, "pairs": execution},
                 "lp": lp_doc if lp_doc is not None else load_json(
                     self.api / "lp.json", {"t": now, "pools": [], "unpriced_pools": [], "other_pools": []}),
                 "perps": {"t": now, "markets": perps} if perps is not None else load_json(
                     self.api / "perps.json", {"t": now, "markets": []}),
                 "summary": summary,
                 # the Overview's books and reserves (this tick's pools.json), the venues' own day records and
                 # the published volume ledger, whose rows its seven days and recent daily bars are
                 "pools": pools_doc, "days": self._file_record(self.out / "weekly" / "days.json"),
                 "ledger": self._file_record(self.api / "volume.json"),
                 # this tick's frozen feeds by their own as-of time (summary.json gets them after the pages):
                 # a venue not read for one says since when on its page
                 "stale_feeds": dict(self.stale_feeds), "not_read": self.not_read}
        if venues is not None:  # without this tick's venue rows the pages and their history wait a tick
            try:  # one hourly reading of every venue's figures, for its page's charts
                live = {s: f for s, f in venue_pages.facts(pages).items() if f["status"] in venue_pages.LIVE}
                # a volume in doubt is no record of ours: the confirmed one is while it stands in for all of it, else none
                out = {v for v, c in self.counted.items() if c["usd"] is None or c["missing"]}
                odd_pages = {}
                for v in venue_pages.VENUES:
                    for row in out & set(v["rows"]):
                        odd_pages.setdefault(v["slug"], {})[_volume_column(row)[1]] = None
                live = {s: {**f, **odd_pages.get(s, {})} for s, f in live.items()}
                # written on every slow refresh too, so the weekly card (weekly.py, its own timer) reads the
                # daily record within minutes of a UTC day closing, not up to an hour later
                took = venue_history.record_hourly(self.vhist, now, live)
                if took:
                    # in the tick of the hourly sample, so a day's markets add up to that day's reading
                    try:
                        venue_history.record_market_readings(self.vhist, now, {
                            s: x for s, x in _market_readings(venues, lp_doc).items() if s not in odd_pages})
                        if self._fresh("tc_v7_volume", now) and "tradecraft" not in odd_pages:
                            use = self._tc_volumes(now)
                            venue_history.record_v7_day(self.vhist, now, {
                                _v7_pool_name(i): use[i] for i in self.slow.get("tc_v7_volume") or {} if i in use})
                    except Exception:  # noqa: BLE001
                        self._section_failed("market_days")
                if took or slow:
                    write_json(self.api / "venue_history.json", venue_history.published(
                        self.vhist, self._file_record(self.out / "weekly" / "days.json")))
            except Exception:  # noqa: BLE001
                self._section_failed("venue_history")
            pages["history"] = self.vhist
            try:  # a page per venue, its share card redrawn every few ticks
                venue_pages.build(self.out, pages, now, cards=self.tick_no % SLOW_EVERY == 0, guard=self.guard,
                                  fresh=self.fresh, failed=self.sections_failed)
            except Exception:  # noqa: BLE001  (one bad page must not fail the tick)
                self._section_failed("venue_pages")
        # alerts and the channel's post of the day wait for a tick with every core venue, or for an outage
        # to last ``OUTAGE_S``: then they run on the venues that answer
        if not self._posts_wait(now):
            # Each is caught: they run after every data file is written, and an exception here failed
            # the tick, so summary.json (the heartbeat) was not refreshed although the data was fresh
            for name, step in (("alerts", lambda: self._alerts(tokens, premium, scan, now)),
                               ("channel_post", lambda: self._morning(tokens)),
                               ("x_post", lambda: self._x_morning(tokens)),
                               ("new_pools", lambda: self._new_pools(lp_doc, tokens, now)),
                               ("new_tokens", lambda: self._new_tokens(tokens, now))):
                if name == "alerts" and self._alerts_wait(now):
                    continue
                try:
                    await step()
                except Exception:  # noqa: BLE001
                    self._section_failed(name)
        # new fields, last, only when there is something to say: the pairs left out of execution.json, the
        # sections that failed and were left out or kept their last file, and the feeds or books whose own
        # as-of time was too old to use (venue or "venue:market" -> that time)
        if self.pairs_failed:
            summary["pairs_failed"] = [p["key"] for p in self.pairs_failed]
        if self.sections_failed:
            summary["sections_failed"] = list(self.sections_failed)
        if self.stale_feeds:
            summary["stale_feeds"] = dict(sorted(self.stale_feeds.items()))
        # the tick's heartbeat, written last: a fresh ``t`` means every file above was written but those
        # ``sections_failed`` names (the watchdog reads it; a tick that failed earlier leaves the last
        # one, then marks it an error)
        write_json(self.api / "summary.json", summary)
        log.info("tick %d: %d tokens, %d on 2 venues, %d routes clear, %.1fs", self.tick_no + 1,
                 len(tokens), sum(len(v) > 1 for v in books.values()),
                 sum(s["clears"] for s in scan), time.monotonic() - started)

    # === alerts ============================================================

    def _price_hour_ago(self, now: int) -> dict[str, float]:
        h = self.history
        idx = next((i for i in range(len(h["t"]) - 1, -1, -1) if h["t"][i] <= now - 3000), None)
        if idx is None or h["t"][idx] < now - 4200:
            return {}  # no sample between 50 and 70 minutes ago
        return {k: col[idx] for k, col in h["usd"].items() if idx < len(col) and col[idx]}

    async def _alerts(self, tokens, premium, scan, now) -> None:
        path = self.api / "alerts.json"
        state = load_json(path, {})
        for feed in (state.get("feed") or [], (state.get("channel") or {}).get("feed") or []):
            gone = [x for x in feed if (x.get("t"), x.get("key")) in WITHDRAWN_ALERTS]
            for x in gone:  # once: the next write no longer has them
                feed.remove(x)
                log.info("alert withdrawn from the feed: %s %s", x["t"], x["key"])
        if repairs.alerts(state, now):
            log.info("alerts corrected: %s", state["corrections"][-1]["text"])
        current = al.evaluate(tokens, premium, scan, self._price_hour_ago(now))
        if "active" not in state:  # first run: learn what is already true, send nothing
            state["active"] = sorted({a.key for a in current})
            state.setdefault("feed", [])
            write_json(path, state)
            return
        al.fire(state, current, now)  # the site's feed: every alert
        for k in ("pending", "next_batch"):  # the 4-hour batches, before 2026-10-08
            state.pop(k, None)
        if "channel" not in state:  # the channel's first run: what is already loud is not news
            state["channel"] = {"active": sorted(a.key for a in current if a.loud)}
        # every loud alert is a price claim: none in the channel without a passing quote check, and a
        # spread only between two venues whose prices are checked (channel.checked_venues)
        checked = self._checked(now)
        allowed = {f"route:{r['token']}:{r['buy_on']}" for r in scan
                   if r.get("clears") and {r["buy_on"], r["sell_on"]} <= checked}
        loud = al.channel(state.setdefault("channel", {}),
                          [a for a in current if a.kind != "route" or a.key in allowed], now) if checked else []
        write_json(path, state)  # recorded before sending: a failed send never duplicates
        if loud:
            await self._telegram(al.channel_html(loud))

    async def _morning(self, tokens) -> None:
        """The channel's post of the day (channel.py): its kind follows the weekday."""
        path = self.state / "channel.json"
        state = load_json(path, {})
        now = datetime.now(UTC)
        if not state:  # first run: start with tomorrow's post, not one at whatever hour this deploys
            write_json(path, {"date": now.date().isoformat(), "posts": []})
            return
        checked = self._checked(now.timestamp())
        kind = channel.due(state, now, checked)
        if kind is None:
            return
        t = int(now.timestamp())
        post = None
        try:
            if kind == "weekly":
                post = channel.weekly_post(self._weekly_card("channel post"), now)
            elif kind == "venue":
                card_v = {p.parent.name: int(p.stat().st_mtime) for p in (self.out / "venues").glob("*/card.png")}
                post, state["venue_turn"] = channel.venue_post(
                    load_json(self.out / "venues" / "published.json", {}), state.get("venue_turn", 0), card_v, checked)
            elif kind == "execution":
                post = channel.execution_post(channel.read_exec(self.state / "exec", t), checked)
            elif kind == "pegs":
                post = channel.pegs_post(self.history, tokens, {x["key"]: x["symbol"] for x in tokens}, t)
        except Exception:  # noqa: BLE001
            log.exception("channel post %s", kind)
        state["date"] = now.date().isoformat()
        state["posts"] = (state.get("posts", []) + [{"t": t, "kind": kind, "sent": post is not None}])[-60:]
        write_json(path, state)  # recorded before sending: a failed send is not retried into a duplicate
        if post is None:
            log.info("channel: nothing to post for %s today", kind)
            return
        await self._telegram(post.html, post.photo)

    def _weekly_card(self, post: str, *also: str) -> dict | None:
        """weekly.json for a Monday post, or None while a self-check finding about this same card stands
        (selfcheck.held, 30 Nov 2026: the 23-29 Nov card left Kora out and nothing stopped its posts), or one
        about what ``also`` names (the X draft's own words hold the X draft alone, selfcheck.DRAFT).
        Held, the channel says nothing that day and the X draft is the next venue's card."""
        w = load_json(self.api / "weekly.json", None)
        for about in ("weekly", *also):
            if why := selfcheck.held(self.state, about, w):
                log.warning("%s: the weekly card is held, a self-check finding stands: %s", post, why)
                return None
        return w

    async def _new_pools(self, lp_doc, tokens, now) -> None:
        """A pool that first holds $1K or more at our prices: one message to the owner's chat (listings.py, 11
        Dec 2026). Marked told only once the message is out, so a failed send is tried again next tick."""
        if lp_doc is None:  # lp.json not built this tick: its pools are read next tick
            return
        path = self.state / "listings.json"
        state = load_json(path, {})
        new = listings.update(state, listings.pool_rows(lp_doc), now)
        contact = os.getenv("CONTACT_CHAT_ID")
        if new and contact:
            names = {v["id"]: v["name"] for v in VENUES}
            if await self._telegram(listings.message(new, tokens, names, now), chat=contact):
                listings.told(state, new, now)
        elif new:  # no owner's chat (a local run): nobody to tell, so nothing waits to be told
            listings.told(state, new, now)
        write_json(path, state)

    async def _new_tokens(self, tokens, now) -> None:
        """A token name first seen with $100K or more near its price: one message to the owner's chat (31 Dec 2026).
        Told once the message is out, as ``_new_pools``. Nothing is joined to an older name here: a venue that renames
        a token looks the same as one that lists another, and only a person can tell them apart."""
        by = {t["key"]: t for t in tokens}
        new = self.guards.new_names({k: float(t.get("depth_1pct_usd") or 0) for k, t in by.items()})
        contact = os.getenv("CONTACT_CHAT_ID")
        names = {v["id"]: v["name"] for v in VENUES}
        for k, usd in sorted(new.items()):
            t = by[k]
            fell = [by[x]["symbol"] if x in by else x for x in self.guards.fell() if x != k]
            if not contact or await self._telegram(listings.token_message(
                    t["symbol"], usd, [names.get(v, v) for v in t["venues"]], fell, now), chat=contact):
                self.guards.name_told(k)
        write_json(self.state / "guards.json", self.guards.state)

    async def _x_morning(self, tokens) -> None:
        """The X post of the day (xpost.py), sent to the founder's chat for him to post by hand."""
        contact = os.getenv("CONTACT_CHAT_ID")
        if not contact:  # never the channel: these are drafts for the founder
            return
        path = self.state / "x.json"
        state = load_json(path, {})
        now = datetime.now(UTC)
        if xauto.on(self.state, now):  # the newer posts run (canton-venues-xauto): one set of drafts, not two
            return
        if not xpost.due(state, now):
            return
        t = int(now.timestamp())
        checked = self._checked(t)
        kind = xpost.SCHEDULE[now.weekday()]
        post = None
        try:
            src = {"now": now, "weekly": self._weekly_card("x post", selfcheck.DRAFT) if kind == "weekly" else None,
                   "published": load_json(self.out / "venues" / "published.json", {}),
                   "card_v": {p.parent.name: int(p.stat().st_mtime) for p in (self.out / "venues").glob("*/card.png")},
                   "samples": channel.read_exec(self.state / "exec", t), "history": self.history, "tokens": tokens}
            post = xpost.build(kind, src, state, checked)
        except Exception:  # noqa: BLE001
            log.exception("x post %s", kind)
        state["date"] = now.date().isoformat()
        state["posts"] = (state.get("posts", []) + [{"t": t, "kind": kind, "sent": post.kind if post else None}])[-60:]
        write_json(path, state)  # recorded before sending: a failed send is not retried into a duplicate
        if post is None:
            log.info("x post: nothing to post today (%s)", kind)
            return
        for body, photo in xpost.messages(post, now):
            if not await self._telegram(body, photo, chat=contact, html=False):
                break  # the rest would arrive without what comes before it

    async def _telegram(self, body: str, photo: str | None = None, chat: str | None = None,
                        html: bool = True) -> bool:
        """Send to the channel (TELEGRAM_CHAT_ID), or to ``chat``; plain text when not ``html``."""
        token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), chat or os.getenv("TELEGRAM_CHAT_ID")
        if not (token and chat):
            return False
        fmt = {"parse_mode": "HTML"} if html else {}
        try:
            # the URL carries the bot token: never log it (httpx is at WARNING)
            if photo:  # Telegram fetches the image from our site; the text goes as its caption
                resp = await self.http.post(f"https://api.telegram.org/bot{token}/sendPhoto", data={
                    "chat_id": chat, "photo": photo, "caption": body, **fmt})
            else:
                resp = await self.http.post(f"https://api.telegram.org/bot{token}/sendMessage", data={
                    "chat_id": chat, "text": body, "disable_web_page_preview": "true", **fmt})
            if resp.status_code != 200:
                log.warning("telegram: HTTP %s", resp.status_code)
            return resp.status_code == 200
        except httpx.HTTPError as exc:
            log.warning("telegram: %s", type(exc).__name__)
            return False

    # === sections ==========================================================

    def _mark_steps(self, now: int) -> None:
        """Record each method step (``STEPS``) once, at the first tick computed the new way. A step with
        ``drops_since`` blanks every token's samples but CC's from that earlier step's time on."""
        h = self.history
        steps = h.setdefault("steps", [])
        for s in STEPS:
            if s["id"] in {x["id"] for x in steps}:
                continue
            since = next((x["t"] for x in steps if x["id"] == s.get("drops_since")), None)
            if since is not None:
                for series in (h["usd"], h["premium"]):
                    for k, col in series.items():
                        if k != CC:
                            series[k] = [None if t >= since else v for t, v in zip(h["t"], col)] + col[len(h["t"]):]
            if (after := s.get("drops_after")) is not None:
                for series in (h["usd"], h["premium"]):
                    for k in s["keys"]:
                        if k in series:
                            series[k] = [None if t >= after else v for t, v in zip(h["t"], series[k])]
            if s.get("drops_keys"):  # this step's keys start afresh: every sample of theirs so far is dropped
                for series in (h["usd"], h["premium"]):
                    for k in s["keys"]:
                        if k in series:
                            series[k] = [None] * len(series[k])
            steps.append({**s, "t": now})

    def _pool_label(self, sym: str) -> str:
        """The name of a token priced by V7 pools alone: its pool's own."""
        o = self._token_others(sym)[0][0]
        return o["a"] if m.key(o["a"]) == sym else o["b"]

    def _marketless(self, books, ob, cc_usd, prices) -> set[str]:
        """The tokens with no market left: no order book and no pool of ``MIN_MARKET_USD`` that trades. Their
        price is the ratio of a few hundred dollars (cBNB on 14 Dec 2026, its $51K pool on Tradecraft not
        answering: $7 of depth, "+36.7%"), shown as a price and never as a move: no sample, no change."""
        out = set()
        for sym in prices:
            if ob.get(sym) or any(2 * p.cc_reserve * cc_usd >= MIN_MARKET_USD
                                  for v, p in books.get(sym, {}).items() if (v, sym) not in self.still):
                continue
            if any(not o.get("still") and (self._other_tvl(o, prices) or 0) >= MIN_MARKET_USD
                   for o, _ in self._token_others(sym)):
                continue
            out.add(sym)
        return out

    def _record(self, now: int, cc_usd: Decimal, prices) -> None:
        h = self.history
        h["t"].append(now)
        n = len(h["t"])
        usd = {CC: float(cc_usd)}
        for sym, price in prices.items():
            if sym not in self.marketless:
                usd[sym] = float(price)
        for sym in set(h["usd"]) | set(usd):
            col = h["usd"].setdefault(sym, [None] * (n - 1))
            col.append(r(usd.get(sym), 8))
        cut = next((i for i, t in enumerate(h["t"]) if t >= now - HISTORY_KEEP_S), 0)
        if cut:
            h["t"] = h["t"][cut:]
            for k in h["usd"]:
                h["usd"][k] = h["usd"][k][cut:]
            for k in h["premium"]:
                h["premium"][k] = h["premium"][k][cut:]

    def _own_series(self) -> dict[str, list]:
        h = self.history
        return {sym: [(t * 1000, v) for t, v in zip(h["t"], col) if v is not None]
                for sym, col in h["usd"].items()}

    def _tokens(self, books, cc_usd, tickers, series, own, now_ms, ob, prices) -> list[dict]:
        vol_cx: dict[str, float] = {}
        for t in tickers:
            base, target = m.key(t["base_currency"]), m.key(t["target_currency"])
            if target == CC:
                vol_cx[base] = vol_cx.get(base, 0) + float(_num(t.get("target_volume")) or 0) * float(cc_usd)
            elif base == CC:
                vol_cx[target] = vol_cx.get(target, 0) + float(_num(t.get("base_volume")) or 0) * float(cc_usd)
        # a volume past its age limit is unknown here too, as in venues.json (it stood in for as long as
        # the read failed): a token on that venue then shows no "not traded"
        now = now_ms // 1000
        tc_live = self._fresh("tc_volume", now) and self._has_volume("tradecraft")
        temple_live = self._fresh("temple_volume", now, TEMPLE_MAX_AGE_S) and self._has_volume("temple")
        tc_vol = self._tc_volumes(now)
        pp_vol, _ = self._pp_volume_usd(cc_usd)
        # Temple's markets in dollars, in USDCx to 29 Dec 2026 and in USDC since (a token's day can hold both),
        # and those quoted in another token. A CC market is credited to its other token, as every CC/USDCx
        # pool's volume is
        temple_vol: dict[str, float] = {}
        for s, v in (self._temple_usd(now)[0] if temple_live else {}).items():
            base, _, quote = s.partition("/")
            k = m.key(quote) if m.key(base) == CC else m.key(base)
            temple_vol[k] = temple_vol.get(k, 0.0) + v
        out = []
        for sym in [*books, *book_only(books, ob), *self.pool_only]:
            try:  # one token that fails is left out of tokens.json this tick, not every token
                out.append(self._token_row(sym, books, cc_usd, series, own, now_ms, ob, prices, vol_cx, pp_vol,
                                           temple_vol, tc_vol, tc_live, temple_live))
            except Exception:  # noqa: BLE001
                self._section_failed(f"tokens:{sym}")
        return sorted(out, key=lambda t: -(t["liquidity_usd"] or 0))

    def _token_row(self, sym, books, cc_usd, series, own, now_ms, ob, prices, vol_cx, pp_vol, temple_vol, tc_vol,
                   tc_live, temple_live) -> dict:
        pools = books.get(sym, {})
        price = prices[sym]
        venues = {}
        for v, p in pools.items():
            venues[v] = {"price_usd": r(self._venue_usd(v, p, cc_usd), 8),
                         "liquidity_usd": r(2 * p.cc_reserve * cc_usd, 2),
                         "depth_1pct_usd": r(m.amm_depth_usd(p, cc_usd), 2),
                         **({"not_trading_since": st["since"]} if (st := self.still.get((v, sym))) else {})}
        vol = vol_cx.get(sym, 0.0) + pp_vol.get(sym, 0.0) + temple_vol.get(sym, 0.0) + sum(self._rp_volume(v, sym) or 0 for v in POOL_VOLUME)
        for v, info in ob.get(sym, {}).items():
            # a book's liquidity is what rests within 1% of mid, not a pool's full reserves
            venues[v] = {"price_usd": info["price_usd"], "liquidity_usd": info["depth_usd"],
                         "depth_1pct_usd": info["depth_usd"], "market": info["symbol"],
                         "spread_bps": info["spread_bps"],
                         # depth summed over several books (Rocky's CBTC: USDCx and USDC.B), the
                         # deepest named in ``market``: said, so no page names one book for the sum (the token page
                         # did until 31 Dec 2026: Temple's "cSOL/SBC book $666,739", of which that book held $400,790)
                         **({"books": info["books"], "markets": info.get("markets") or []} if (info.get("books") or 1) > 1 else {})}
            vol += info.get("volume_24h_usd") or 0  # a book with no ticker row yet has none
        if "tradecraft" in pools:
            vol += sum(v for k, v in tc_vol.items()
                       if k.upper().replace("TC ", "").replace(" LP", "") in
                       (f"CC/{sym}", f"{sym}/CC"))
        vol += sum(v for k, v in self.cardiv_volume.items() if sym in map(m.key, k.split("/")))
        # its pools of two other tokens (11 Dec 2026): markets of it like its CC pools, in its price,
        # depth, reserves, venues and volume; one marked not trading is listed and counts in none
        others = self._other_rows(sym, prices, tc_vol, tc_live)
        vol += sum(x["volume_24h_usd"] or 0 for x in others)
        # Cantex's candles speak for a token only where Cantex is a real part of its market. On 7 Dec 2026
        # its pool held 1% or less of the depth of SBC, CBTC, cSOL, eXAU, BETH, cETH and CHYPE, yet their
        # 24h change and chart were that pool's: CHYPE read -2.71% and drew $62 under a $58.33 price that
        # had moved -6.72% (the pool stood 5.2% over the market), cSOL -1.81% against -3.54%. Elsewhere,
        # and for a token we have sampled ourselves, the series is our own five-minute Canton price
        cx = venues.get("cantex")
        live_others = [x for x in others if "not_trading_since" not in x]
        depth = (sum(x["depth_1pct_usd"] or 0 for x in venues.values() if "not_trading_since" not in x)
                 + sum(x["depth_1pct_usd"] or 0 for x in live_others))
        by_cantex = (cx is not None and "not_trading_since" not in cx
                     and (cx["depth_1pct_usd"] or 0) >= CANDLES_MIN_SHARE * depth)
        candles = series.get(sym) if by_cantex or not own.get(sym) else None
        src = candles or own.get(sym) or []
        week = [(t, v) for t, v in src if t >= now_ms - 7 * 86400_000]
        if not candles:  # own samples every 5 min: the last of each hour, so 168 points span
            hourly: dict[int, tuple] = {}  # the week (its last 168 samples were 14 hours)
            for t, v in week:
                hourly[t // 3_600_000] = (t, v)
            week = list(hourly.values())
        spark = [round(v, 8) for t, v in week][-168:]
        # a Pool Party pool with no volume figure is unknown too, not 0 (its feed sent {} for every pool)
        unknown = (any(v in venues and self._rp_volume(v, sym) is None for v in POOL_VOLUME) or ("tradecraft" in venues and not tc_live)
                   or ("temple" in venues and not temple_live)
                   or any(c in venues and not _volume_published(c) for c in CLOB)
                   or ("poolparty" in venues and sym not in pp_vol)
                   or any(c["usd"] is None or c["missing"] for v, c in self.counted.items() if v in venues)
                   or any(x["volume_24h_usd"] is None for x in live_others))
        traded = None if vol == 0 and unknown else vol > 0
        # under $1K traded in 24h its price is CC's times a frozen pool ratio: a 24h "move" would be
        # CC's (USDM1 -6.6%, six $20 pools -7.1% on 2026-10-15, CC -12.5%), so none is published
        quiet = traded is False or (traded and vol < m.MIN_TRADED_USD) or sym in self.marketless
        # a pool marked not trading is out of every token figure, as it is out of the price: its reserves
        # sit at a price the market left, so they are neither depth anyone gets nor a venue that trades it
        # (OneSwap's CBTC pool counted in CBTC's liquidity and its "6 venues" on 1 Dec 2026)
        live = {v: x for v, x in venues.items() if "not_trading_since" not in x}
        return {
            "symbol": self._pool_label(sym) if sym in self.pool_only else _label(sym, books, ob),
            "key": sym,
            "image": self._logo(sym),
            "price_usd": r(price, 8),
            # two measures, never added on the site: what rests within 1% of the market price, bids and
            # asks together, on every venue that trades it (a pool's from its reserves, a book's from its
            # levels); and the whole reserves of its pools. ``liquidity_usd`` is the old sum of the two
            # (books within 1% plus whole pools), kept for the API's readers and documented as such
            "depth_1pct_usd": r(sum(x["depth_1pct_usd"] or 0 for x in live.values())
                                + sum(x["depth_1pct_usd"] or 0 for x in live_others), 2),
            "reserves_usd": r(sum(x["liquidity_usd"] for v, x in live.items() if "market" not in x)
                              + sum(x["liquidity_usd"] or 0 for x in live_others), 2),
            "venues_trading": sorted(set(live) | {x["venue"] for x in live_others}),
            "liquidity_usd": r(sum(x["liquidity_usd"] for x in live.values())
                               + sum(x["liquidity_usd"] or 0 for x in live_others), 2),
            "volume_24h_usd": r(vol, 2),
            # False when it traded nowhere in 24h (unknown where a venue's volume is): its price is then CC's times a frozen ratio, and alerts and the pegs post
            # skip it (USDM1's pool did not trade for 8 days while CC walked it "off its peg")
            "traded_24h": traded,
            "change_24h": None if quiet else r(m.change(src, now_ms, 86400_000)),
            "change_7d": None if sym in self.marketless else r(m.change(src, now_ms, 7 * 86400_000)),
            "history_source": "cantex candles" if candles else "own samples",
            # how much of it exists by its own registry, that amount's value at our price, and the 24h volume
            # as a share of that value (supply.issued; added 4 Dec 2026)
            **supply.issued((self.supply.get("supply") or {}).get(sym), (self.supply.get("asof") or {}).get(sym),
                            (self.supply.get("read") or {}).get(sym, self.supply.get("t") or 0), price and float(price),
                            vol if traded is not None else None, traded, now_ms // 1000),
            "venues": venues,
            # its pools of two other tokens, one row each: the venue's pair, its price there (the other
            # token's price times the pool's ratio), depth within 1%, whole reserves and 24h volume
            # (the venue's own; null where it gives none)
            "other_pools": others,
            "spark_7d": spark,
        }

    def _other_rows(self, sym, prices, tc_vol, tc_live) -> list[dict]:
        """Token ``sym``'s pools of two other tokens as rows of its own: ``pair`` as lp.json names it,
        ``price_usd`` the token's price in the pool (None when the other token has no price),
        ``depth_1pct_usd`` and ``liquidity_usd`` (both sides at our prices, as lp.json's ``tvl_usd``)
        and ``volume_24h_usd``; deepest first."""
        rows = []
        for o, (mine, other, theirs) in self._token_others(sym):
            theirs_usd = self._px(prices, other)
            # against CC, at the venue's own CC price, as its V4 CC pools are read (``_venue_usd``)
            unit = self.cc_at.get(o["venue"], theirs_usd) if other == CC else theirs_usd
            px = unit * theirs / mine if unit else None
            side = theirs * theirs_usd if theirs_usd else mine * prices[sym]
            vol = (self.rp_volume[o["venue"]].get(o["pool_id"]) if o["venue"] in POOL_VOLUME else
                   tc_vol.get(o["pool_id"]) if o["venue"] == "tradecraft" and (tc_live or o["cl"]) else None)
            rows.append({"venue": o["venue"], "pair": f"{o['a']}/{o['b']}{o['tag']}", "vs": other,
                         **({"version": "V7"} if o["cl"] else {}),
                         "price_usd": r(px, 8) if px is not None else None,
                         "depth_1pct_usd": r(m.cp_depth_usd(side), 2),
                         "liquidity_usd": r(self._other_tvl(o, prices), 2),
                         "volume_24h_usd": r(vol, 2) if vol is not None else None,
                         **({"not_trading_since": o["still"]["since"]} if o.get("still") else {})})
        return sorted(rows, key=lambda x: -(x["depth_1pct_usd"] or 0))

    def _premium(self, books, cc_usd, gecko, ob, prices, now: int | None = None,
                 quiet: set[str] = frozenset()) -> list[dict]:
        """Each token against its outside price or its $1 peg. A ``quiet`` token (under $1K traded in
        24h, ``m.idle``) shows no figure: its price only follows CC through a frozen pool ratio (USX and
        USDM1 read -4% "off their peg" on 2026-10-15 having traded $252 and $132)."""
        rows = []
        h = self.history
        n = len(h["t"])
        now = now or int(time.time())

        def keep(sym, val):
            col = h["premium"].setdefault(sym, [None] * (n - 1))
            col.extend([None] * (n - 1 - len(col)))
            col.append(r(val, 6))

        # a token on an order book alone (Temple's BETH) has no pools: its books give its price and per venue
        candidates = [(CC, None)] + [(s, p) for s, p in books.items()] + [(s, {}) for s in book_only(books, ob)]
        for sym, pools in candidates:
            try:  # one token that fails is left out of premium.json this tick, not every token
                missing = "no reference price"
                if sym in m.REFERENCES:
                    gid, label = m.REFERENCES[sym]
                    if gid.startswith("spot:"):  # a metal's spot price, while its market trades (_metal)
                        ref = self.metal_spot.get(gid[5:])
                        if not m.metals_open(now):
                            missing = "spot market closed"
                    else:  # a CoinGecko price, while it is fresh
                        ref = _gecko_usd(gecko, gid, now)
                    kind = "reference"
                elif sym in m.NO_SPOT:
                    rows.append({"key": sym, "kind": "reference", "reference": m.NO_SPOT[sym],
                                 "status": "no spot price connected"})
                    continue
                elif sym in m.STABLES:
                    gid, label, ref, kind = None, "1.00 peg", 1.0, "peg"
                else:
                    continue
                if sym != CC and sym in quiet:
                    rows.append({"key": sym, "symbol": _label(sym, books, ob), "kind": kind,
                                 "reference": label, "status": "traded under $1K in 24h"})
                    continue
                canton = cc_usd if sym == CC else prices[sym]
                if ref is None:
                    rows.append({"key": sym, "kind": kind, "reference": label, "status": missing})
                    continue
                prem = m.premium(canton, Decimal(str(ref)))
                per_venue = {}
                if pools:
                    for v, p in pools.items():
                        if (v, sym) in self.still:  # not trading: its price is no Canton price
                            continue
                        pv = m.premium(self._venue_usd(v, p, cc_usd), Decimal(str(ref)))
                        per_venue[v] = r(pv, 6)
                for v, info in ob.get(sym, {}).items():
                    per_venue[v] = r(m.premium(Decimal(str(info["price_usd"])), Decimal(str(ref))), 6)
                if sym == CC:  # each CC/USDCx market on its own: the pools' gap to Temple's book shows here
                    per_venue = {v: r(m.premium(px, Decimal(str(ref))), 6) for v, px in self.cc_at.items()}
                row = {
                    "key": sym,
                    "symbol": CC if sym == CC else _label(sym, books, ob),
                    "kind": kind,
                    "reference": label,
                    "reference_id": gid,
                    "canton_usd": r(canton, 8),
                    "reference_usd": r(ref, 8),
                    "premium": r(prem, 6),
                    "premium_by_venue": per_venue,
                    "status": "ok" if prem is not None else "unit mismatch, excluded",
                }
                keep(sym, prem)  # recorded only once its row is whole
                rows.append(row)
            except Exception:  # noqa: BLE001
                self._section_failed(f"premium:{sym}")
        for k, col in h["premium"].items():
            col.extend([None] * (n - len(col)))
        return rows

    def _hops(self, books, cc_markets, ob_books, prices) -> dict[str, list]:
        """Every market each venue has this tick, as ``m.Hop``s: its CC pools (Temple's CC book among
        them), its order books, and its pools of two other tokens holding $1K or more at our prices (a
        $353 Tradecraft USDCx/CBTC pool, its price far off, read as a $49 spread on a $10 trade). Each
        pool carries its liquidity, so a route of two swaps skips one under the floor too."""
        hops: dict[str, list] = {}
        for k, pools in {**books, USDCX: cc_markets}.items():
            for v, p in pools.items():
                if (v, k) in self.still:  # not trading: no market for any route
                    continue
                # a CC pool is as deep as its thinner side: sized by CC alone, a pool drained of its token
                # passed the $1K floor and paid out its whole CC side for $1 (re-audit 2026-10-15)
                usd = p.depth_usd() if isinstance(p, m.CCBook) else 2 * min(
                    p.cc_reserve * self.cc_usd_last,
                    p.token_reserve * prices[k] if prices.get(k) else p.cc_reserve * self.cc_usd_last)
                if isinstance(p, m.CCBook) and (q := m.quote_key(p.book.symbol)) != USDCX:
                    hops.setdefault(v, []).append(dataclasses.replace(m.book_hop(p.book, CC, q), usd=usd))
                hops.setdefault(v, []).append(dataclasses.replace(m.pool_hop(p), usd=usd))
        for p in self.other_pools:
            if p["hop"] is not None and not p.get("still") and (tvl := self._other_tvl(p, prices) or 0) >= MIN_MARKET_USD:
                hops.setdefault(p["venue"], []).append(dataclasses.replace(p["hop"], usd=tvl))
        for k, bs in ob_books.items():
            for b, quote in bs.values():
                hops.setdefault(b.venue, []).extend(m.book_hops(b, k, quote, self._counts_as(quote)))
        return hops

    def _cc_routes(self, books, hops) -> dict[str, dict]:
        """For each token: every venue's best route between CC and it, one or two swaps on its own
        markets (``m.Route``), so a venue without a CC pool for the token still competes."""
        out = {}
        for sym, pools in books.items():
            try:  # one token whose routes fail is left out of best execution, not every token
                label = next(iter(pools.values())).token
                routes = {}
                for v, hs in hops.items():
                    paths = m.venue_paths(hs, CC, sym, MIN_MARKET_USD)
                    if paths:
                        routes[v] = m.Route(v, label, CC, sym, tuple(paths),
                                            pools[v].cc_reserve if v in pools else Decimal(0))
                out[sym] = routes
            except Exception:  # noqa: BLE001
                self._section_failed(f"routes:{sym}")
        return out

    def _dollar_routes(self, books, hops, ob_books, prices, usdcx_usd) -> dict:
        """For each token with an order book somewhere: every venue's best route from a dollar token to
        it on its own markets. USDC.B counts as USDCx while it holds within 1% of $1: the same dollar,
        valued alike (at $1 against USDCx at CoinGecko's ~0.9996 it made phantom round trips)."""
        dollar = {USDCX: usdcx_usd}
        if "USDC.B" in prices and abs(prices["USDC.B"] - 1) <= Decimal("0.01"):
            dollar["USDC.B"] = usdcx_usd
        out = {}
        for sym in sorted(ob_books):
            try:  # one token whose routes fail is left out of the dollar pairs and the scan, not every token
                label = (next(iter(books[sym].values())).token if sym in books  # a book-only token: its book's base
                         else next(iter(ob_books[sym].values()))[0].symbol.replace("-", "/").partition("/")[0])
                routes = {v: [m.Route(v, label, d, sym, tuple(paths)) for d in dollar
                              if (paths := m.venue_paths(hs, d, sym, MIN_MARKET_USD))] for v, hs in hops.items()}
                out[sym] = m.DollarRoutes(routes, dollar)
            except Exception:  # noqa: BLE001
                self._section_failed(f"routes:{sym}:USD")
        return out

    def _execution(self, routes, cc_usd, prices) -> list[dict]:
        """A CC pair per token two or more venues can trade with CC, each by its best route. A dollar
        size becomes token amounts at the market prices of CC and the token (the prices every other
        figure uses): at the pools' blend by CC reserve, which Temple's book does not weigh in, a
        "$50K" buy spent 52.2K USDCx and Temple "cost" 4.4% on 2026-10-15, the pools 4.3% over it.

        Each pair is built on its own: one that raises is logged, left out of execution.json this tick
        and named in its ``pairs_failed`` (29 Nov 2026: one CC pair no venue could fill at $500K raised
        in the ladder, and with it every tick for an hour)."""
        out = []
        for sym, pools in routes.items():
            if len(pools) < 2:
                continue
            try:
                mid = cc_usd / prices[sym] if prices.get(sym) else m.blended_mid(list(pools.values()))
                rows = m.ladder(pools, cc_usd, mid)
                out.append({
                    "key": sym,
                    "kind": "cc",
                    "venues": sorted(pools),
                    "symbol": next(iter(pools.values())).token,
                    "mid": {v: r(p.mid, 12) for v, p in pools.items()},
                    # token per CC at market prices: what sizes are converted at and cost_bps is against
                    "market_mid": r(mid, 12),
                    # venues whose pool for this pair is marked not trading: left out of the comparison
                    **({"not_trading": nt} if (nt := {v: st for (v, k), st in self.still.items() if k == sym}) else {}),
                    # a venue that trades this token on an order book (Temple's CC/USDCx, its CBTC/USDCx
                    # after a CC/USDCx order), as a dollar pair names it
                    **({"books": bk} if (bk := {v: {"market": b.market, "fee": float(b.fee)}
                                                for v, p in pools.items() if (b := _book_of(p))}) else {}),
                    "rows": rows,
                    "crossover_usd": {s: m.crossover_usd(rows, s, "cantex", "tradecraft")
                                      for s in ("sell", "buy")},
                })
            except Exception as exc:  # noqa: BLE001
                self._pair_failed(sym, exc)
        return sorted(out, key=lambda p: (p["key"] != USDCX, p["key"]))

    def _pair_failed(self, key: str, exc: Exception) -> None:
        """Inside an ``except``: a best-execution pair that could not be computed, logged with its
        traceback and named in execution.json and summary.json ``pairs_failed``."""
        log.exception("execution %s: failed, left out of this tick", key)
        self.pairs_failed.append({"key": key, "error": f"{type(exc).__name__}: {exc}"[:200]})

    def _usd_execution(self, books, dollar, prices, cc_usd) -> list[dict]:
        """Tokens that also trade on an order book: every venue against dollars, by its best route. A
        pair that raises is left out alone, as in ``_execution``."""
        out = []
        for sym, routes in sorted(dollar.items()):
            if len(routes.venues) < 2:
                continue
            try:
                rows = m.usd_ladder(routes, prices[sym], cc_usd)
                out.append({
                    "key": sym + ":USD", "kind": "usd", "token": sym,
                    "symbol": next(iter(routes.routes.values()))[0].token,  # a book-only token has no pool to name it
                    "venues": routes.venues,
                    "books": {v: {"market": h.market, "fee": float(h.fee)} for v, h in routes.books.items()},
                    **({"not_trading": nt} if (nt := {v: st for (v, k), st in self.still.items() if k == sym}) else {}),
                    "rows": rows,
                })
            except Exception as exc:  # noqa: BLE001
                self._pair_failed(sym + ":USD", exc)
        return out

    def _paper(self, books, cc_usd, mid, scan, now) -> None:
        """The paper desk: one $1K router order a tick (``mid``: USDCx per CC at the market price) and
        every clearing spread booked once."""
        router = self.desk["router"]
        if router.get("v") != 4:
            # v1 (to 2026-10-08) picked and scored fills before network fees; v2 nets each venue's
            # fee (model.NETWORK_FEE) first; v3 (2026-10-14) starts after Temple's CC/USDCx book joined
            # the routing (348 of the 400 v2 fills shown at 15:25 UTC were made without it); v4
            # (2026-10-15) sizes a "$1K" buy at the market CC price (v3 spent ~4% more, at the pools'
            # blend). The record restarts at each change.
            router = self.desk["router"] = {"v": 4, "fills": [], "n": 0, "extra_usd": 0.0, "by_venue": {}}
        pools = books.get(USDCX, {})
        side = "sell" if router["n"] % 2 == 0 else "buy"
        fill = m.route_order(pools, side, m.ROUTER_SIZE_USD, cc_usd, mid) if pools else None
        if fill:
            fill["t"] = now
            router["n"] += 1
            router["extra_usd"] = round(router["extra_usd"] + fill["extra_usd"], 4)
            router["by_venue"][fill["venue"]] = router["by_venue"].get(fill["venue"], 0) + 1
            router.setdefault("since", now)
            router["fills"] = (router["fills"] + [fill])[-DESK_KEEP:]
            router.update(m.router_stats(router["fills"]))

        arb = self.desk["arb"]
        if arb.get("v") != 4:
            # v1 re-booked a standing spread whenever either pool moved at all; v2 (to 2026-10-04)
            # valued Rocky's USDC.B book at the pool premium and booked trips that did not exist; v3
            # (to 2026-10-15) paid USDCx and got USDC.B back at par (54 phantom trips, $221.81 booked).
            # The record restarts at each fix.
            arb = self.desk["arb"] = {"v": 4, "trades": [], "pnl_usd": 0.0, "open": [], "since": now}
        clearing = {f'{r["token"]}:{r["buy_on"]}>{r["sell_on"]}': r for r in scan if r["clears"]}
        # one spread per pool per tick, the best first: four trips selling into the same $6.2K OneSwap
        # pool were booked at once on 14.10 (42 trips, $49.12 on pools a better trip had already used)
        used: set = set()
        for k, route in sorted(clearing.items(), key=lambda kv: -kv[1]["net_usd"]):
            pools = _trip_pools(route)
            if pools & used:
                continue
            used |= pools
            if k in arb["open"]:
                continue  # still the same spread as last tick; booked once, when it opened
            arb["pnl_usd"] = round(arb["pnl_usd"] + route["net_usd"], 4)
            arb["trades"] = (arb["trades"] + [{**route, "t": now}])[-DESK_KEEP:]
        arb["open"] = sorted(clearing)
        day = [t["net_usd"] for t in arb["trades"] if t["t"] >= now - 86400]
        arb["last_24h"] = {"trips": len(day), "net_usd": round(sum(day), 2),
                           "median_net_usd": round(statistics.median(day), 2) if day else None}
        self.desk["pnl"] = (self.desk["pnl"] + [[now, round(router["extra_usd"], 4),
                                                 round(arb["pnl_usd"], 4)]])[-2400:]

    def _lp(self, books, cc_usd, tickers, tc_states) -> list[dict]:
        cx_vol = {}
        for t in tickers:
            pair = {m.key(t["base_currency"]), m.key(t["target_currency"])}
            if CC in pair:
                other = (pair - {CC}).pop() if len(pair) > 1 else CC
                v = float(_num(t.get("target_volume") if m.key(t["target_currency"]) == CC
                               else t.get("base_volume")) or 0)
                cx_vol[other] = cx_vol.get(other, 0) + v * float(cc_usd)
        now = int(time.time())
        tc_vol = self._tc_volumes(now) if self._fresh("tc_volume", now) else {}
        pp_vol, _ = self._pp_volume_usd(cc_usd)
        tc_by_sym = {}
        for st in tc_states:
            if CC in (st.token_a, st.token_b):
                tc_by_sym[m.key(st.token_b if st.token_a == CC else st.token_a)] = st.amm_id
        rows = []
        for sym, pools in books.items():
            for v, p in pools.items():
                tvl = float(2 * p.cc_reserve * cc_usd)
                vol = (cx_vol.get(sym) if v == "cantex" else tc_vol.get(tc_by_sym.get(sym, ""), None)
                       if v == "tradecraft" else pp_vol.get(sym) if v == "poolparty"
                       else self._rp_volume(v, sym) if v in POOL_VOLUME else None)
                rows.append({
                    **({"not_trading_since": st["since"]} if (st := self.still.get((v, sym))) else {}),
                    "venue": v, "pair": f"CC/{p.token}", "tvl_usd": round(tvl, 2),
                    "volume_24h_usd": r(vol, 2), "fee": r(p.fee, 6),
                    "fee_apr": r(m.fee_apr(vol, float(p.fee), float(p.lp_share), tvl), 6)
                    if vol is not None and p.lp_share > 0 else None,
                })
        return sorted(rows, key=lambda x: -x["tvl_usd"])

    def _optional_down(self, now: int) -> dict[str, int]:
        """Each venue read every tick, other than the core two, that has not been read for 10 min: the
        time of its last good read (if none since the start: since when the last summary had it out, else
        the start)."""
        out = {}
        for v in self.optional:
            last = self.fresh.get(v) or self.down_before.get(v) or self.started
            if v != "temple" and now - last > 600:
                out[v] = last
        return out

    def _judge_depths(self, tokens: list[dict]) -> None:
        """Each token's dollars within 1% by venue, CC's among them, against the last tick's (``guards.Guards.depths``)."""
        by: dict[str, dict[str, float]] = {}
        for t in tokens:
            mine = by[t["key"]] = {}
            for v, x in [*t["venues"].items(), *((x["venue"], x) for x in t.get("other_pools") or [])]:
                if not x.get("not_trading_since"):
                    mine[v] = mine.get(v, 0.0) + float(x.get("depth_1pct_usd") or 0)
        by[CC] = {v: float(d) for v, d in self.cc_depth.items()}
        read = ({v for v in self.live if v != "temple" and v not in self.halted} | {v for v in CORE if v not in self.down}
                | ({"temple"} if self.temple_priced or self.temple_cc_book else set()))
        read -= self.guards.cut()  # its books come short of levels: said of the venue, not of each token on it (case T4)
        out: dict[str, set[str]] = {}
        # a book halted or empty that traded is named as that (``_gaps``): one more depth note says it twice (Kora's CBTC, case g2)
        shut = {v: [s for s in x if self.clob_volume.get(v, {}).get(s)] for v, x in self.book_states.items()}
        for v, names in [*self.books_unread.items(), *self.guards.books_out().items(), ("temple", self._temple_unread()), *shut.items(),
                         *((x["venue"], x["names"]) for x in self.guards.found if x["kind"] in ("pool", "size"))]:
            for n in names:  # a book's token, either token of a pool
                out.setdefault(v, set()).update([m.key(gaps.base(n))] if v in m.BOOK_TAKER_FEE else
                                                [m.key(k) for k in n.split(" ")[0].split("/")])
        self.guards.depths(by, read, out, {t["key"]: t["symbol"] for t in tokens})

    def _weigh_lists(self, lp_doc: dict | None, venues: dict | None, perps: list[dict]) -> None:
        """What each name on a venue's list holds now, for the next reading's list to be weighed by
        (``guards.Guards.weigh``): a pool's reserves, a book's dollars within 1%, and the 24h volume of either."""
        vols = {(p["venue"], m.key(p["pair"])): p.get("volume_24h_usd") for part in ("pools", "other_pools")
                for p in (lp_doc or {}).get(part) or []}
        for at, pools in self.pool_usd.items():
            v, _, part = at.partition(":")
            self.guards.weigh(v, {i: (usd, vols.get((v, m.key(n)))) for i, (n, usd) in pools.items()}, part)
        rows = {x["id"]: x.get("markets_24h_usd") for x in (venues or {}).get("venues") or []}
        for v, found in self.infos.items():
            if v == "temple" and not self.temple_read or v in CLOB and v not in self.live:
                continue
            near = {b["symbol"]: b["depth_usd"] for bs in found.values() for b in bs} | self.cc_near.get(v, {})
            unread, traded = {*self.books_unread.get(v, ()), *self.guards.books_out().get(v, ())}, rows.get(v)
            unread |= {s for s, x in self.book_states.get(v, {}).items() if x.startswith("in ")}  # not asked for: SBC had no price
            held = self.guards.state["lists"].get(v, {})
            # one that closed as its token moved to the other dollar trades no more: its last day of volume is no weight
            volume = lambda s: (None if traded is None else 0.0 if v == "temple" and s not in near and m.moved_to(s, self.temple_read)  # noqa: E731, B023
                                else traded.get(s) or 0.0)  # noqa: B023
            self.guards.weigh(v, {s: (None if s in unread else near.get(s, 0.0), volume(s)) for s in held})
        for v, part in [("canborsa", ""), *(("ekiden", x) for x in ("", "V1", "V2"))]:
            mine = {x["symbol"]: x for x in perps if x["venue"] == v and (x.get("version") or "") == part}
            if mine:
                self.guards.weigh(v, {s: tuple(mine.get(s, {}).get(k) or 0.0 for k in ("depth_1pct_usd", "turnover_24h_usd"))
                                      for s in self.guards.state["lists"].get(f"{v}:{part}" if part else v, {})}, part)

    def _book_unread(self, venue: str, symbol: str) -> None:
        held = self.books_unread.setdefault(venue, [])
        if symbol not in held:
            held.append(symbol)

    def _book_state(self, venue: str, symbol: str, state: str) -> None:
        self.book_states.setdefault(venue, {})[symbol] = state

    def _gaps(self, venues: dict | None, now: int, read: list | tuple = ()) -> list[dict]:
        """What this tick's figures leave out (gaps.build). With no venue rows this tick, the last list
        stands: the files it goes with keep their last content too."""
        if venues is None:
            return self.not_read
        since = {**{v: t for v in self.optional if (t := self.fresh.get(v) or self.down_before.get(v))}, **self.down}
        # Temple's keyed books on their own clock: its settled volume, read without a key, goes on without them
        if "temple" not in {r["id"] for r in venues["venues"] if r["status"] == "down"}:
            since["temple"] = self.sources.get("temple_book") or self.temple_book_before
        # Rocky's perps books are read on their own; a stamp of their own when there is one
        since.setdefault("rocky_perp", self.fresh.get("rocky_perp") or since.get("rocky"))
        # a book read and left out for its price is named with that reason (``odd``), not as one that failed
        apart = self.guards.books_out()
        books = {v: left for v, s in self.books_unread.items() if (left := [x for x in s if x not in apart.get(v, ())])}
        unread = self._traded_unread(venues, read)
        self.unread_elsewhere = {v: {s: r(x, 2) for s, x in u.items() if x >= 1000 and s not in books.get(v, ())
                                     and s not in apart.get(v, ()) and s not in self.book_states.get(v, ())}  # we read it: halted, or nobody quotes one side
                                 for v, u in unread.items() if v not in self.halted}
        # a book asked for and not usable is named with that reason; one we never ask for, as not read by us
        if t := {s: v for s, v in self._temple_unread(every=True).items() if s not in books.get("temple", ())}:
            unread["temple"] = t
        if unread and (total := venues.get("spot_volume_24h_usd")) and venues.get("spot_priced_share"):
            # the volume of a book we do not read is not on a market we price: it said 100% with a third outside
            venues["spot_priced_share"] = r(venues["spot_priced_share"]
                                            - sum(x or 0 for u in unread.values() for x in u.values()) / total, 4)
        unread = {v: left for v, u in unread.items() if (left := {s: x for s, x in u.items() if s not in apart.get(v, ())})}
        out = gaps.build(venues["venues"], now, since=since,
                         stale={v: t for v, t in self.stale_feeds.items() if ":" not in v},
                         temple_books=self.temple_priced or self.temple_cc_book or "temple" in apart, books=books, unread=unread,
                         halted=self.halted, odd=self.odd, states=self.book_states,
                         unvalued={"temple": [s for s in self._temple_unvalued(now)[1] if s not in apart.get("temple", ())]},
                         priced={v for vs in self.seen_at.values() for v in vs} | {b.venue for b in read},
                         pairs=[p["key"] for p in self.pairs_failed], coins={"supanova": self.coins} if self.coins is not None else None)
        for x in gaps.of(out, "volume"):  # how much is missing, from our own hourly record: its last 24h figure
            if x["missing"] == "coins":
                continue  # its own size, not the volume of the pools we do read
            slug = next((v["slug"] for v in venue_pages.VENUES if x["venue"] in v["rows"]), None)
            if last := venue_history.last_value(self.vhist, slug, "spot_volume"):
                x["last_volume_usd"], x["last_volume_t"] = last
        return out

    @staticmethod
    def _traded_unread(venues: dict, read) -> dict[str, dict[str, float]]:
        """By venue, the markets that trade by its own report and whose book is in none of our figures, with
        their 24h volume in dollars: quoted in a token we do not take as a dollar (Kora's gold and CBTC against
        trUSD, 16 to 29 Dec 2026), or in another token (Rocky's EXAU-CBTC). Temple's: ``_temple_unread``.
        ``read``: every book this tick's figures are made of, CC's own and the pegged ones among them."""
        have: dict[str, set] = {}
        for b in read:
            have.setdefault(b.venue, set()).add(b.symbol)
        return {v["id"]: u for v in venues["venues"] if v["id"] != "temple" and have.get(v["id"]) and (
            u := {s: float(x) for s, x in (v.get("markets_24h_usd") or {}).items()
                  if (x or 0) > 0 and s not in have[v["id"]] and not m.moved_to(s, have[v["id"]])})}

    def _temple_usd(self, now: int) -> tuple[dict[str, float], list[str], list[str]]:
        """(Temple's 24h volume by market in dollars; the markets of it that its settled-volume report leaves
        out; the markets that traded and that we cannot value). The report is in each market's quote token and
        holds the dollar ones only; every market Temple lists is on its public tickers (``listed_volumes``),
        whose figure equals the report's wherever both have one. cSOL/SBC traded there from 8 Dec 2026 and was
        in no figure of ours until 30 Dec: the alarm for unread markets took its list from the report. A quote
        token is worth its last price on Temple's own USDC (else USDCx) market, CC our price."""
        listed = (self.slow.get("temple_listed") or {}) if self._fresh("temple_tickers", now, TEMPLE_MAX_AGE_S) else {}
        report = self.slow.get("temple_volume") or {}
        last = {tuple(map(m.key, s.split("/", 1))): p for s, (_, p) in listed.items() if p}

        def rate(q: str) -> float | None:
            return (1.0 if q in TEMPLE_DOLLARS else float(self.cc_usd_last) if q == CC and self.cc_usd_last
                    else last.get((q, "USDC")) or last.get((q, USDCX)))
        beyond = {s: v for s, (v, _) in listed.items() if v and v > 0 and s not in report}
        usd = {s: v * x for s, v in {**report, **beyond}.items() if (x := rate(m.key(s.partition("/")[2]))) is not None}
        unvalued = {s for s, v in {**report, **beyond}.items() if v > 0 and s not in usd}
        if (c := self.counted.get("temple")) is not None:  # a figure of its in doubt: what is counted (``_judge_volumes``)
            return dict(c["markets"]), sorted(s for s in beyond if s in c["markets"]), sorted({*unvalued, *c["missing"]})
        return usd, sorted(beyond), sorted(unvalued)

    def _temple_unvalued(self, now: int) -> tuple[list[str], list[str]]:
        """Temple's markets that traded and have no dollar figure of ours: (those its 24h volume here lacks, those that are
        in it all the same). Its own total holds the markets of its report whatever we can value: with every pair moved
        to a new dollar token (case T2, 31 Dec 2026) the page said the whole $14.7M "leaves out 8 markets" and reads low."""
        usd, _, unvalued = self._temple_usd(now)
        report, doubt = self.slow.get("temple_volume") or {}, (self.counted.get("temple") or {}).get("missing") or ()
        more = (self.slow.get("temple_total") or 0) - sum(usd.get(s, 0.0) for s in report)
        whole = {s for s in unvalued if s in report and s not in doubt} if more > max(1.0, 1e-4 * (self.slow.get("temple_total") or 0)) else set()
        return [s for s in unvalued if s not in whole], sorted(whole)

    def _temple_unread(self, every: bool = False) -> dict[str, float | None]:
        """Temple's markets that traded in 24h by its own lists (``_temple_usd``) and had no book read this
        tick, each with its 24h volume in dollars (None where we cannot value it). Only while Temple's keyed
        books are read at all: with none read, the watchdog's own Temple trouble says so. A market whose token
        is read in the other dollar (``m.moved_to``) is closed, not unread: its last day of volume is still in
        the 24 hours. ``every``: those read and left out for what they said too, whose volume is on no price of ours either."""
        if not self.temple_priced and not self.temple_cc_book:
            return {}
        usd, _, unvalued = self._temple_usd(int(time.time()))
        apart = self.guards.books_out().get("temple", set())  # read, and left out with the reason said
        return {s: r(v, 2) if v is not None else None for s, v in sorted({**usd, **dict.fromkeys(unvalued)}.items())
                if v != 0 and (every if s in apart else s not in self.temple_read and not m.moved_to(s, self.temple_read))}

    def _summary(self, cc_usd, cx_volume, gecko, series, now_ms, books, now, took, cc_24h=None, tokens=()) -> dict:
        # CC's change from our own samples of the price shown beside it (depth-weighted, Temple's book
        # in it) once a full day of them follows that step; Cantex's CC-USDCX candles before (its pools
        # read -13.5% on 2026-10-15 while the price shown fell 12.9%)
        step = next((x["t"] for x in self.history.get("steps", []) if x["id"] == "cc-price-depth-weighted"), None)
        own_cc = self._own_series().get(CC, [])
        cc_series = (own_cc if step is not None and now - step >= 86400 + 3600 and own_cc
                     else series.get(CC) or own_cc)
        volume_cc, swaps = _num(cx_volume.get("volume_cc")), _num(cx_volume.get("swap_count"))
        llama = self.slow.get("llama")
        # CC has no row in tokens.json (every pool is against it), so what a token row carries for the
        # table and its page is here: the 7d change, the depth its price is weighed by (each CC/USDCx
        # market within 1% of its own mid, bids and asks together) and the week as the last of each hour
        hourly = {t // 3_600_000: v for t, v in cc_series if t >= now_ms - 7 * 86400_000}
        depth = getattr(self, "cc_depth", None) or {}
        return {
            "t": now,
            "took_s": round(took, 1),
            "status": "ok",
            "cc_usd": r(cc_usd, 8),
            "cc_change_24h": r(m.change(cc_series, now_ms, 86400_000)),
            "cc_change_7d": r(m.change(cc_series, now_ms, 7 * 86400_000)),
            "cc_depth_1pct_usd": r(sum(depth.values()), 2) if depth else None,
            "cc_depth_by_venue": {v: r(d, 2) for v, d in sorted(depth.items(), key=lambda kv: -kv[1])},
            "cc_spark_7d": [round(v, 8) for _, v in sorted(hourly.items())][-168:],
            "cc_global_usd": r(_gecko_usd(gecko, "canton-network", now), 8),
            "cc_image": self._logo(CC),
            # CC's 24h volume on every DEX we read, per venue (``_cc_volume``): the home page's CC card
            "cc_24h": cc_24h,
            # Cantex's own platform figures, every Cantex pool; unknown (Cantex not read for over an hour, or a field missing) is None, never $0 or 0 swaps
            "cantex_24h": {"volume_cc": r(volume_cc, 2),
                           "volume_usd": r(volume_cc * cc_usd, 2) if volume_cc is not None else None,
                           "swaps": int(swaps) if swaps is not None else None,
                           "fees_cc": r(_num(cx_volume.get("fees_cc")), 2)},
            # DefiLlama's figures, while their read is under six hours old
            "ecosystem": llama if llama and now - llama.get("t", 0) <= LLAMA_MAX_AGE_S else None,
            # both counted from tokens.json, by the home page's rule (3 Dec 2026: the summary counted pools
            # only, not order books, and kept pools marked not trading: 20 here, 21 on the page). tokens: every
            # token in tokens.json; on_two_venues: those trading on two or more venues now, order books included
            # and pools marked not trading left out (``venues_trading``)
            "tokens": len(tokens),
            "on_two_venues": sum(len(t["venues_trading"]) > 1 for t in tokens),
            # Temple markets that traded in 24h but whose book we did not read (a quote token with no dollar
            # book there, or a book that failed): what they traded, in dollars (watchdog.py tells the owner). Not
            # one that Temple itself has with a side empty: read, and nothing to do about it
            **({"temple_unread": u} if (u := {k: x for k, x in self._temple_unread().items() if k not in self.book_states.get("temple", ())})
               else {}),
            "venues_priced": [v for v in CORE if v not in self.down] + sorted(self.live - set(self.halted) - {"cardiv"}),
            # venues that answer with every market halted, and since when: volume alone (watchdog.py tells the owner)
            **({"halted": dict(self.halted)} if self.halted else {}),
            # a core venue left out since this time (watchdog.py tells the owner after 30 min)
            "down_since": dict(self.down),
            # any other venue read every tick, out since its last good read; Temple's keyed books, and
            # each outside source's last good read (the watchdog's age limits)
            "optional_down": self._optional_down(now),
            "temple_priced": self.temple_priced,
            "temple_cc_book": self.temple_cc_book,
            # ticks that failed in the last hour (of about 12): the watchdog sees every other one at most
            "failed_ticks_1h": sum(1 for t in self.fail_times if now - t <= 3600),
            "last_error": self.last_error if self.last_error and now - self.last_error["t"] <= 3600 else None,
            # pools whose reserves stood still while their price left the market: in no comparison
            "pools_not_trading": self._still_json(),
            **({"temple_error": self.temple_error} if self.temple_error else {}),
            "sources": dict(sorted({**self.sources, **({"llama": llama["t"]} if llama else {})}.items())),
        }


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--interval", type=int, default=300)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--state", type=Path, help="private records (default: <out>-state, beside the web root)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    c = Collector(args.out, args.state)
    await c.start()
    try:
        while True:
            began = time.monotonic()
            try:
                await c.tick()
            except Exception as exc:  # one bad tick must not stop the service
                log.exception("tick failed")
                now = int(time.time())
                c.fail_times = [t for t in c.fail_times if now - t <= 3600] + [now]
                c.last_error = {"t": now, "error": str(exc)[:300]}
                try:
                    s = load_json(c.api / "summary.json", {})
                    s.update(status="error", error=str(exc)[:300], error_t=now, failed_ticks_1h=len(c.fail_times))
                    write_json(c.api / "summary.json", s)
                except Exception:  # noqa: BLE001
                    # a full disk fails this write too: raised here it left the loop and the process
                    # exited, and systemd restarted it every 30 s into the same failure (infra audit,
                    # 30 Nov 2026). The loop goes on; the watchdog sees the summary age.
                    log.exception("tick failed, and summary.json could not be marked")
            if args.once:
                break
            await asyncio.sleep(max(5, args.interval - (time.monotonic() - began)))
    finally:
        await c.stop()


if __name__ == "__main__":
    asyncio.run(main())
