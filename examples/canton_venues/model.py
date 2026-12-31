"""Pure computations behind Canton Venues: no I/O, everything testable offline.

Every venue pool is reduced to one shape, ``VenuePool``: a CC-paired AMM that
can price a swap in either direction. Prices, premiums, the execution ladder,
the spread scan and the paper desk are all derived from those.
"""

from __future__ import annotations

import math
import statistics
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

CC = "CC"
# $100K to $500K since 28 Nov 2026: the sizes where an order book and a pool part ways.
# A venue whose market cannot fill a size returns nothing there, never a number
SIZES_USD = (100, 1_000, 10_000, 50_000, 100_000, 250_000, 500_000, 1_000_000, 2_000_000)  # $1M and $2M: John Cutrone (Temple), 2 Dec 2026
ROUTER_SIZE_USD = 1_000
MIN_ROUTE_USD = Decimal("0.50")

# Assets with an independent market outside Canton, and what they track. A CoinGecko id, or
# "spot:XAU"/"spot:XAG" for a metal's spot price, which is Ekiden's index for its XAU/XAG perps
# (collect.py): on 2026-10-14 it sat inside Swissquote's interbank bid/ask while PAXG ran +0.25% and
# KAG +1.9% over spot, so a "premium" against them was the token's own premium (eXAG -1.8% shown,
# +0.03% against spot). Stables are measured against the 1.00 peg instead.
REFERENCES = {
    "CC": ("canton-network", "global CC markets"),
    "CETH": ("ethereum", "ETH"),
    # Temple's BETH/USDCx (from 19 Oct 2026; issuer not published) trades at ETH's price: $2,233 against
    # ETH's $2,234 on 30 Oct, where Binance's BETH on BSC, which CoinMarketCap files it under, stood at
    # $2,486. So it is measured against ETH, as cETH is, and says nothing of who issues it
    "BETH": ("ethereum", "ETH"),
    "CBTC": ("bitcoin", "BTC"),
    # BitSafe's CHYPE (trading from 1 Dec 2026) is redeemable one for one for HYPE (its own post, 7 Dec).
    # Against Hyperliquid's five-minute candles our 1,926 readings of 1-7 Dec sat a median 0.11% from
    # HYPE, 93% of them within 0.5% and the widest 1.85%: a premium, as cETH's and CBTC's are
    "CHYPE": ("hyperliquid", "HYPE"),
    "EXAU": ("spot:XAU", "gold spot"),
    "EXAG": ("spot:XAG", "silver spot"),
}
# Tokens that track an outside asset we have no spot price for: the only keyless prices are tokenized
# shares that carry their own premium (SPYx +0.59% and QQQx +0.34% over SPY and QQQ in market hours,
# 2026-10-14), so no premium is shown for these until a spot source is connected.
NO_SPOT = {"SPYE": "SPY", "QQQE": "QQQ"}
STABLES = {"USDCX", "USDC.B", "FRXUSD.B", "USX", "TF-USDT", "USDXLR", "USDM1"}
# A token that traded less than this in 24h raises no alert and leaves the pegs post: its pool barely
# moves, so its dollar price only follows CC's (USDM1, $130 traded in a $102K pool, read +1.03% "off its
# peg" on 2026-10-14 16:47 as Tradecraft's CC/USDCx pool moved)
MIN_TRADED_USD = 1_000


def idle(tokens: list[dict]) -> set[str]:
    """Tokens that did not trade ``MIN_TRADED_USD`` in 24h on venues that publish volume."""
    return {t["key"] for t in tokens if t.get("traded_24h") is False
            or (t.get("traded_24h") and t.get("volume_24h_usd") is not None and t["volume_24h_usd"] < MIN_TRADED_USD)}
# A reference this far off is a unit mismatch (an ounce against a gram, say),
# not a premium; it is reported as unmatched rather than shown as a number.
MAX_PLAUSIBLE_PREMIUM = Decimal("0.25")
# An outside price older than this is not a reference (CoinGecko's last_updated_at)
REFERENCE_MAX_AGE_S = 900
_NEW_YORK = ZoneInfo("America/New_York")


def metals_open(t: int) -> bool:
    """Whether spot gold and silver trade at unix time ``t``: Sunday 18:00 to Friday 17:00 New York
    time, less the daily hour from 17:00 (Pyth's XAU/XAG schedule, read 2026-10-14). Holidays are not
    modelled. Outside it the spot price stands at the last close while Canton keeps trading."""
    d = datetime.fromtimestamp(t, UTC).astimezone(_NEW_YORK)
    if d.weekday() == 5:
        return False
    if d.weekday() == 6:
        return d.hour >= 18
    if d.weekday() == 4:
        return d.hour < 17
    return d.hour != 17


def key(symbol: str) -> str:
    return symbol.upper()


@dataclass(frozen=True)
class VenuePool:
    """A CC/token AMM pool on one venue."""

    venue: str
    token: str  # display symbol of the non-CC side
    cc_reserve: Decimal
    token_reserve: Decimal
    fee: Decimal  # what a swap pays, as a fraction (for display and APR)
    lp_share: Decimal  # part of the fee that goes to liquidity providers
    _out: Callable[[bool, Decimal], Decimal] = field(repr=False, compare=False)
    # how ``_out`` prices, so a pool can be saved and rebuilt (see pool_to_json)
    formula: str = ""        # "cantex": fee on input; "tradecraft": half the fee on each leg
    fee_param: Decimal = Decimal(0)

    @property
    def mid(self) -> Decimal:
        """Token per CC, before fees."""
        return self.token_reserve / self.cc_reserve

    def out(self, sell_cc: bool, amount: Decimal) -> Decimal:
        return self._out(sell_cc, amount)


def blended_mid(pools: list[VenuePool]) -> Decimal:
    """Token per CC across venues, weighted by each pool's CC depth."""
    depth = sum(p.cc_reserve for p in pools)
    return sum(p.mid * p.cc_reserve for p in pools) / depth


def cc_usd(stable_pools: list[VenuePool], usdcx_usd: Decimal) -> Decimal:
    """The pools' CC/USDCx mid, blended by CC reserve, times USDCx's own dollar price."""
    return blended_mid(stable_pools) * usdcx_usd


def cc_price_usd(markets: dict, usdcx_usd: Decimal) -> Decimal:
    """CC in dollars across every CC/USDCx market, pools and order books (``CCBook``) alike, each
    weighted by the dollars it can trade within 1% of its own mid: the rule every token's price uses.

    Until 2026-10-14 CC was the pools' blend by CC reserve, which left out Temple's book: ~$2M within
    1% against ~$7K in all four pools, so the pools' thin quote set the price (0.17-0.51% above
    Temple's mid) and the sign of the CC premium.
    """
    quotes = []
    for p in markets.values():
        px = p.mid * usdcx_usd
        quotes.append((px, p.depth_usd() if isinstance(p, CCBook) else amm_depth_usd(p, px)))
    pools = [p for p in markets.values() if not isinstance(p, CCBook)]
    return weighted_usd(quotes) or cc_usd(pools, usdcx_usd)


def token_usd(pools: list[VenuePool], cc_in_usd: Decimal) -> Decimal:
    return cc_in_usd / blended_mid(pools)


# === order-book venues =====================================================

DEPTH_BAND = Decimal("0.01")  # depth is what trades within 1% of a venue's own mid


def cc_depths_usd(markets: dict, usdcx_usd: Decimal) -> dict[str, Decimal]:
    """Dollars each CC/USDCx market can trade within 1% of its own mid, bids and asks together: the
    weights of ``cc_price_usd``, published as CC's depth (summary.json ``cc_depth_1pct_usd``)."""
    return {v: p.depth_usd() if isinstance(p, CCBook) else amm_depth_usd(p, p.mid * usdcx_usd)
            for v, p in markets.items()}


def book_depth_usd(bids, asks, mid: Decimal, quote_usd: Decimal, band: Decimal = DEPTH_BAND) -> Decimal:
    """Dollars resting within ``band`` of mid on both sides of an order book."""
    lo, hi = mid * (1 - band), mid * (1 + band)
    total = sum((lv.price * lv.size for lv in bids if lv.price >= lo), Decimal(0))
    total += sum((lv.price * lv.size for lv in asks if lv.price <= hi), Decimal(0))
    return total * quote_usd


def amm_depth_usd(pool: VenuePool, cc_in_usd: Decimal, band: Decimal = DEPTH_BAND) -> Decimal:
    """The same measure for a constant-product pool, so AMMs and books weigh alike.

    Moving an x*y=k price by ``band`` takes about R*(sqrt(1+band)-1) of a side worth R, each way.
    """
    return cp_depth_usd(pool.cc_reserve * cc_in_usd, band)


def cp_depth_usd(side_usd: Decimal, band: Decimal = DEPTH_BAND) -> Decimal:
    """What a constant-product pool with one side worth ``side_usd`` trades within ``band`` of its mid,
    both ways: any pool, with CC or without (``amm_depth_usd`` is it for a CC pool)."""
    return 2 * side_usd * (Decimal(str(math.sqrt(1 + float(band)))) - 1)


def weighted_usd(quotes: list[tuple[Decimal, Decimal]]) -> Decimal | None:
    """One price across venues from (price, depth) pairs, weighted by depth within the band."""
    depth = sum(d for _, d in quotes)
    if depth <= 0:
        return None
    return sum(p * d for p, d in quotes) / depth


def premium(canton_usd: Decimal, reference_usd: Decimal) -> Decimal | None:
    """Canton price over the outside price, as a fraction. None if implausible."""
    if reference_usd <= 0:
        return None
    p = canton_usd / reference_usd - 1
    return p if abs(p) <= MAX_PLAUSIBLE_PREMIUM else None


def edge_bps(a: Decimal, b: Decimal) -> float:
    return float((a / b - 1) * 10_000) if b > 0 else 0.0


# === execution ladder ======================================================


def runner_up_bps(outs: dict) -> float:
    """How much the best venue beats the next best, in bps. Against the worst it would only
    measure how thin the smallest pool is."""
    top = sorted(outs.values(), reverse=True)[:2]
    return edge_bps(top[0], top[1]) if len(top) == 2 else 0.0


# Past a 10% loss against the market price no venue is named best: the least bad of several ruinous quotes
# is no place to trade (a $1M CC sale into a pool that returns $222K). The page drew this line on 1 Dec
# 2026 (NO_FILL_BP); from 3 Dec 2026 the API's `best`, `best_net` and `best_venue` draw it too.
NO_BEST_PAST_BPS = 1000


def net_cost_bps(row: dict, v: str) -> float | None:
    """A venue's cost in a ladder row after its network fee, against the same market price as its
    ``cost_bps``, as the page computes it: None where the row has no figure for it."""
    c, o, n = (row.get("cost_bps") or {}).get(v), (row.get("out") or {}).get(v), (row.get("out_net") or {}).get(v)
    if c is None or not o or n is None:
        return c
    return (1 - (1 - c / 10_000) * n / o) * 10_000


NO_BEST_ROW = (f"Every venue that fills this size would lose more than {NO_BEST_PAST_BPS // 100}% of its value "
               "against the market price, so none is named best; out and cost_bps still give each venue's figure.")
NO_BEST_NET_ROW = (f"After network fees every venue that fills this size would lose more than {NO_BEST_PAST_BPS // 100}% "
                   "of its value, so best_net names none; out_net still gives each venue's figure.")
NO_BEST_FEES_ROW = "Network fees take all that every venue returns at this size, so best_net names none."


def drop_ruinous_best(row: dict) -> dict:
    """``best`` and ``best_net`` with their edges set to None where even the best venue would lose more
    than ``NO_BEST_PAST_BPS`` (``best`` by its ``cost_bps``, ``best_net`` after its network fee), and
    ``no_best``, a sentence saying why, so a reader of the row alone sees the reason (3 Dec 2026, F: how
    would they know why it is empty?). Every venue's figures stay in the row."""
    b = row.get("best")
    if b is not None and (row["cost_bps"].get(b) or 0) > NO_BEST_PAST_BPS:
        row["best"], row["edge_bps"] = None, None
    bn = row.get("best_net")
    if bn is not None and (net_cost_bps(row, bn) or 0) > NO_BEST_PAST_BPS:
        row["best_net"], row["edge_net_bps"] = None, None
    if row.get("best") is None:
        row["no_best"] = NO_BEST_ROW
    elif row.get("best_net") is None and "out_net" in row:
        row["no_best"] = NO_BEST_NET_ROW if bn is not None else NO_BEST_FEES_ROW
    return row


# A venue whose own price sits more than this far from the outside price is marked on the best-execution
# chart and table: marked only, never dropped from a comparison or from best, the same rule for every venue
# (John Cutrone, Temple, 2 Dec 2026: a book that lags the market can show best while out of it; F 4 Dec: 1%)
OFF_REFERENCE = 0.01


def reference_marks(pairs: list[dict], premium: list[dict], limit: float = OFF_REFERENCE) -> None:
    """Each execution pair against outside prices, in place as ``pair["reference"]``: what a trade exactly
    at the outside price would cost against the pair's own market price (``sell_cost_bps``,
    ``buy_cost_bps``: the chart's reference line), each venue's own price against it (``gap``, a fraction:
    + means the venue prices the token higher), and the venues more than ``limit`` off (``off``).

    A dollar pair compares each venue's dollar price of the token with its outside price (the figure the
    token page's premium table shows). A CC pair compares each venue's own rate with the outside rate, the
    token's outside price over CC's (global CC markets), so a pool that matches outside markets in CC is not
    marked for the Canton CC price; on CC/USDCx the figure is CC's price. A pair whose outside prices are not
    all read this tick (a closed metals market, a stale price, a token under $1K a day) has no reference."""
    ok = {a["key"]: a for a in premium if a.get("status") == "ok" and a.get("reference_usd")}
    for p in pairs:
        p.pop("reference", None)
        try:
            venues = set(p.get("venues") or [])
            if p.get("kind") == "usd":
                a = ok.get(p.get("token") or p["key"].split(":")[0])
                if a is None or not a.get("canton_usd"):
                    continue
                q = a["reference_usd"] / a["canton_usd"]  # outside over Canton, in the pair's own terms
                gap = {v: g for v, g in (a.get("premium_by_venue") or {}).items() if v in venues and g is not None}
                name = a["reference"]
            else:
                a, c = ok.get(p["key"]), ok.get(CC)
                mid = p.get("market_mid")
                if a is None or c is None or not mid:
                    continue
                outside = c["reference_usd"] / a["reference_usd"]  # tokens per CC at outside prices
                q = outside / mid
                mids = {v: x for v, x in (p.get("mid") or {}).items() if v in venues and x}
                if p["key"] == "USDCX":  # CC/USDCx: CC's price on each venue, in USDCx, against global CC markets
                    gap = {v: x / outside - 1 for v, x in mids.items()}
                    name = c["reference"]
                else:  # the token's price in CC on each venue against its outside price over CC's
                    gap = {v: outside / x - 1 for v, x in mids.items()}
                    name = f"{a['reference']} over {c['reference']}"
            p["reference"] = {"name": name, "sell_cost_bps": round((1 - q) * 10_000, 2),
                              "buy_cost_bps": round((1 - 1 / q) * 10_000, 2),
                              "gap": {v: round(g, 6) for v, g in sorted(gap.items())},
                              "off": sorted(v for v, g in gap.items() if abs(g) > limit)}
        except (KeyError, TypeError, ValueError, ZeroDivisionError, ArithmeticError):
            p.pop("reference", None)  # one pair that will not compute has no reference, the rest keep theirs


def net_of_fees(outs: dict, fee_usd: dict, out_price_usd: Decimal) -> dict:
    """What each venue returns after its network fee: ``fee_usd`` in dollars, taken off in the output
    token at ``out_price_usd`` per unit. ``out_net``, ``best_net`` and ``edge_net_bps`` for a row."""
    net = {v: o - fee_usd[v] / out_price_usd for v, o in outs.items() if o is not None and o > 0}
    net = {v: n for v, n in net.items() if n > 0}
    return {"fee_usd": {v: float(f) for v, f in fee_usd.items()},
            "out_net": {v: float(n) for v, n in net.items()},
            "best_net": max(net, key=net.get) if net else None,
            "edge_net_bps": runner_up_bps(net) if net else 0.0}


def ladder(pools: dict[str, VenuePool], cc_in_usd: Decimal, mid: Decimal) -> list[dict]:
    """What each venue returns at each size, both directions.

    ``mid`` (token per CC, at market prices) converts dollar sizes into token amounts, so every venue is
    asked about exactly the same trade, and is what ``cost_bps`` measures against. A venue given as a ``Route`` takes its best
    path after its network fee per swap; ``swaps`` and ``via`` say which.
    """
    rows = []
    for side in ("sell", "buy"):
        for size in SIZES_USD:
            cc_amount = Decimal(size) / cc_in_usd
            amount = cc_amount if side == "sell" else cc_amount * mid
            # what one unit received is worth: the token on a sell (``mid`` per CC), CC on a buy
            out_usd = cc_in_usd / mid if side == "sell" else cc_in_usd
            picks = {v: _pick(p, side == "sell", amount,
                              lambda path, start=None, v=v: path_fee_usd(v, path, cc_in_usd, start) / out_usd)
                     for v, p in pools.items()}
            starts = {v: _start(p, side == "sell") for v, p in pools.items()}
            outs = {v: o for v, (o, _) in picks.items()}
            filled = {v: o for v, o in outs.items() if o > 0}  # a book that runs out returns 0
            if not filled:  # no venue fills this size (a pair that only order books trade): no row
                continue
            best = max(filled, key=filled.get)
            swaps = {v: len(picks[v][1]) for v in filled}
            fair = amount * mid if side == "sell" else amount / mid  # at the market mid, before fees
            row = {
                "side": side,  # sell = sell CC for the token, buy = buy CC with it
                "size_usd": size,
                "amount_in": float(amount),
                "out": {v: (float(o) if o > 0 else None) for v, o in outs.items()},
                "cost_bps": {v: float((1 - o / fair) * 10_000) for v, o in filled.items()},
                "best": best,
                "edge_bps": runner_up_bps(filled),
                "swaps": swaps,
                "via": {v: via(picks[v][1]) for v in filled if swaps[v] == 2},
                **_route_usd(picks, filled),
                **net_of_fees(filled, {v: path_fee_usd(v, picks[v][1], cc_in_usd, starts[v]) for v in filled},
                              out_usd),
            }
            # what a venue that cannot fill the size does fill, beside its null ``out`` (30 Nov 2026); every
            # field above, ``best`` and the edges among them, stays on full fills alone
            partial = {}
            for v, p in pools.items():
                if outs[v] > 0:
                    continue
                took, got, path = _pick_partial(p, side == "sell", amount, lambda path, start=None, v=v:
                                                path_fee_usd(v, path, cc_in_usd, start) / out_usd)
                if path:
                    sell_cc = side == "sell"
                    partial[v] = _partial_entry(
                        took, took / amount, took * cc_in_usd if sell_cc else took / mid * cc_in_usd, got,
                        took * mid if sell_cc else took / mid, path_fee_usd(v, path, cc_in_usd, starts[v]), out_usd, path)
            if partial:
                row["partial"] = partial
            rows.append(drop_ruinous_best(row))
    return rows


def _pick_partial(p, forward: bool, amount: Decimal, fee_per_swap) -> tuple[Decimal, Decimal, tuple]:
    """``_pick`` for a venue that cannot fill ``amount`` whole: (input it takes, output, path), or
    (0, 0, ()). A ``Route`` by ``Route.partial``; a bare CC book by its walk; a bare pool takes any size,
    so it has no partial fill."""
    if isinstance(p, Route):
        return p.partial(forward, amount, fee_per_swap)
    if isinstance(p, CCBook):
        h = pool_hop(p)
        took, got = h.take(CC if forward else h.b, amount)
        if 0 < took < amount and got - _cost(fee_per_swap)((h,), CC if forward else h.b) > 0:
            return took, got, (h,)
    return Decimal(0), Decimal(0), ()


def _partial_entry(took: Decimal, share: Decimal, filled_usd: Decimal, got: Decimal, fair: Decimal,
                   fee_usd: Decimal, unit_usd: Decimal, path: tuple) -> dict:
    """One venue's partial fill in a ladder row, in the row's own terms: ``amount_in`` what it takes (the
    row's unit), ``filled_usd`` that in dollars, ``filled_share`` that over the size; ``out``, ``cost_bps``
    (against ``fair``, the market's output for the part taken, as a full fill's), ``fee_usd`` and
    ``out_net`` as a full fill's, its route's network fee charged whole; ``swaps`` and ``via`` its path."""
    t = via(path)
    return {"filled_usd": float(filled_usd), "filled_share": float(share), "amount_in": float(took),
            "out": float(got), "cost_bps": float((1 - got / fair) * 10_000), "fee_usd": float(fee_usd),
            "out_net": float(got - fee_usd / unit_usd), "swaps": len(path), **({"via": t} if t else {})}


def _start(p, sell_cc: bool) -> str:
    """The token a venue's trade starts from: CC on a sell of CC, the token on a buy."""
    if isinstance(p, Route):
        return p.frm if sell_cc else p.to
    return CC if sell_cc else key(p.token)


def _route_usd(picks: dict, filled: dict) -> dict:
    """``route_usd``: per venue, the thinnest pool its picked route passes through (books unmeasured),
    so a count of best prices can set aside a two-swap route through a pool smaller than the trade
    (OneSwap's CC to HECTO to tf-usdt counted at $50K through a $49.5K pool, 2026-10-15)."""
    out = {}
    for v in filled:
        sizes = [h.usd for h in picks[v][1] if h is not None and h.usd is not None]
        if sizes:
            out[v] = float(min(sizes))
    return {"route_usd": out} if out else {}


def crossover_usd(rows: list[dict], side: str, a: str, b: str) -> list[float]:
    """Dollar sizes where the better of venues a and b flips (log-interpolated). A row where either
    venue has no positive figure (a book or pool that cannot fill the size: ``out`` holds None there)
    is no point: ``Decimal(str(None))`` raised and, uncaught, failed the whole tick (30 Nov 2026)."""
    key = lambda r: r.get("out_net") or r["out"]  # noqa: E731  (after network fees when known)

    def positive(x) -> bool:
        try:
            return x is not None and math.isfinite(float(x)) and float(x) > 0
        except (TypeError, ValueError):
            return False
    pts = [r for r in rows if r["side"] == side and positive(key(r).get(a)) and positive(key(r).get(b))]
    out = []
    for r0, r1 in zip(pts, pts[1:]):
        e0 = edge_bps(Decimal(str(key(r0)[a])), Decimal(str(key(r0)[b])))
        e1 = edge_bps(Decimal(str(key(r1)[a])), Decimal(str(key(r1)[b])))
        if e0 == 0 or e1 == 0 or (e0 > 0) == (e1 > 0):
            continue
        l0, l1 = math.log(r0["size_usd"]), math.log(r1["size_usd"])
        out.append(math.exp(l0 + (l1 - l0) * e0 / (e0 - e1)))
    return out


# === spread scan ===========================================================


def round_trip(buy_on: VenuePool, sell_on: VenuePool, cc_in: Decimal) -> Decimal:
    """CC back after buying the token on one venue and selling it on the other."""
    return sell_on.out(False, buy_on.out(True, cc_in))


def best_round_trip(buy_on: VenuePool, sell_on: VenuePool, cc_in_usd: Decimal,
                    lo_usd: float = 10, hi_usd: float = 100_000, steps: int = 60) -> tuple[Decimal, Decimal]:
    """The input (CC) that maximises the round trip's gross gain, and that gain.

    The gain is concave in the input for two constant-product pools, so a log
    grid followed by a golden-section refine finds the maximum.
    """
    def gain(x: Decimal) -> Decimal:
        return round_trip(buy_on, sell_on, x) - x

    grid = [Decimal(lo_usd * (hi_usd / lo_usd) ** (i / (steps - 1))) / cc_in_usd for i in range(steps)]
    gains = [gain(x) for x in grid]
    i = max(range(steps), key=lambda k: gains[k])
    a, b = grid[max(i - 1, 0)], grid[min(i + 1, steps - 1)]
    phi = Decimal((math.sqrt(5) - 1) / 2)
    for _ in range(40):
        c, d = b - phi * (b - a), a + phi * (b - a)
        if gain(c) > gain(d):
            b = d
        else:
            a = c
    x = (a + b) / 2
    return x, gain(x)


def scan(books: dict[str, dict[str, VenuePool]], cc_in_usd: Decimal) -> list[dict]:
    """Every token on two or more venues, both directions, at its best size."""
    found = []
    for token, pools in books.items():
        venues = sorted(pools)
        for buy in venues:
            for sell in venues:
                if buy == sell:
                    continue
                x, g = best_round_trip(pools[buy], pools[sell], cc_in_usd)
                # bought with CC on one venue, sold for CC on the other
                cost_cc = (swap_cost_cc(buy, cc_in_usd, pool_hop(pools[buy]), CC)
                           + swap_cost_cc(sell, cc_in_usd, pool_hop(pools[sell]), token))
                net_cc = g - cost_cc
                found.append({
                    "token": token,
                    "buy_on": buy,
                    "sell_on": sell,
                    "size_cc": float(x),
                    "size_usd": float(x * cc_in_usd),
                    "gross_cc": float(g),
                    "net_cc": float(net_cc),
                    "net_usd": float(net_cc * cc_in_usd),
                    "cost_cc": float(cost_cc),
                    "clears": net_cc * cc_in_usd >= MIN_ROUTE_USD,
                })
    return sorted(found, key=lambda r: -r["net_usd"])


# === order books against pools, in dollars ================================

# The network fee assumed for a venue that publishes none (``NETWORK_FEE`` basis "assumed").
SWAP_COST_CC = Decimal("1.5")
# The network fee a trader pays per trade on each venue, on top of its trading or pool fee: the one
# table every figure reads (best execution, the scanner, the paper desk, venue headlines). Each entry
# is (unit, point, low, high, basis): "usd" or "cc"; ``point`` is the best estimate every net figure
# uses, ``low``/``high`` the range a best-price claim must survive; basis "measured", "documented",
# "observed" (what we see the venue do, not its word) or "assumed". Only a measured or documented fee can carry a best-price claim; an assumed one fills the
# net figures and is shown as an assumption. Replace an entry when it is measured from our own trades.
NETWORK_FEE: dict[str, tuple[str, Decimal, Decimal, Decimal, str]] = {
    # Cantex's own quotes on all 24 CC pairs, 2026-10-15, five reads from 11:20 to 13:30 UTC: 0.75 CC
    # (HANDL, HECTO, MOD, TRKX*) to 3.49 CC (CC/USDCx), the same at any size and both ways, moving a
    # third within two hours (CC/USDCx 3.42, 3.49, 3.13, 2.34; 0.86 flat, measured 03.10, is out of
    # date). Each pair's own fee comes from quotecheck.py every hour (``PAIR_FEE_CC``); this is the
    # stand-in when that record is stale, with headroom around what was seen. A best-price claim must
    # survive the range. Our own two trades on 2026-11-02 were charged exactly its quote (2.00 CC each way).
    "cantex": ("cc", Decimal("1.10"), Decimal("0.70"), Decimal("3.60"), "measured"),
    # OneSwap's own quotes (our SDK key), 2026-10-15: carved from the input, the same at any size, $1.10
    # to $1.24 selling CC and $1.33 to $1.48 selling the token, on its four pools of $20K+ (its docs said
    # "typically around $1.5-2"). Each pair and direction's own fee comes from quotecheck.py hourly. Our
    # own two trades on 2026-11-05 (50 CC and 3 USDCx) returned what its quote said, fee included.
    "oneswap": ("usd", Decimal("1.30"), Decimal("1.00"), Decimal("2.00"), "measured"),
    # Tradecraft charges nothing per trade beyond its pool fee: our own two trades on 2026-11-05 (1 USDCx
    # and 10 CC sent to its CC/USDCx pool address) returned exactly its quote, the full 0.30% pool fee and
    # nothing more. What the sender's wallet charges for the transfer is the wallet's, not the venue's
    # (a Cantex account paid 1 CC sending CC, nothing sending USDCx). Its docs' "Gas: $0.10" was that.
    "tradecraft": ("usd", Decimal("0"), Decimal("0"), Decimal("0"), "measured"),
    # Temple: no network fee per trade, settlement included; network fees apply only to deposits and
    # withdrawals, charged by the wallet (Temple's support, 2026-11-05; help center "Deposits &
    # Withdrawals"). Pool Party shows a per-swap "Network fee" only to a signed-in wallet (checked
    # 2026-10-08): the default assumption.
    "temple": ("cc", Decimal("0"), Decimal("0"), Decimal("0"), "documented"),
    "poolparty": ("cc", SWAP_COST_CC, SWAP_COST_CC, SWAP_COST_CC, "assumed"),
    # Supanova: its fees page lists the 1% trading fee and nothing else on a trade; its wallet fee is on moving
    # CC out of the wallet's funding balance (docs.supanova.app/launchpad/fees, read 2026-12-30)
    "supanova": ("cc", Decimal("0"), Decimal("0"), Decimal("0"), "documented"),
    # Kora and Rocky, the other order books, trade from a deposited balance and the venue settles: Kora's
    # own validator pays the network's traffic for its trades (3.48M CC burned on 22-23 Nov 2026, read on
    # Lighthouse), Rocky settles in 5-second batches (its docs, 2026-10-08). Neither has answered us, so
    # this is what we observe, not their word: none per trade, as on Temple (1.5 CC assumed until 1 Dec
    # 2026 charged them a fee Temple was not, and flipped three small trades from Kora to Temple). Deposits
    # and withdrawals are counted for no order book.
    "rocky": ("cc", Decimal("0"), Decimal("0"), Decimal("0"), "observed"),
    "kora": ("cc", Decimal("0"), Decimal("0"), Decimal("0"), "observed"),
    # Edel (added 2026-12-15): who pays the network's traffic for its trades is not seen yet, so it
    # takes the assumption every venue without a measured, documented or observed fee takes
    "edel": ("cc", SWAP_COST_CC, SWAP_COST_CC, SWAP_COST_CC, "assumed"),
}

# Where each venue's network fee comes from, in a few words a reader can check: shown beside the fee
# wherever the site names it (execution tooltips, venue pages) and published as ``network_fee[v].source``
FEE_SOURCE: dict[str, str] = {
    "cantex": "Cantex's own quote for this pair, read hourly; our own trades on 2 Nov 2026 were charged exactly that",
    "oneswap": "OneSwap's own quote for this pair, read hourly; our own trades on 5 Nov 2026 returned exactly that",
    "tradecraft": "none per trade: our own trades on 5 Nov 2026 paid the 0.30% pool fee and nothing more",
    "temple": "none per trade: Temple settles, its support said on 5 Nov 2026; its wallet pays network fees only to deposit and withdraw",
    "rocky": "none per trade: Rocky settles from your deposited balance in 5-second batches, by its docs; not confirmed by Rocky",
    "kora": "none per trade: Kora's own validator pays the network's traffic for its trades, seen on chain on 22-23 Nov 2026; not confirmed by Kora",
    "poolparty": "our assumption, 1.5 CC: Pool Party shows its fee only to a signed-in wallet",
    "supanova": "none per trade: Supanova's fees page lists the 1% trading fee alone on a trade, read on 30 Dec 2026",
    "edel": "our assumption, 1.5 CC: Edel publishes no network fee per trade and we have not seen one on chain",
}


_ASSUMED = ("cc", SWAP_COST_CC, SWAP_COST_CC, SWAP_COST_CC, "assumed")


def network_fee_usd(venue: str, cc_in_usd: Decimal, end: str = "point") -> Decimal:
    """One trade's network fee on ``venue`` in dollars: its best estimate, or the low or high end."""
    unit, point, lo, hi, _ = NETWORK_FEE.get(venue, _ASSUMED)
    amount = {"low": lo, "high": hi}.get(end, point)
    return amount * cc_in_usd if unit == "cc" else amount


def fee_known(venue: str) -> bool:
    return venue in NETWORK_FEE and NETWORK_FEE[venue][4] != "assumed"


def fee_table_json() -> dict:
    out = {v: {"unit": u, "point": float(pt), "low": float(lo), "high": float(hi), "basis": b,
               **({"source": FEE_SOURCE[v]} if v in FEE_SOURCE else {})}
           for v, (u, pt, lo, hi, b) in NETWORK_FEE.items()}
    for k, fee in sorted(PAIR_FEE_CC.items(), key=lambda x: (x[0][0], str(x[0][1:]))):
        if len(k) == 2:  # the same both ways: "CC/USDCX"
            a, b = sorted(k[1], key=lambda t: (t != CC, t))  # CC first
            name = f"{a}/{b}"
        else:  # by direction: "CC>USDCX" is CC sold for USDCx
            name = f"{k[1]}>{k[2]}"
        out.setdefault(k[0], {}).setdefault("pairs_cc", {})[name] = float(fee)
    return out


def swap_cost_cc(venue: str, cc_in_usd: Decimal, hop=None, frm: str | None = None) -> Decimal:
    """Network cost of one swap on ``venue``, in CC (its best estimate; ``hop``'s pair's own where the
    venue's quotes give one, ``PAIR_FEE_CC``, sold from ``frm`` where that matters)."""
    return swap_fee_usd(venue, cc_in_usd, hop, frm) / cc_in_usd


# The network fee of one swap on one pair, in CC, as the venue's own quotes give it (quotecheck.py):
# Cantex names it per pair, the same at any size and both ways (2026-10-15: CC/USDCx 3.42 CC, CC/USDC.B
# 1.32, CC/CBTC 1.28, CC/HECTO 1.12; the flat 0.86 measured 03.10 understated CC/USDCx 4x). The
# collector fills it from the check's record while that is fresh; a pair without one takes the venue's
# point in ``NETWORK_FEE``. Keyed (venue, frozenset of the two token keys) where the fee is the same
# both ways (Cantex), (venue, from key, to key) where it is not: OneSwap carves its fee from the input,
# so it differs by what is sold (15.10: CC to USDCx 11.59 CC, $1.24; USDCx to CC $1.48), the same at
# any size.
PAIR_FEE_CC: dict[tuple, Decimal] = {}


def swap_fee_usd(venue: str, cc_in_usd: Decimal, hop=None, frm: str | None = None) -> Decimal:
    """One swap's network fee on ``venue`` in dollars: its pair's measured fee (selling ``frm`` where
    the venue's fee depends on the direction; the higher of the two when the direction is not given),
    else the venue's point."""
    if hop is not None:
        if frm is not None and (fee := PAIR_FEE_CC.get((venue, frm, hop.to(frm)))) is not None:
            return fee * cc_in_usd
        if (fee := PAIR_FEE_CC.get((venue, frozenset((hop.a, hop.b))))) is not None:
            return fee * cc_in_usd
        both = [f for f in (PAIR_FEE_CC.get((venue, hop.a, hop.b)), PAIR_FEE_CC.get((venue, hop.b, hop.a)))
                if f is not None]
        if both:
            return max(both) * cc_in_usd
    return network_fee_usd(venue, cc_in_usd)


_FEES_LOCK = threading.RLock()


@contextmanager
def fees_from(table: dict | None) -> Iterator[None]:
    """Price with the network fees of ``table`` (``fee_table_json``'s shape: execution.json's
    ``network_fee``, a market archive reading's ``fees``): each venue's point and range, and each
    pair's own fee where the table names one; everything restored after. None keeps the fees as they
    are. One at a time: in a threaded server a live quote and a quote of an archived hour never mix."""
    with _FEES_LOCK:
        if table is None:
            yield
            return
        saved_venue, saved_pair = dict(NETWORK_FEE), dict(PAIR_FEE_CC)
        try:
            PAIR_FEE_CC.clear()
            for v, row in table.items():
                if all(k in row for k in ("unit", "point", "low", "high", "basis")):
                    NETWORK_FEE[v] = (row["unit"], Decimal(str(row["point"])), Decimal(str(row["low"])),
                                      Decimal(str(row["high"])), row["basis"])
                for pair, fee in (row.get("pairs_cc") or {}).items():
                    if ">" in pair:  # by direction: CC>USDCX is CC sold for USDCx
                        a, _, b = pair.partition(">")
                        PAIR_FEE_CC[(v, a, b)] = Decimal(str(fee))
                    else:
                        a, _, b = pair.partition("/")
                        PAIR_FEE_CC[(v, frozenset((a, b)))] = Decimal(str(fee))
            yield
        finally:
            NETWORK_FEE.clear()
            NETWORK_FEE.update(saved_venue)
            PAIR_FEE_CC.clear()
            PAIR_FEE_CC.update(saved_pair)


def path_fee_usd(venue: str, path: tuple, cc_in_usd: Decimal, start: str | None = None) -> Decimal:
    """A path's network fees in dollars, each swap its pair's, walked from ``start`` when given (a hop
    of None: the venue's point)."""
    total, frm = Decimal(0), start
    for h in path:
        total += swap_fee_usd(venue, cc_in_usd, h, frm)
        frm = h.to(frm) if (frm is not None and h is not None) else None
    return total
# Rocky publishes no fee schedule; its homepage example charges 0.025% per order and says the app
# is the source of truth. An assumption until the app or their docs say otherwise.
BOOK_TAKER_FEE = {"rocky": Decimal("0.00025"),
                  # Temple: 2.5 bps taker, 1.25 bps maker, the rate Temple gave us on 2026-11-28 and the one an
                  # account's fee tab showed on 2026-11-05. Its help center's "Temple Lightspeed v2" article
                  # (2026-09-21) says 3 and 1.5 bps, which we used until then; "Fees & Rebates" still says 1 bp.
                  "temple": Decimal("0.00025"),
                  # Kora: each market states its own (takerFeeBps 2.5 on all seven, 2026-11-23) and the
                  # collector takes that; this stands in only for a market that states none.
                  "kora": Decimal("0.00025"),
                  # Edel: each market states its own (taker 0.00025, 0.0005 on EDELx/USDCx, 2026-12-15) and the
                  # collector takes that; this stands in only for a market that states none.
                  "edel": Decimal("0.00025")}


@dataclass(frozen=True)
class BookVenue:
    """One order book: base priced in a dollar token worth ``quote_usd``."""

    venue: str
    symbol: str
    bids: tuple  # (price, size) descending
    asks: tuple  # (price, size) ascending
    quote_usd: Decimal
    fee: Decimal

    def sell_base(self, qty: Decimal) -> Decimal | None:
        """Quote received for ``qty`` base, walking the bids; None if the book runs out."""
        got, left = Decimal(0), qty
        for price, size in self.bids:
            take = min(left, size)
            got += take * price
            left -= take
            if left <= 0:
                return got * (1 - self.fee)
        return None

    def buy_base(self, quote: Decimal) -> Decimal | None:
        """Base received for ``quote`` spent, walking the asks; None if the book runs out."""
        got, left = Decimal(0), quote
        for price, size in self.asks:
            take = min(left, size * price)
            got += take / price
            left -= take
            if left <= 0:
                return got * (1 - self.fee)
        return None

    # 30 Nov 2026: a trader at a venue asked for the filled part of a size a book cannot fill whole, with
    # the rest marked unfilled. ``sell_base``/``buy_base`` stop at None there; these walk the same levels
    # in the same order and say how much of the order the book takes.
    def sell_base_fill(self, qty: Decimal) -> tuple[Decimal, Decimal]:
        """(base the bids take of ``qty``, quote received for it after the taker fee): all of ``qty``
        when the bids hold it, else every bid level."""
        got, left, took = Decimal(0), qty, Decimal(0)
        for price, size in self.bids:
            take = min(left, size)
            got += take * price
            left -= take
            took += take
            if left <= 0:
                return qty, got * (1 - self.fee)
        return took, got * (1 - self.fee)

    def buy_base_fill(self, quote: Decimal) -> tuple[Decimal, Decimal]:
        """(quote the asks take of ``quote``, base received for it after the taker fee): all of
        ``quote`` when the asks hold it, else every ask level."""
        got, left, took = Decimal(0), quote, Decimal(0)
        for price, size in self.asks:
            take = min(left, size * price)
            got += take / price
            left -= take
            took += take
            if left <= 0:
                return quote, got * (1 - self.fee)
        return took, got * (1 - self.fee)

    def fingerprint(self) -> str:
        top = (self.bids[:1] + self.asks[:1])
        return f"{self.venue}:" + ":".join(f"{p}x{q}" for p, q in top)


@dataclass(frozen=True)
class CCBook:
    """An order book for CC itself (Temple's CC/USDCx), asked like a pool so it joins every CC
    comparison: best execution, the scanner and the paper router.

    It has no reserves: ``cc_reserve`` is 0, so it weighs nothing in ``blended_mid`` (the mid a ladder
    converts sizes with) and never enters the pool tables. It does weigh in the CC price, by its
    depth (``cc_price_usd``). ``out`` walks the book after its taker fee; a book that runs out
    returns 0, which every comparison reads as "cannot fill".
    """

    venue: str
    token: str  # display symbol of the quote side, as a pool's non-CC side
    book: BookVenue
    cc_reserve: Decimal = Decimal(0)

    @property
    def mid(self) -> Decimal:
        """Quote token per CC: halfway between the best bid and the best ask."""
        return (self.book.bids[0][0] + self.book.asks[0][0]) / 2

    def depth_usd(self, band: Decimal = DEPTH_BAND) -> Decimal:
        """Dollars resting within ``band`` of mid on both sides, as ``book_depth_usd``."""
        lo, hi = self.mid * (1 - band), self.mid * (1 + band)
        total = sum((p * q for p, q in self.book.bids if p >= lo), Decimal(0))
        total += sum((p * q for p, q in self.book.asks if p <= hi), Decimal(0))
        return total * self.book.quote_usd

    def out(self, sell_cc: bool, amount: Decimal) -> Decimal:
        got = self.book.sell_base(amount) if sell_cc else self.book.buy_base(amount)
        return got if got is not None else Decimal(0)

    def fill(self, sell_cc: bool, amount: Decimal) -> tuple[Decimal, Decimal]:
        """(how much of ``amount`` the book takes, what comes out for it): ``BookVenue.sell_base_fill``."""
        return self.book.sell_base_fill(amount) if sell_cc else self.book.buy_base_fill(amount)


def book_to_json(b: BookVenue, quote_key: str, counts_as: str | None = None) -> dict:
    return {"venue": b.venue, "symbol": b.symbol, "quote": quote_key, "quote_usd": float(b.quote_usd),
            **({"counts_as": counts_as} if counts_as else {}), "fee": float(b.fee), "bids": [[str(p), str(q)] for p, q in b.bids],
            "asks": [[str(p), str(q)] for p, q in b.asks]}


def book_from_json(d: dict) -> BookVenue:
    return BookVenue(d["venue"], d["symbol"], tuple((Decimal(p), Decimal(q)) for p, q in d["bids"]),
                     tuple((Decimal(p), Decimal(q)) for p, q in d["asks"]),
                     Decimal(str(d["quote_usd"])), Decimal(str(d["fee"])))


# === the best route inside each venue ======================================
# Every venue is asked the same thing: its best way, on its own markets, from one token to another in
# one or two swaps (F 2026-10-14: the same rule for every venue). A pool venue may go through a second
# pool of its own (Pool Party: CC to USDC.B to CBTC), an order-book venue places two orders (Temple: CC
# to USDCx to CBTC), and each swap pays the venue's network fee. Before 2026-10-14 a CC trade was one
# CC pool per venue, and a dollar trade took its CC/USDCx leg on whichever venue was best.


@dataclass(frozen=True)
class Hop:
    """One market on one venue between two tokens (keys): a pool, with CC or without, or an order
    book. ``swap(a_to_b, amount)`` is what comes out, 0 when the market cannot fill it."""

    venue: str
    a: str
    b: str
    mid: Decimal  # b per a, before fees
    swap: Callable[[bool, Decimal], Decimal] = field(repr=False, compare=False)
    market: str = ""  # a book's market name ("CBTC/USDCx"); "" for a pool
    fee: Decimal = Decimal(0)  # a book's taker fee, for the page
    usd: Decimal | None = None  # a pool's liquidity in dollars; None for a book or when unknown
    # a book's walk that stops where the book does: (input taken, output) for (a_to_b, amount). None for
    # a pool, which takes any amount (30 Nov 2026, partial fills: ``take``)
    fill: Callable[[bool, Decimal], tuple[Decimal, Decimal]] | None = field(default=None, repr=False, compare=False)

    def to(self, frm: str) -> str:
        return self.b if frm == self.a else self.a

    def out(self, frm: str, amount: Decimal) -> Decimal:
        return self.swap(frm == self.a, amount) if amount > 0 else Decimal(0)

    def take(self, frm: str, amount: Decimal) -> tuple[Decimal, Decimal]:
        """(how much of ``amount`` this market takes, what comes out for it): a pool takes it all, a book
        that runs out takes its whole side."""
        if amount <= 0:
            return Decimal(0), Decimal(0)
        if self.fill is None:
            return amount, self.out(frm, amount)
        return self.fill(frm == self.a, amount)

    def rate(self, frm: str) -> Decimal:
        return self.mid if frm == self.a else 1 / self.mid

    def fingerprint(self) -> str:
        return f"{self.venue}:{self.a}/{self.b}:{self.mid:.12g}"


def pool_hop(p: VenuePool) -> Hop:
    """A CC pool (or Temple's CC book, ``CCBook``) as a hop from CC to its token."""
    if isinstance(p, CCBook):
        return Hop(p.venue, CC, key(p.token), p.mid, p.out, p.book.symbol, p.book.fee, fill=p.fill)
    return Hop(p.venue, CC, key(p.token), p.mid, p.out)


def book_hop(b: BookVenue, base: str, quote: str) -> Hop:
    """An order book as a hop from its base to its quote token (keys); a book with an empty side has no
    mid and is no market (ValueError, which ``venue_hops`` skips)."""
    if not b.bids or not b.asks:
        raise ValueError(f"{b.venue} {b.symbol}: a side of the book is empty")
    def swap(sell_base: bool, amount: Decimal) -> Decimal:
        got = b.sell_base(amount) if sell_base else b.buy_base(amount)
        return got if got is not None else Decimal(0)

    def fill(sell_base: bool, amount: Decimal) -> tuple[Decimal, Decimal]:
        return b.sell_base_fill(amount) if sell_base else b.buy_base_fill(amount)
    return Hop(b.venue, base, quote, (b.bids[0][0] + b.asks[0][0]) / 2, swap, b.symbol, b.fee, fill=fill)


# A dollar token a book is quoted in and the one it counts as while the two trade within 1% of each other
# (``counts_as`` in pools.json).
# Temple moved every book from USDCx to USDC on 29 Dec 2026: USDC is the token Circle issues on Canton
# itself, USDCx the one backed by USDC on Ethereum, two instruments of one dollar. Such a book is a market
# in USDC and, for every comparison against USDCx, the venue's market there too, as USDC.B is in the
# dollar pairs; what it pays out is USDC, and every answer names the market.
COUNTS_AS = {"USDC": "USDCX"}
# A dollar token that counts as no other: trUSD, which Kora quotes gold, CBTC and cSOL in (29 Dec 2026), and SBC,
# which Temple quotes a second cSOL book in (since 8 Dec 2026). A book in it is a market in that token alone, and
# its way to USDCx is the second swap, on the venue's own trUSD/USDCx or SBC/USDC book, at that book's price,
# depth and fee: no par is assumed.
OWN_DOLLARS = ("TRUSD", "SBC")


def is_dollar(k: str) -> bool:
    """Whether token ``k`` is one that stands for a dollar, by our own lists or by its name (a later one)."""
    return k in STABLES or k in OWN_DOLLARS or "USD" in k


def quote_key(symbol: str) -> str:
    """The quote token's key of a book, from its market name (``CC/USDC``, ``CC-USDCx``, ``CBTC/eXAU``); USDCx
    for a name that has none."""
    _, sep, q = symbol.replace("/", "-").rpartition("-")
    return key(q) if sep and q else "USDCX"


def book_hops(b: BookVenue, base: str, quote: str, counts_as: str | None = None) -> list[Hop]:
    """An order book as hops to its quote token and to the token that quote counts as, in that order."""
    return [book_hop(b, base, q) for q in (quote, counts_as) if q]


def settles_in(path: tuple, *ends: str) -> str | None:
    """The dollar token a route really takes or pays where it answers for the one that token counts as:
    "USDC" for a sale "for USDCx" on Temple's CC/USDC book. None for every other route."""
    for h in path:
        if h is not None and h.market and (q := quote_key(h.market)) in COUNTS_AS \
                and COUNTS_AS[q] in ends and COUNTS_AS[q] in (h.a, h.b):
            return q
    return None


def moved_to(symbol: str, read) -> str | None:
    """The market in ``read`` that a market of the same token in the other dollar now trades as: Temple's
    CC/USDCx, closed on 29 Dec 2026, is its CC/USDC. For a day its 24h volume holds both names."""
    base, _, quote = symbol.partition("/")
    for a, b in COUNTS_AS.items():
        if key(quote) in (a, b):
            twin = next((s for s in read if s != symbol and s.partition("/")[0] == base
                         and key(s.partition("/")[2]) in (a, b)), None)
            if twin:
                return twin
    return None


# a pool of two other tokens holding less than this is no market for a route (the site's $1K floor)
MIN_MARKET_USD = Decimal(1_000)


def venue_hops(raw: dict) -> dict[str, list[Hop]]:
    """Every venue's markets from pools.json, as the collector's routes see them: its CC pools (each
    with its liquidity, twice its CC side), its pools of two other tokens and its order books (Temple's
    CC/USDCx book under CC). A pool listed in ``not_trading`` is no market."""
    cc_usd = Decimal(str(raw["cc_usd"]))
    still = {(x["venue"], x["pair"]) for x in raw.get("not_trading") or []}
    hops: dict[str, list[Hop]] = {}
    for vs in raw["pools"].values():
        for v, d in vs.items():
            p = pool_from_json(d)
            if (v, f"CC/{p.token}") not in still:
                hops.setdefault(v, []).append(replace(pool_hop(p), usd=2 * p.cc_reserve * cc_usd))
    for o in raw.get("other_pools") or []:
        ra, rb = Decimal(o["ra"]), Decimal(o["rb"])
        usd = Decimal(str(o["usd"])) if o.get("usd") is not None else None
        hops.setdefault(o["venue"], []).append(
            Hop(o["venue"], o["a"], o["b"], rb / ra, FORMULAS[o["formula"]](ra, rb, Decimal(o["fee"])), usd=usd))
    for o in raw.get("cl_pools") or []:
        p = cl_from_json(o)
        usd = Decimal(str(o["usd"])) if o.get("usd") is not None else None
        hops.setdefault(o["venue"], []).append(cl_hop(o["venue"], o["a"], o["b"], p, usd))
    for base, by_market in (raw.get("books") or {}).items():
        for d in by_market.values():
            try:
                hops.setdefault(d["venue"], []).extend(
                    book_hops(book_from_json(d), base, d["quote"], d.get("counts_as")))
            except ValueError:
                continue
    return hops


def walk(path: tuple, frm: str, amount: Decimal) -> Decimal:
    """What ``amount`` of ``frm`` becomes after every hop of ``path`` in turn."""
    for h in path:
        amount = h.out(frm, amount)
        frm = h.to(frm)
    return amount


def walk_most(path: tuple, frm: str, amount: Decimal) -> tuple[Decimal, Decimal]:
    """(the most of ``amount`` of ``frm`` that ``path`` takes, what that becomes after every hop). Where
    a book on the path runs out, the input is cut to what that book takes: on the first market directly;
    on a later one, to the input whose earlier markets bring it exactly what it takes (``_input_for``),
    so a two-swap route is limited by whichever leg runs out first. Every market's output rises with its
    input, so the cut input passes each market whole. A pool takes any amount (30 Nov 2026)."""
    x = amount
    for i, h in enumerate(path):
        a, f = x, frm
        for g in path[:i]:
            a, f = g.take(f, a)[1], g.to(f)
        took, _ = h.take(f, a)
        if took < a:
            x = took if i == 0 else _input_for(path[:i], frm, took, x)
        if x <= 0:
            return Decimal(0), Decimal(0)
    a, f = x, frm
    for h in path:
        a, f = h.take(f, a)[1], h.to(f)
    return x, a


def _input_for(path: tuple, frm: str, target: Decimal, hi: Decimal) -> Decimal:
    """The largest input up to ``hi`` that ``path`` (whose markets all take ``hi`` whole) turns into no
    more than ``target``: bisection to the last digit Decimal keeps (about 100 halvings), any market's
    formula alike. 200 at most: a target of nothing would otherwise halve towards zero for ever."""
    lo = Decimal(0)
    for _ in range(200):
        mid = (lo + hi) / 2
        if mid <= lo or mid >= hi:
            break
        if walk(path, frm, mid) <= target:
            lo = mid
        else:
            hi = mid
    return lo


def venue_paths(hops: list[Hop], frm: str, to: str, floor: Decimal = Decimal(0)) -> list[tuple[Hop, ...]]:
    """Every way from ``frm`` to ``to`` on one venue's markets, in one swap or two (one-swap first).
    A pool under ``floor`` dollars is no market here, except a CC pool asked directly (a venue's own
    CC pool for the token was compared before routes existed, and the pages set thin ones aside).
    No route takes one book twice: a USDC book is also a market in USDCx (``COUNTS_AS``), and in and out
    of it would turn one dollar token into the other at its whole depth, a trade it does not offer."""
    deep = [h for h in hops if h.usd is None or h.usd >= floor]
    one = [(h,) for h in hops if {h.a, h.b} == {frm, to} and (h in deep or CC in (h.a, h.b))]
    two = [(h1, h2) for h1 in deep if frm in (h1.a, h1.b) and h1.to(frm) not in (frm, to)
           for h2 in deep if h2 is not h1 and {h2.a, h2.b} == {h1.to(frm), to}
           and not (h1.market and h1.market == h2.market)]
    return one + two


@dataclass(frozen=True)
class Route:
    """One venue's ways between two tokens, asked like a pool: ``out(forward, amount)`` is its best
    path's output before network fees, ``paths`` every way of one or two swaps. ``cc_reserve`` is its
    direct CC pool's (0 without one), so it weighs in ``blended_mid`` as that pool would."""

    venue: str
    token: str  # display symbol of ``to``
    frm: str
    to: str
    paths: tuple
    cc_reserve: Decimal = Decimal(0)

    @property
    def mid(self) -> Decimal:
        """``to`` per ``frm`` along its shortest path, before fees."""
        r, f = Decimal(1), self.frm
        for h in self.paths[0]:
            r *= h.rate(f)
            f = h.to(f)
        return r

    def quotes(self, forward: bool, amount: Decimal) -> list[tuple[Decimal, tuple]]:
        """(output, path as walked) for every path; forward is ``frm`` to ``to``."""
        start = self.frm if forward else self.to
        return [(walk(p if forward else p[::-1], start, amount), p if forward else p[::-1]) for p in self.paths]

    def best(self, forward: bool, amount: Decimal, fee_per_swap=Decimal(0)) -> tuple[Decimal, tuple]:
        """The path that keeps the most after its network fees (in output units): ``fee_per_swap`` a
        swap, or a function of the path (each swap its pair's fee); (0, ()) when none can fill."""
        filled = [(o, p) for o, p in self.quotes(forward, amount) if o > 0]
        if not filled:
            return Decimal(0), ()
        cost, start = _cost(fee_per_swap), (self.frm if forward else self.to)
        return max(filled, key=lambda q: q[0] - cost(q[1], start))

    def out(self, forward: bool, amount: Decimal) -> Decimal:
        return self.best(forward, amount)[0]

    def partial(self, forward: bool, amount: Decimal, fee_per_swap=Decimal(0)) -> tuple[Decimal, Decimal, tuple]:
        """For a size no path fills whole: (input it takes, output before network fees, path as walked),
        on the path that takes the most (``walk_most``), the one that keeps more after its network fees
        where two take the same; only a path that keeps something after them. (0, 0, ()) when one path
        fills the whole size (the venue fills it, or its network fee takes all it returns: no partial
        fill either way) or none takes anything (30 Nov 2026)."""
        start, cost = (self.frm if forward else self.to), _cost(fee_per_swap)
        found = []
        for p in self.paths:
            walked = p if forward else p[::-1]
            took, got = walk_most(walked, start, amount)
            if took >= amount:
                return Decimal(0), Decimal(0), ()
            if took > 0 and (net := got - cost(walked, start)) > 0:
                found.append((took, net, got, walked))
        if not found:
            return Decimal(0), Decimal(0), ()
        took, _, got, path = max(found, key=lambda q: (q[0], q[1]))
        return took, got, path

    def book(self) -> Hop | None:
        """The order book its shortest path trades ``to`` on (None for a pool): what its liquidity is."""
        return next((h for h in self.paths[0] if self.to in (h.a, h.b) and h.market), None)


def venue_quotes(raw: dict, sell: str, buy: str, amount: Decimal, buy_usd: Decimal | None,
                 hops: dict[str, list[Hop]] | None = None) -> dict[str, tuple[Decimal, tuple, Decimal | None]]:
    """Every venue's best way to sell ``amount`` of ``sell`` for ``buy`` on its own markets, from
    pools.json's shape ``raw`` (live, or a market archive reading), in one swap or two, as the site's
    best execution compares them: {venue: (output before network fees, path, the path's network fees
    in ``buy`` units)}. The fees need ``buy_usd``, the dollar price of ``buy`` (None without one); a
    venue whose markets cannot fill the size returns 0. Pools marked not trading are no market.
    ``hops`` (``venue_hops(raw)``, or some venues of it) saves rebuilding the markets on every call."""
    cc_usd = Decimal(str(raw["cc_usd"]))
    out: dict[str, tuple[Decimal, tuple, Decimal | None]] = {}
    for v, hs in sorted((venue_hops(raw) if hops is None else hops).items()):
        paths = venue_paths(hs, sell, buy, MIN_MARKET_USD)
        if not paths:
            continue

        def fee(path, start=None, v=v):  # each swap's network fee in output units (its pair's own)
            return path_fee_usd(v, path, cc_usd, start) / buy_usd if buy_usd else Decimal(0)
        got, path = Route(v, buy, sell, buy, tuple(paths)).best(True, amount, fee)
        out[v] = (got, path, fee(path, sell) if buy_usd and got > 0 else None)
    return out


def venue_partials(raw: dict, sell: str, buy: str, amount: Decimal, buy_usd: Decimal | None,
                   hops: dict[str, list[Hop]] | None = None,
                   venues: set[str] | None = None) -> dict[str, tuple[Decimal, Decimal, tuple, Decimal | None]]:
    """For each venue (of ``venues``, or every one) whose markets cannot fill ``amount`` whole, what they
    do fill (``Route.partial``): {venue: (``sell`` it takes, ``buy`` out before network fees, path, the
    path's network fees in ``buy`` units, None without ``buy_usd``)}. A venue that fills the size, or
    takes nothing, is not in it. ``venue_quotes``' markets and fees (30 Nov 2026)."""
    cc_usd = Decimal(str(raw["cc_usd"]))
    out: dict[str, tuple[Decimal, Decimal, tuple, Decimal | None]] = {}
    for v, hs in sorted((venue_hops(raw) if hops is None else hops).items()):
        if venues is not None and v not in venues:
            continue
        paths = venue_paths(hs, sell, buy, MIN_MARKET_USD)
        if not paths:
            continue

        def fee(path, start=None, v=v):  # as in venue_quotes
            return path_fee_usd(v, path, cc_usd, start) / buy_usd if buy_usd else Decimal(0)
        took, got, path = Route(v, buy, sell, buy, tuple(paths)).partial(True, amount, fee)
        if path:
            out[v] = (took, got, path, fee(path, sell) if buy_usd else None)
    return out


def _cost(fee) -> Callable[..., Decimal]:
    """A path's network cost, as cost(path, start): ``fee`` a swap, or ``fee`` itself when it is a
    function of the path and the token it starts from."""
    return fee if callable(fee) else (lambda path, start=None: len(path) * fee)


def _pick(p, forward: bool, amount: Decimal, fee_per_swap) -> tuple[Decimal, tuple]:
    """A venue's output and path for one trade: a ``Route`` picks its best path after its network fees;
    a plain pool or book is one swap (its own hop, so its pair's fee applies)."""
    if isinstance(p, Route):
        return p.best(forward, amount, fee_per_swap)
    return p.out(forward, amount), ((pool_hop(p),) if isinstance(p, VenuePool | CCBook) else (None,))


class DollarRoutes:
    """Buy or sell a token for dollars on each venue, every venue by its best route on its own markets
    (``Route``s from each dollar token it trades): one order on a book, a pool of the token against a
    dollar token, or dollars to CC to the token through two of its own pools. ``dollar`` is what each
    dollar token counts as (USDCx at its price, USDC.B as USDCx while it holds its peg)."""

    def __init__(self, routes: dict[str, list[Route]], dollar: dict[str, Decimal]) -> None:
        self.routes = {v: rs for v, rs in routes.items() if rs}
        self.dollar = dollar

    @property
    def venues(self) -> list[str]:
        return sorted(self.routes)

    @property
    def books(self) -> dict[str, Hop]:
        """Venues that trade the token on an order book against a dollar, and that book: one order on it, or
        two where it is quoted in a dollar token of the venue's own (Kora's CBTC-trUSD, by its trUSD book)."""
        out = {}
        for v, rs in self.routes.items():
            hop = next((p[0] for r in rs for p in r.paths if len(p) == 1 and p[0].market), None) or next(
                (h for r in rs for p in r.paths if all(x.market for x in p) and (via(p) in OWN_DOLLARS)
                 for h in p if r.to in (h.a, h.b)), None)
            if hop is not None:
                out[v] = hop
        return out

    def start(self, venue: str, path: tuple, buying: bool) -> str | None:
        """The token a picked path starts from: its dollar token on a buy, the token on a sell."""
        if not path or path[0] is None:
            return None
        if not buying:
            return next((r.to for r in self.routes.get(venue, [])), None)
        return next((t for t in (path[0].a, path[0].b) if t in self.dollar), None)

    def min_swaps(self, venue: str) -> int:
        """The fewest swaps any of its routes takes."""
        return min(len(p) for r in self.routes[venue] for p in r.paths)

    def buy(self, venue: str, usd: Decimal, fee_per_swap: Decimal = Decimal(0),
            dollar: str | None = None) -> tuple[Decimal, tuple]:
        """(token received for ``usd`` dollars, path) on its best route after ``fee_per_swap`` tokens;
        ``dollar`` keeps to routes paid in that dollar token."""
        best, best_net, cost = (Decimal(0), ()), Decimal(0), _cost(fee_per_swap)
        for r in self.routes.get(venue, []):
            if dollar is not None and r.frm != dollar:
                continue
            got = r.best(True, usd / self.dollar[r.frm], cost)
            if got[1] and (net := got[0] - cost(got[1], r.frm)) > best_net:
                best, best_net = got, net
        return best

    def sell(self, venue: str, qty: Decimal, fee_per_swap: Decimal = Decimal(0),
             dollar: str | None = None) -> tuple[Decimal, tuple]:
        """(dollars received for ``qty`` of the token, path) after ``fee_per_swap`` dollars a swap;
        ``dollar`` keeps to routes that pay out in that dollar token."""
        best, best_net, cost = (Decimal(0), ()), Decimal(0), _cost(fee_per_swap)
        for r in self.routes.get(venue, []):
            if dollar is not None and r.frm != dollar:
                continue
            o, p = r.best(False, qty, lambda path, start=None, d=self.dollar[r.frm]: cost(path, start) / d)
            o *= self.dollar[r.frm]
            if p and (net := o - cost(p, r.to)) > best_net:
                best, best_net = (o, p), net
        return best

    def partial_buy(self, venue: str, usd: Decimal, fee_per_swap: Decimal = Decimal(0)) -> tuple[Decimal, Decimal, tuple]:
        """For ``usd`` dollars none of the venue's routes fills whole (``buy`` gave nothing): (dollars it
        takes, tokens received, path) on the route and path that take the most (``Route.partial``), the
        one keeping more after ``fee_per_swap`` tokens where two take the same; (0, 0, ()) without one,
        or when a route fills it whole (its network fee took all it returns: no partial fill)."""
        cost, found, rs = _cost(fee_per_swap), [], self.routes.get(venue, [])
        if any(r.best(True, usd / self.dollar[r.frm])[1] for r in rs):
            return Decimal(0), Decimal(0), ()
        for r in rs:
            took, got, p = r.partial(True, usd / self.dollar[r.frm], cost)
            if p:
                found.append((took * self.dollar[r.frm], got - cost(p, r.frm), got, p))
        if not found:
            return Decimal(0), Decimal(0), ()
        took, _, got, p = max(found, key=lambda q: (q[0], q[1]))
        return took, got, p

    def partial_sell(self, venue: str, qty: Decimal, fee_per_swap: Decimal = Decimal(0)) -> tuple[Decimal, Decimal, tuple]:
        """For ``qty`` of the token none of the venue's routes fills whole: (tokens it takes, dollars
        received, path), as ``partial_buy``."""
        cost, found, rs = _cost(fee_per_swap), [], self.routes.get(venue, [])
        if any(r.best(False, qty)[1] for r in rs):
            return Decimal(0), Decimal(0), ()
        for r in rs:
            took, got, p = r.partial(False, qty, lambda path, start=None, d=self.dollar[r.frm]: cost(path, start) / d)
            if p:
                o = got * self.dollar[r.frm]
                found.append((took, o - cost(p, r.to), o, p))
        if not found:
            return Decimal(0), Decimal(0), ()
        took, _, o, p = max(found, key=lambda q: (q[0], q[1]))
        return took, o, p


def via(path: tuple) -> str | None:
    """The token a two-swap path passes through (a key)."""
    if len(path) != 2 or path[0] is None:
        return None
    return next(iter({path[0].a, path[0].b} & {path[1].a, path[1].b}))


def usd_ladder(routes: DollarRoutes, price_usd: Decimal, cc_in_usd: Decimal) -> list[dict]:
    """What each venue returns at each dollar size: tokens when buying, dollars when selling."""
    rows = []
    for side in ("buy", "sell"):
        for size in SIZES_USD:
            usd = Decimal(size)
            qty = usd / price_usd
            unit = price_usd if side == "buy" else Decimal(1)  # dollars per unit received
            picks = {v: (routes.buy(v, usd, lambda path, start=None, v=v: path_fee_usd(v, path, cc_in_usd, start) / unit)
                         if side == "buy" else
                         routes.sell(v, qty, lambda path, start=None, v=v: path_fee_usd(v, path, cc_in_usd, start)))
                     for v in routes.venues}
            filled = {v: o for v, (o, p) in picks.items() if o > 0}
            if not filled:
                continue
            best = max(filled, key=filled.get)
            fair = qty if side == "buy" else usd  # what a trade at the Canton price would return
            swaps = {v: len(picks[v][1]) for v in filled}
            through = {v: via(picks[v][1]) for v in filled if swaps[v] == 2}
            row = {
                **_route_usd(picks, filled),
                "side": side, "size_usd": size, "amount_in": float(usd if side == "buy" else qty),
                "out": {v: (float(o) if o > 0 else None) for v, (o, _) in picks.items()},
                "cost_bps": {v: float((1 - o / fair) * 10_000) for v, o in filled.items()},
                "best": best,
                "edge_bps": runner_up_bps(filled),
                "swaps": swaps, "via": through,
                **net_of_fees(filled, {v: path_fee_usd(v, picks[v][1], cc_in_usd,
                                                       routes.start(v, picks[v][1], side == "buy")) for v in filled}, unit),
            }
            # a venue that cannot fill the size: what it does fill, as in ``ladder`` (30 Nov 2026). On a buy
            # what it takes is dollars, on a sell tokens, as the row's ``amount_in``
            partial = {}
            for v in routes.venues:
                if picks[v][0] > 0:
                    continue
                fee = (lambda path, start=None, v=v: path_fee_usd(v, path, cc_in_usd, start) / unit) if side == "buy" \
                    else (lambda path, start=None, v=v: path_fee_usd(v, path, cc_in_usd, start))
                if side == "buy":
                    took, got, path = routes.partial_buy(v, usd, fee)
                    took_usd, part_fair = took, took / price_usd
                else:
                    took, got, path = routes.partial_sell(v, qty, fee)
                    took_usd, part_fair = took * price_usd, took * price_usd
                if path:
                    partial[v] = _partial_entry(
                        took, took_usd / usd if side == "buy" else took / qty, took_usd, got, part_fair,
                        path_fee_usd(v, path, cc_in_usd, routes.start(v, path, side == "buy")), unit, path)
            if partial:
                row["partial"] = partial
            rows.append(drop_ruinous_best(row))
    return rows


def usd_round_trip(routes: DollarRoutes, buy_on: str, sell_on: str, cc_in_usd: Decimal,
                   lo_usd: float = 10, hi_usd: float = 100_000, steps: int = 60,
                   dollar: str | None = None) -> tuple[Decimal, Decimal]:
    """Dollars in and gross dollar gain at the best size: buy on one venue, sell on the other, both
    in ``dollar`` (a trip that ends in another dollar token than it started with is no round trip)."""
    def gain(x: Decimal) -> Decimal:
        qty = routes.buy(buy_on, x, dollar=dollar)[0]
        back = routes.sell(sell_on, qty, dollar=dollar)[0] if qty else Decimal(0)
        return (back - x) if back > 0 else Decimal(-10**12)

    grid = [Decimal(lo_usd * (hi_usd / lo_usd) ** (i / (steps - 1))) for i in range(steps)]
    gains = [gain(x) for x in grid]
    i = max(range(steps), key=lambda k: gains[k])
    a, b = grid[max(i - 1, 0)], grid[min(i + 1, steps - 1)]
    phi = Decimal((math.sqrt(5) - 1) / 2)
    for _ in range(40):
        c, d = b - phi * (b - a), a + phi * (b - a)
        if gain(c) > gain(d):
            b = d
        else:
            a = c
    x = (a + b) / 2
    return x, gain(x)


def usd_scan(token: str, routes: DollarRoutes, cc_in_usd: Decimal) -> list[dict]:
    """Round trips that touch an order book, in the same shape as ``scan`` rows, each paid and paid
    back in one dollar token (``dollar``). Until 2026-10-15 a trip could pay USDCx (at CoinGecko's
    ~0.9996) and come back in USDC.B (at exactly $1): CBTC from Temple's USDCx book sold on Rocky's
    USDC.B book "netted" $54.87 on $99,686 in the channel, all of it the two valuations."""
    if not routes.books:
        return []
    found = []
    for buy in routes.venues:
        for sell in routes.venues:
            if buy == sell or not ({buy, sell} & set(routes.books)):
                continue  # pool-to-pool trips are already in ``scan``, priced in CC
            trips = []
            for d in routes.dollar:
                if not (any(r.frm == d for r in routes.routes[buy]) and any(r.frm == d for r in routes.routes[sell])):
                    continue
                x, g = usd_round_trip(routes, buy, sell, cc_in_usd, dollar=d)
                # each venue's best route at that size, every swap paying its venue's network fee
                qty, p_buy = routes.buy(buy, x, dollar=d)
                p_sell = routes.sell(sell, qty, dollar=d)[1] if qty > 0 else ()
                # a side that cannot fill at that size still costs its shortest route (the trip never clears)
                cost_cc = ((path_fee_usd(buy, p_buy, cc_in_usd, d) / cc_in_usd if p_buy
                            else routes.min_swaps(buy) * swap_cost_cc(buy, cc_in_usd))
                           + (path_fee_usd(sell, p_sell, cc_in_usd, token) / cc_in_usd if p_sell
                              else routes.min_swaps(sell) * swap_cost_cc(sell, cc_in_usd)))
                trips.append((g - cost_cc * cc_in_usd, d, x, g, cost_cc, p_buy, p_sell))
            if not trips:
                continue
            net_usd, d, x, g, cost_cc, p_buy, p_sell = max(trips, key=lambda t: t[0])
            fp = "|".join(h.fingerprint() for h in (*p_buy, *p_sell))
            found.append({
                "token": token, "buy_on": buy, "sell_on": sell,
                "size_cc": float(x / cc_in_usd), "size_usd": float(x),
                "gross_cc": float(g / cc_in_usd), "net_cc": float(net_usd / cc_in_usd),
                "net_usd": float(net_usd), "cost_cc": float(cost_cc), "via": "usd", "dollar": d, "fp": fp,
                "clears": net_usd >= MIN_ROUTE_USD,
            })
    return found


# === paper desk ============================================================


def route_order(pools: dict[str, VenuePool], side: str, size_usd: int,
                cc_in_usd: Decimal, mid: Decimal) -> dict | None:
    """One paper order, filled on whichever venue returns more. Only venues that fill the order are
    compared: a book that runs out returns 0, which less its fee is negative, and as the runner-up it
    made the "extra" nearly the whole order (30 Nov 2026). With fewer than two that fill, no fill."""
    if len(pools) < 2:
        return None
    cc_amount = Decimal(size_usd) / cc_in_usd
    amount = cc_amount if side == "sell" else cc_amount * mid
    gross = {v: p.out(side == "sell", amount) for v, p in pools.items()}
    # each venue after its own network fee, so the pick and the gap are what a trader keeps
    out_usd = cc_in_usd / mid if side == "sell" else cc_in_usd
    outs = {v: o - swap_fee_usd(v, cc_in_usd, (h := pool_hop(pools[v])), CC if side == "sell" else h.b) / out_usd
            for v, o in gross.items() if o > 0}
    outs = {v: o for v, o in outs.items() if o > 0}
    if len(outs) < 2:
        return None
    # against the runner-up, not the worst: with four venues the worst is a straw man
    best, worst = sorted(outs, key=outs.get, reverse=True)[:2]
    extra = outs[best] - outs[worst]
    extra_usd = extra * out_usd
    return {
        "side": side,
        "amount_in": float(amount),
        "venue": best,
        "got": float(outs[best]),
        "other": worst,
        "other_got": float(outs[worst]),
        "edge_bps": edge_bps(outs[best], outs[worst]),
        "extra_usd": float(extra_usd),
    }


def router_stats(fills: list[dict]) -> dict:
    """The honest headline: the median gap between venues on one order, not a running sum.

    Summing the gap to the worse venue overstates: these are paper fills on pools that never
    move, against a venue a careful trader would not have picked anyway. Fills are net of each
    venue's network fee (``route_order``).
    """
    if not fills:
        return {}
    edges = [f["edge_bps"] for f in fills]
    return {"window": len(fills), "median_edge_bps": round(statistics.median(edges), 2),
            "median_extra_usd": round(statistics.median(f["extra_usd"] for f in fills), 4),
            "max_edge_bps": round(max(edges), 2)}


def fingerprint(*pools: VenuePool) -> str:
    """Identifies pool state, so one standing spread is booked once, not every tick."""
    return "|".join(f"{p.venue}:{p.cc_reserve:.6f}:{p.token_reserve:.6f}" for p in pools)


# === LP board ==============================================================


def fee_apr(volume_usd_24h: float, fee: float, lp_share: float, tvl_usd: float) -> float | None:
    """Annualised fee income to LPs from the last 24 hours of volume."""
    if tvl_usd <= 0:
        return None
    return volume_usd_24h * fee * lp_share / tvl_usd * 365


# === history ===============================================================


CHANGE_MAX_AGE_MS = 2 * 3_600_000


def change(series: list[tuple[int, float]], now_ms: int, window_ms: int,
           max_age_ms: int = CHANGE_MAX_AGE_MS) -> float | None:
    """Relative change over ``window_ms`` from a (time_ms, value) series.

    None when the series has no point in the last ``max_age_ms`` (a market that stopped trading: on
    2026-10-14 TRKXRWA's candles had ended on 7 Oct and its "24h change" read +1686%), or when its
    last point before the window starts is more than an eighth of the window older than that start.
    """
    if not series or now_ms - series[-1][0] > max_age_ms:
        return None
    target = now_ms - window_ms
    before = [(t, v) for t, v in series if t <= target]
    if not before or target - before[-1][0] > window_ms // 8:
        return None
    past = [v for _, v in before]
    # the median of the last three points before the window, so one wick in a thin pool (a
    # single trade that moved the price for an hour) is not taken as the starting price; with fewer
    # than three, the one nearest the window's start (with two, the "median" was the higher one: a
    # wick of 100x read as -99%)
    base = sorted(past[-3:])[1] if len(past) >= 3 else past[-1]
    if base <= 0:
        return None
    return series[-1][1] / base - 1


# === saving and rebuilding pools ===========================================


def _cantex_out(cc: Decimal, tok: Decimal, fee: Decimal):
    from cantonvenues.venues.cantex_public import swap_output

    def out(sell_cc: bool, amount: Decimal) -> Decimal:
        return swap_output(cc, tok, amount, fee) if sell_cc else swap_output(tok, cc, amount, fee)
    return out


def _tradecraft_out(cc: Decimal, tok: Decimal, fee: Decimal):
    from cantonvenues.venues.tradecraft import swap_output

    def out(sell_cc: bool, amount: Decimal) -> Decimal:
        return swap_output(cc, tok, amount, fee) if sell_cc else swap_output(tok, cc, amount, fee)
    return out


def _cp_out(cc: Decimal, tok: Decimal, fee: Decimal):
    from cantonvenues import constant_product_output

    def out(sell_cc: bool, amount: Decimal) -> Decimal:
        if sell_cc:
            return constant_product_output(cc, tok, amount, fee)
        return constant_product_output(tok, cc, amount, fee)
    return out


def _cp_cc_out(cc: Decimal, tok: Decimal, fee: Decimal):
    from cantonvenues import constant_product_output

    def out(sell_cc: bool, amount: Decimal) -> Decimal:
        if sell_cc:
            return constant_product_output(cc, tok, amount, fee)
        return constant_product_output(tok, cc, amount, Decimal(0)) * (1 - fee)
    return out


# cp: plain constant product, fee on the input (OneSwap, Pool Party; assumed, see their adapters)
# cp_cc: constant product, fee always on the CC side: off the CC paid in, or off the CC paid out (Supanova:
# its docs, and 10,692.81 CC paid out for 1.480809 SPYe on 30 Dec 2026 left its reserves' product unchanged)
FORMULAS = {"cantex": _cantex_out, "tradecraft": _tradecraft_out, "cp": _cp_out, "cp_cc": _cp_cc_out}


def pool_to_json(p: VenuePool) -> dict:
    return {"venue": p.venue, "token": p.token, "cc_reserve": str(p.cc_reserve),
            "token_reserve": str(p.token_reserve), "formula": p.formula,
            "fee_param": str(p.fee_param), "fee": str(p.fee), "lp_share": str(p.lp_share)}


def pool_from_json(d: dict) -> VenuePool:
    cc, tok, fee = Decimal(d["cc_reserve"]), Decimal(d["token_reserve"]), Decimal(d["fee_param"])
    return VenuePool(d["venue"], d["token"], cc, tok, Decimal(d["fee"]), Decimal(d["lp_share"]),
                     FORMULAS[d["formula"]](cc, tok, fee), d["formula"], fee)


# === concentrated liquidity (Tradecraft's V7 pools, 26 Dec 2026) =============
# Such a pool holds different liquidity at different prices and runs out past its last range, so two
# reserves do not price it: pools.json carries its price and ticks under ``cl_pools``, apart from
# ``other_pools``, whose readers price every row from ``ra``, ``rb`` and a formula they know.


def cl_hop(venue: str, a: str, b: str, pool, usd: Decimal | None = None) -> Hop:
    """A ``ConcentratedPool`` as one market between ``a`` and ``b``. It stops where its liquidity does,
    as a book does: a size it cannot take whole returns 0, and ``fill`` says what it takes."""
    return Hop(venue, a, b, pool.mid, pool.out, usd=usd, fill=pool.fill)


def cl_reserves(pool, band: Decimal = DEPTH_BAND) -> tuple[Decimal, Decimal]:
    """The reserves of the constant-product pool that has this pool's price and trades the same amount
    within ``band`` of it: what ``cp_depth_usd`` and a pool's ratio are read from. Not what it holds."""
    side = pool.depth_b(band) / (2 * (Decimal(str(math.sqrt(1 + float(band)))) - 1))
    return side / pool.mid, side


def cl_to_json(pool, a: str, b: str) -> dict:
    ha, hb = pool.holdings
    return {"a": a, "b": b, "sqrt_price": str(pool.sqrt_price), "liquidity": str(pool.liquidity),
            "ticks": [[t, str(net)] for t, net in pool.ticks], "fee": str(pool.fee),
            "extra_fee": str(pool.extra_fee), "extra_fee_in": (a if pool.extra_in_a else b) if pool.extra_fee else None,
            "holds_a": str(ha), "holds_b": str(hb)}


def cl_from_json(d: dict):
    from cantonvenues.core.models import Instrument
    from cantonvenues.venues.tradecraft_v7 import ConcentratedPool
    return ConcentratedPool(d.get("pair", ""), Instrument("", d["a"]), Instrument("", d["b"]), Decimal(d["sqrt_price"]),
                            Decimal(d["liquidity"]), tuple((int(t), Decimal(n)) for t, n in d["ticks"]),
                            Decimal(d["fee"]), Decimal(d["extra_fee"]), d.get("extra_fee_in") == d["a"])


# === routing any amount =====================================================


def best_leg(pools: dict[str, VenuePool], sell_cc: bool, amount: Decimal) -> tuple[str, Decimal, dict]:
    """The venue that returns most for one CC-paired swap, and every venue's output."""
    outs = {v: p.out(sell_cc, amount) for v, p in pools.items()}
    best = max(outs, key=outs.get)
    return best, outs[best], outs


def route(books: dict[str, dict[str, VenuePool]], sell: str, buy: str, amount: Decimal) -> dict:
    """Best route to sell ``amount`` of ``sell`` for ``buy``.

    Every pool is paired with CC, so a token-to-token trade goes through CC in
    two legs, and each leg is sent to its own best venue: the second leg's
    price depends only on the CC amount, not on where the first leg filled.
    """
    sell, buy = key(sell), key(buy)
    if sell == buy:
        raise ValueError("sell and buy are the same token")
    if amount <= 0:
        raise ValueError("amount must be positive")
    for t in (sell, buy):
        if t != CC and t not in books:
            raise ValueError(f"no Canton DEX pool for {t}")
    legs = []
    if sell == CC:
        v, got, outs = best_leg(books[buy], True, amount)
        legs.append({"sell": CC, "buy": buy, "amount_in": amount, "venue": v, "out": got, "all": outs})
    elif buy == CC:
        v, got, outs = best_leg(books[sell], False, amount)
        legs.append({"sell": sell, "buy": CC, "amount_in": amount, "venue": v, "out": got, "all": outs})
    else:
        v1, cc_mid, outs1 = best_leg(books[sell], False, amount)
        legs.append({"sell": sell, "buy": CC, "amount_in": amount, "venue": v1, "out": cc_mid, "all": outs1})
        v2, got, outs2 = best_leg(books[buy], True, cc_mid)
        legs.append({"sell": CC, "buy": buy, "amount_in": cc_mid, "venue": v2, "out": got, "all": outs2})
    return {"sell": sell, "buy": buy, "amount_in": amount, "amount_out": legs[-1]["out"], "legs": legs}
