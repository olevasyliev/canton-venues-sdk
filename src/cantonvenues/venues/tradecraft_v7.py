"""Tradecraft's V7 pools: concentrated liquidity, read-only, no key.

V7 stands beside the V4 pools of ``tradecraft.py`` under its own routes (``/v7/pools``,
``/v7/swap/quote/{in}/{out}?exactInput=``). Shapes verified live on 2026-12-26.

- A pool states its price as ``sqrtPrice`` (the square root of instrument 2 per instrument 1) and the
  liquidity ``L`` active at that price. The ranges beyond it are not in ``/v7/pools``: a quote returns
  the pool after the swap (``effect.newPool``) with every initialised tick and its net liquidity, so
  one tiny quote per pool reads the whole liquidity map. The nets up to the current tick add up to the
  stated ``L``; a pool where they do not was caught between two states and is asked again once.
- The swap fee comes off the input. An operator fee either sits inside it (``OperatorFeeInputCarve``) or
  is a second rate in one named instrument (``OperatorFeeSingleInstrument``, CNTN/USDCx: 0.10% in
  USDCx): taken off the input when that instrument goes in, off the output when it comes out.
- A pool runs out: past its last range a quote fills in part and says what ``remaining`` was not taken.
- Routes take instrument ids: Canton Coin is ``Amulet`` here, not ``CC`` as on the V4 routes.
- Volume is not published on these routes yet (Tradecraft announced it for 2026-12-28).

Our own maths agrees with 64 recorded quotes (8 pools, both ways, four sizes, some past the end of the
liquidity) to 1e-9 of the amount: ``tests/test_tradecraft_v7_2026_12_26.py``.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from decimal import Context, Decimal, localcontext
from functools import cached_property
from urllib.parse import quote as urlquote

from ..core.models import Instrument, to_decimal
from ..core.venue import VenueRequestError

log = logging.getLogger("cantonvenues")

ZERO, ONE = Decimal(0), Decimal(1)
_CTX = Context(prec=40)
_TICK_BASE = Decimal("1.0001")
SEED_AMOUNT = Decimal("0.0001")  # the tiny quote that brings a pool's ticks
CONCURRENCY = 4  # quotes at a time: somebody else's API


def sqrt_at(tick: int) -> Decimal:
    """The square root of the price at ``tick``."""
    return _CTX.power(_CTX.sqrt(_TICK_BASE), tick)


@dataclass(frozen=True)
class ConcentratedPool:
    """One pool's price and its whole liquidity map, enough to price any swap without the venue.

    ``ticks`` are (tick, net liquidity) in order: ``net`` joins the active liquidity when the price
    rises through the tick and leaves it when the price falls through it. ``extra_fee`` is a second fee
    charged in one token (``extra_in_a``: token a, else token b), 0 for most pools.
    """

    pool_id: str
    a: Instrument
    b: Instrument
    sqrt_price: Decimal
    liquidity: Decimal
    ticks: tuple[tuple[int, Decimal], ...]
    fee: Decimal
    extra_fee: Decimal = ZERO
    extra_in_a: bool = False

    @property
    def mid(self) -> Decimal:
        """Token b per token a, before fees."""
        return self.sqrt_price * self.sqrt_price

    @cached_property
    def ranges(self) -> tuple[tuple[Decimal, Decimal, Decimal], ...]:
        """(square root of the lower price, of the upper price, liquidity) between neighbouring ticks."""
        out, active = [], ZERO
        roots = [sqrt_at(t) for t, _ in self.ticks]
        for (_, net), lo, hi in zip(self.ticks, roots, roots[1:]):
            active += net
            if active > 0:
                out.append((lo, hi, active))
        return tuple(out)

    @cached_property
    def holdings(self) -> tuple[Decimal, Decimal]:
        """What its liquidity holds of each token, uncollected fees left out."""
        with localcontext(_CTX):
            a = b = ZERO
            for lo, hi, liq in self.ranges:
                s = min(max(self.sqrt_price, lo), hi)
                a += liq * (ONE / s - ONE / hi)
                b += liq * (s - lo)
            return a, b

    def _walk(self, a_in: bool, limit: Decimal | None, stop: Decimal | None = None) -> tuple[Decimal, Decimal]:
        """(input after fees, output) moving the price until ``limit`` of input is used, or to the square
        root price ``stop``, or to the end of the liquidity."""
        taken = out = ZERO
        s = self.sqrt_price
        for lo, hi, liq in reversed(self.ranges) if a_in else self.ranges:
            start = min(s, hi) if a_in else max(s, lo)
            end = (max(lo, stop) if stop is not None else lo) if a_in else (min(hi, stop) if stop is not None else hi)
            if (start <= end) if a_in else (start >= end):
                continue
            need = liq * (ONE / end - ONE / start) if a_in else liq * (end - start)
            if limit is not None and taken + need >= limit:
                left = limit - taken
                last = liq * start / (liq + left * start) if a_in else start + left / liq
                return limit, out + (liq * (start - last) if a_in else liq * (ONE / start - ONE / last))
            taken += need
            out += liq * (start - end) if a_in else liq * (ONE / start - ONE / end)
        return taken, out

    def fill(self, a_in: bool, amount: Decimal) -> tuple[Decimal, Decimal]:
        """(how much of ``amount`` the pool takes, what it pays out for that)."""
        if amount <= 0:
            return ZERO, ZERO
        with localcontext(_CTX):
            in_fee = self.extra_fee if a_in == self.extra_in_a else ZERO
            keep = (ONE - in_fee) * (ONE - self.fee)
            net = amount * keep
            used, out = self._walk(a_in, net)
            # filled in part, the venue charges the second fee on top of what it took, not inside it
            took = amount if used >= net else used / (ONE - self.fee) * (ONE + in_fee)
            return took, out * (ONE - (self.extra_fee - in_fee))

    def out(self, a_in: bool, amount: Decimal) -> Decimal:
        """What ``amount`` buys, 0 when the pool cannot take it whole."""
        took, got = self.fill(a_in, amount)
        return got if took >= amount else ZERO

    def depth_b(self, band: Decimal = Decimal("0.01")) -> Decimal:
        """What trades within ``band`` of the price both ways, in token b: what is paid in to move it up by
        ``band`` plus, at the price, what is paid in to move it down as far. For liquidity spread over
        every price this is the constant product's 2 * side * (sqrt(1 + band) - 1)."""
        with localcontext(_CTX):
            root = (ONE + band).sqrt()
            up, _ = self._walk(False, None, self.sqrt_price * root)
            down, _ = self._walk(True, None, self.sqrt_price / root)
            return up + down * self.mid


def parse_ticks(new_pool: dict) -> tuple[tuple[int, Decimal], ...]:
    """The ticks of a quote's ``effect.newPool``: shards of [key, tick] pairs, put in order."""
    ticks = [(int(key["unTickKey"]), to_decimal(tick["liquidityNet"]))
             for _, shard in new_pool["ticks"] for key, tick in shard]
    return tuple(sorted(ticks))


def parse_pool(row: dict, ticks: tuple[tuple[int, Decimal], ...]) -> ConcentratedPool:
    """A row of ``/v7/pools`` with its ticks. A fee shape we have not seen is refused, not guessed."""
    a, b = (Instrument(admin=row[k]["admin"], id=row[k]["id"]) for k in ("instrument1", "instrument2"))
    source = row.get("operatorFeeSource") or {}
    extra, in_a = ZERO, False
    if source.get("tag") == "OperatorFeeSingleInstrument":
        value = source["Value"] if "Value" in source else source["value"]  # the API writes one, its docs the other
        charged = Instrument(admin=value["instrument"]["admin"], id=value["instrument"]["id"])
        if charged not in (a, b):
            raise VenueRequestError(f"v7 pool {row['ammId']}: its operator fee is in neither of its tokens")
        extra, in_a = to_decimal(value["rate"]), charged == a
    elif source.get("tag") not in (None, "OperatorFeeInputCarve"):
        raise VenueRequestError(f"v7 pool {row['ammId']}: unknown operator fee {source.get('tag')!r}")
    if row.get("orderFee") is not None and to_decimal(row["orderFee"]) != 0:
        raise VenueRequestError(f"v7 pool {row['ammId']}: an order fee we do not price")
    pool = ConcentratedPool(row["ammId"], a, b, to_decimal(row["sqrtPrice"]), to_decimal(row["liquidity"]),
                            ticks, to_decimal(row["fee"]), extra, in_a)
    active = sum((net for tick, net in ticks if tick <= int(row["currentTick"])), ZERO)
    if abs(active - pool.liquidity) > Decimal("0.000001") or sum((n for _, n in ticks), ZERO) != 0:
        raise VenueRequestError(f"v7 pool {row['ammId']}: its ticks add up to {active}, it states {pool.liquidity}")
    return pool


def _volume(raw) -> Decimal | None:
    try:
        v = to_decimal(raw)
    except (TypeError, ValueError, ArithmeticError):
        return None
    return v if v.is_finite() and v >= 0 else None


class TradecraftV7:
    """The V7 routes, over a connected ``TradecraftAdapter``'s client (``adapter._get``)."""

    def __init__(self, adapter) -> None:
        self._get = adapter._get

    async def rows(self) -> list[dict]:
        raw = await self._get("/v7/pools")
        if not isinstance(raw, list):
            raise VenueRequestError(f"unexpected /v7/pools response: {str(raw)[:200]}")
        return raw

    async def volumes_usd(self) -> dict[str, dict[str, Decimal | None]]:
        """Traded volume in USD per pool id by lookback window ("1d" the last 24 hours), as the venue counts it
        (``/v7/volume``, live since 26 Dec 2026): every pool it lists, the V4 routes' figures not among them. A
        figure that is no number, or below 0, is None. A pool the venue cannot value (its docs: ``volumeUsd`` is
        null when neither token has a USD rate) has no windows, and costs no other pool its figure."""
        raw = await self._get("/v7/volume")
        if not isinstance(raw, list):
            raise VenueRequestError(f"unexpected /v7/volume response: {str(raw)[:200]}")
        out: dict[str, dict[str, Decimal | None]] = {}
        for row in raw:
            if (not isinstance(row, dict) or "ammId" not in row or "volumeUsd" not in row
                    or not isinstance(row["volumeUsd"], dict | None)):
                raise VenueRequestError(f"unexpected /v7/volume row: {str(row)[:200]}")
            out[row["ammId"]] = {w: _volume(v) for w, v in (row["volumeUsd"] or {}).items()}
        return out

    async def quote(self, sell: str, buy: str, amount: Decimal) -> dict:
        """The venue's own answer for selling ``amount`` of instrument id ``sell``: ``credit`` comes out,
        ``totals.remaining`` was not taken, ``effect.newPool`` is the pool after it."""
        path = f"/v7/swap/quote/{urlquote(sell, safe='')}/{urlquote(buy, safe='')}"
        raw = await self._get(path, {"exactInput": f"{amount:f}"})
        if not isinstance(raw, dict) or "credit" not in raw:
            raise VenueRequestError(f"unexpected v7 quote: {str(raw)[:200]}")
        return raw

    async def _one(self, row: dict) -> ConcentratedPool:
        raw = await self.quote(row["instrument1"]["id"], row["instrument2"]["id"], SEED_AMOUNT)
        after = raw["effect"]["newPool"]
        if raw["effect"]["input"]["instrument"] != row["instrument1"]:
            raise VenueRequestError(f"v7 pool {row['ammId']}: the quote answered for another token of that name")
        return parse_pool(row, parse_ticks(after))

    async def pools(self) -> tuple[list[ConcentratedPool], list[str]]:
        """(every pool with liquidity at its price, the ids of those that would not read). An empty pool is
        left out of both: it has no market. A pool that will not read is asked once more on a fresh row."""
        rows = [r for r in await self.rows() if to_decimal(r["liquidity"]) > 0]
        gate = asyncio.Semaphore(CONCURRENCY)

        async def read(row: dict) -> ConcentratedPool | Exception:
            async with gate:
                try:
                    return await self._one(row)
                except (VenueRequestError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
                    return exc
        got = dict(zip((r["ammId"] for r in rows), await asyncio.gather(*map(read, rows)), strict=True))
        again = [i for i, p in got.items() if isinstance(p, Exception)]
        if again:  # a trade or a deposit between the list and the quote: once more on the pool as it is now
            rows = [r for r in await self.rows() if r["ammId"] in again and to_decimal(r["liquidity"]) > 0]
            got |= dict(zip((r["ammId"] for r in rows), await asyncio.gather(*map(read, rows)), strict=True))
        failed = [i for i, p in got.items() if isinstance(p, Exception)]
        for i in failed:
            log.warning("tradecraft v7: pool %s left out: %r", i, got[i])
        return [p for p in got.values() if not isinstance(p, Exception)], failed
