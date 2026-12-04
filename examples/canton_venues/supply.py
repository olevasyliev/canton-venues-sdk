"""How much of a token exists, from its own registry, to tell an order book that shows more than that.

Every CIP-56 token admin publishes its instruments' metadata, ``totalSupply`` among it. On 2026-10-28
Rocky's CBTC-USDCX book offered 237 BTC and bid $18.5M in USDCx while CBTC's registry said 40.8 CBTC
existed and USDCx's said $7.0M: 146 ticks in a row never fell under 218 BTC a side, and its largest
trade in seven days was 2.9 BTC. A side like that says nothing about what can be sold, so it is left
out of depth and exit cost; the book's price still counts (``collect.py``, ``exit_cost.py``).
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

# Digital Asset's Utilities registry answers for the admins it hosts (CBTC, USDCx, USDM1, eXAU, eXAG
# on 2026-10-28); one it does not host (CC's DSO) gives no supply, and its books are not judged
REGISTRY = ("https://api.utilities.digitalasset.com/api/token-standard/v0/registrars/{admin}"
            "/registry/metadata/v1/instruments")
SIDES = ("bids", "asks")
# a supply the registry dates more than this before now is shown with its date but turnover is not
# computed from it: aSOL's registry still said 3.3 "as of 17 Oct 2026" on 4 Dec, while Cantex reported
# 966 aSOL traded that day, so a turnover off it would have read 30,000% (F 4 Dec: facts only, no labels)
FRESH_S = 2 * 86400


def parse(raw: dict, instrument_id: str) -> float | None:
    """One instrument's total supply from a registry's instrument list; None when it is not listed,
    gives none, or gives zero (a supply of nothing would judge every book)."""
    for inst in (raw or {}).get("instruments") or []:
        if isinstance(inst, dict) and inst.get("id") == instrument_id:
            try:
                total = float(inst.get("totalSupply"))
            except (TypeError, ValueError):
                return None
            return total if total > 0 else None
    return None


def parse_asof(raw: dict, instrument_id: str) -> int | None:
    """When the registry says its total supply was counted (``totalSupplyAsOf``, unix seconds); None
    when it gives no date or one that does not parse."""
    for inst in (raw or {}).get("instruments") or []:
        if isinstance(inst, dict) and inst.get("id") == instrument_id:
            try:
                return int(datetime.fromisoformat(str(inst.get("totalSupplyAsOf")).replace("Z", "+00:00"))
                           .timestamp())
            except (TypeError, ValueError):
                return None
    return None


def issued(amount: float | None, as_of: int | None, read_t: int, price: float | None,
           volume_24h: float | None, traded: bool | None, now: int) -> dict:
    """What tokens.json says of a token's supply (Luke Farrell, 4 Dec 2026: how much of each token
    exists, and its trading against that, for the FAAC): the registry's amount and its own date, its
    value at our price, and the 24h volume as a share of that value. Turnover only from a supply dated
    within ``FRESH_S`` (the registry's date, else our read) and a volume that is known; numbers only."""
    if not amount or price is None:
        return {"supply": amount, "supply_as_of": as_of, "issued_usd": None, "turnover_24h": None}
    value = amount * price
    fresh = now - (as_of or read_t) <= FRESH_S
    turnover = volume_24h / value if fresh and value > 0 and traded is not None and volume_24h is not None else None
    return {"supply": amount, "supply_as_of": as_of, "issued_usd": round(value, 2),
            "turnover_24h": None if turnover is None else round(turnover, 4)}


async def read(get_json, tokens: list[tuple[str, str, str]], asof: dict | None = None) -> dict[str, float]:
    """{key: total supply} for each (key, admin, instrument id), one request per admin; an admin whose
    registry does not answer leaves its tokens without a supply. ``asof``, when given, is filled with
    each read token's ``parse_asof``."""
    by_admin: dict[str, list[tuple[str, str]]] = {}
    for key, admin, inst in tokens:
        by_admin.setdefault(admin, []).append((key, inst))
    out: dict[str, float] = {}
    for admin, wanted in by_admin.items():
        try:
            raw = await get_json(REGISTRY.format(admin=admin))
        except Exception:  # noqa: BLE001  (a registry we cannot read judges nothing)
            continue
        for key, inst in wanted:
            if (total := parse(raw, inst)) is not None:
                out[key] = total
                if asof is not None:
                    asof[key] = parse_asof(raw, inst)
    return out


def over_supply(bids, asks, base_supply: float | None, quote_supply: float | None) -> list[str]:
    """The sides of a book that show more than exists: asks offering more base than its supply, bids
    offering more quote (price times size) than its supply. A side whose token has no known supply is
    not judged. Levels are (price, size) pairs or objects with ``price`` and ``size``."""
    def pair(lv):
        return (lv.price, lv.size) if hasattr(lv, "price") else (Decimal(str(lv[0])), Decimal(str(lv[1])))
    out = []
    if quote_supply is not None and float(sum((p * q for p, q in map(pair, bids)), Decimal(0))) > quote_supply:
        out.append("bids")
    if base_supply is not None and float(sum((q for _, q in map(pair, asks)), Decimal(0))) > base_supply:
        out.append("asks")
    return out
