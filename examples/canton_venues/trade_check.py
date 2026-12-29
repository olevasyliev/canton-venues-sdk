"""Was a trade well executed? A trade made on Canton, against what every venue returned for it then.

Give what was sold and bought, the amounts, the time and (optionally) the venue. The trade is priced
again on the market archive's readings either side of that time (``market_archive.around``: the
pools' reserves, the order books and the network fee table of those ticks), by the code that prices
a live quote (``model.venue_quotes``). The answer says which venue returned the most for the same
amount, after its network fee, and how far the trade's own output fell short of it, at the reading
least favourable to that claim: a pool that moved between our reading and the trade moves the two
readings apart, and the shortfall is the smaller of the two.

Nothing is executed and nothing is stored about the trade. Served by the MCP server as the
``check_trade`` tool and at ``/api/v1/check`` (mcp_server.py).
"""

from __future__ import annotations

import math
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import gaps
import market_archive
import model as m

MAX_GAP_S = 600  # a reading within ten minutes either side of the trade
DAY = 86400
METHOD = ("Priced again from the pool reserves and order books Canton Venues read at the ticks either "
          "side of the trade (every five minutes), by the same code as the live quote: each venue's "
          "best way on its own markets in one swap or two, after pool fees, book fees and price "
          "impact; after_network_fee also takes off each swap's network fee as that tick's fee "
          "table had it (measured, documented or assumed: network_fees). A pool marked not trading "
          "at that tick is no market. The shortfall is measured at the reading least favourable to "
          "it. If your venue took its network fee from what you received, compare with "
          "after_network_fee; if you paid it separately, compare with amount_out.")


class CheckError(ValueError):
    """A trade that cannot be checked: the reason is the message, for the caller as is."""


def no_fill_note(hops: list, sell: str, buy: str) -> str:
    """Why a venue returns nothing for a size, in the home page's words ("no fill" and the reason by
    the kind of market: site/index.html ``noFillWhy``). Until 30 Nov 2026 this said "too thin for this
    size" of every venue, a pool too. In the model a pool returns something at any size, so a venue
    with an order book on its way between the two tokens is one whose book ran out."""
    paths = m.venue_paths(hops or [], sell, buy, m.MIN_MARKET_USD)
    if any(h.market for p in paths for h in p):
        return "no fill: its order book runs out before this size"
    return "no fill: its markets cannot fill this size"


def partial_json(took: Decimal, got: Decimal, path: tuple, fee: Decimal | None, amount: Decimal,
                 sell_usd: Decimal | None, buy_usd: Decimal | None, names: dict, ends: tuple = ()) -> dict:
    """What a venue that cannot fill ``amount`` does fill (``model.venue_partials``), for a quote or a
    check: ``amount_in`` it takes and ``filled_share`` of the amount asked, ``filled_usd`` at our price
    of the sold token, ``amount_out`` before and ``after_network_fee`` (its route's fee charged whole),
    ``cost_bps`` before network fees against our prices of both tokens (best execution's ``cost_bps``),
    ``swaps`` and ``via``, and ``settles_in`` (``model.settles_in`` for ``ends``, the trade's two tokens). Fields without the prices they need are null (30 Nov 2026)."""
    via = m.via(path)
    return {"amount_in": _f(took), "filled_share": round(float(took / amount), 6),
            "filled_usd": round(float(took * sell_usd), 2) if sell_usd else None,
            "amount_out": _f(got), "after_network_fee": _f(got - fee) if fee is not None else None,
            "cost_bps": round(float((1 - got * buy_usd / (took * sell_usd)) * 10_000), 2)
            if sell_usd and buy_usd else None,
            "swaps": len(path), **({"via": names.get(via, via)} if via else {}),
            **({"settles_in": q} if (q := m.settles_in(path, *ends)) else {}),
            "markets": [h.market or f"{names.get(h.a, h.a)}/{names.get(h.b, h.b)} pool" for h in path]}


def parse_time(x: str | float) -> int:
    """Unix seconds, or an ISO 8601 time (``2026-10-27T18:05:00Z``; no zone means UTC). 30 Nov 2026:
    NaN, infinity, a digit string int() refuses and a date the platform cannot convert raised
    ValueError, OverflowError or OSError past the caller (HTTP 500); each is a CheckError now."""
    bad = CheckError(f"time {str(x)[:40]!r}: give unix seconds or an ISO time such as 2026-10-27T18:05:00Z")
    try:
        if isinstance(x, int | float):
            if not math.isfinite(x):
                raise bad
            return int(x)
        s = str(x).strip()
        if s.lstrip("-").isdigit():
            return int(s)
        d = datetime.fromisoformat(s)
        return int((d if d.tzinfo else d.replace(tzinfo=UTC)).timestamp())
    except (ValueError, OverflowError, OSError):
        raise bad from None


def _iso(t: int) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _when(t: int) -> str:
    """``_iso``, or the bare number for a time no calendar date can show."""
    try:
        return _iso(t)
    except (ValueError, OverflowError, OSError):
        return f"unix time {t}"


def _amount(x: float | str, name: str) -> Decimal:
    """An amount as a finite Decimal above zero. 30 Nov 2026: NaN reached a comparison that raised
    decimal.InvalidOperation (HTTP 500), and 1e999 passed as a Decimal to be priced as infinity."""
    try:
        a = Decimal(str(x))
    except ArithmeticError:
        raise CheckError("amount_in and amount_out must be numbers") from None
    if not (a.is_finite() and math.isfinite(float(a)) and a > 0):
        raise CheckError(f"{name} must be a finite positive number, got {str(x)[:40]!r}")
    return a


def _f(x: Decimal | None, n: int = 10) -> float | None:
    return None if x is None else round(float(x), n)


def _bps(a: Decimal, b: Decimal) -> float:
    """How much more ``a`` is than ``b``, in basis points of ``b``."""
    return round(float((a / b - 1) * 10_000), 1)


def _price(r: dict, k: str) -> Decimal | None:
    if k == m.CC:
        return Decimal(str(r["cc_usd"]))
    px = (r.get("tokens", {}).get(k) or [None, None])[1]
    return Decimal(str(px)) if px else None


def _priced(r: dict, s: str, b: str, amount: Decimal) -> dict | None:
    """One reading's answer: every venue's output for ``amount`` and the best after network fees, or
    None when no venue's markets could fill it."""
    hops = m.venue_hops(r)
    with m.fees_from(r.get("fees")):
        quotes = m.venue_quotes(r, s, b, amount, _price(r, b), hops)
        # what a venue that cannot fill the amount does fill (30 Nov 2026): said, never compared
        thin = {v for v, (got, _, _) in quotes.items() if got <= 0}
        parts = m.venue_partials(r, s, b, amount, _price(r, b), hops, thin) if thin else {}
    names = {k: x[0] for k, x in (r.get("tokens") or {}).items()} | {m.CC: "CC"}
    rows, net = {}, {}
    for v, (got, path, fee) in quotes.items():
        if got <= 0:
            rows[v] = {"amount_out": None, "note": no_fill_note(hops.get(v), s, b),
                       **({"partial": partial_json(*parts[v], amount, _price(r, s), _price(r, b), names, (s, b))}
                          if v in parts else {})}
            continue
        net[v] = got - fee if fee is not None else got
        rows[v] = {"amount_out": _f(got), "after_network_fee": _f(net[v]) if fee is not None else None,
                   "swaps": len(path), **({"settles_in": q} if (q := m.settles_in(path, s, b)) else {}),
                   "network_fee_basis": (r.get("fees", {}).get(v) or {}).get("basis")}
    if not net:
        return None
    best = max(net, key=net.get)
    return {"t": r["t"], "time": _iso(r["t"]), "best_venue": best, "best_net": net[best], "net": net,
            "by_venue": rows, "not_trading": r.get("not_trading") or [],
            # what this reading holds nothing of because it could not be read; null before 29 Dec 2026, when
            # the archive did not say
            "not_read": None if r.get("not_read") is None else gaps.touching(r["not_read"], s, b)}


def check(directory: Path, sell: str, buy: str, amount_in: float | str, amount_out: float | str,
          when: str | float, venue: str | None = None) -> dict:
    """The trade against every venue at the readings around ``when``. Raises ``CheckError`` with a
    reason a caller can show as is."""
    s, b = m.key(sell), m.key(buy)
    if s == b:
        raise CheckError("sell and buy are the same token")
    a_in, a_out = _amount(amount_in, "amount_in"), _amount(amount_out, "amount_out")
    t = parse_time(when)
    v = venue.strip().lower().replace(" ", "") if venue else None
    # a time the record can hold: from its first reading (less the gap) to a day from now (30 Nov 2026:
    # a huge unix time reached time.gmtime and raised OverflowError, HTTP 500)
    if t > time.time() + DAY:
        raise CheckError(f"time {_when(t)} is in the future: give the time the trade ran")
    start = market_archive.first(directory)
    if start is None or t < start - MAX_GAP_S:
        since = f"; the record starts {_iso(start)}" if start else "; the record is empty"
        raise CheckError(f"no market reading within ten minutes of {_when(t)}{since}")
    reads = [r for r in market_archive.around(directory, t, MAX_GAP_S) if r]
    if not reads:
        raise CheckError(f"no market reading within ten minutes of {_iso(t)}; the record starts {_iso(start)}")
    priced = [p for p in (_priced(r, s, b, a_in) for r in reads) if p]
    if not priced:
        raise CheckError(f"no venue we read could sell {a_in} {sell} for {buy} in one or two swaps "
                         f"at {_iso(t)}")
    symbols = {k: x[0] for k, x in (reads[0].get("tokens") or {}).items()} | {m.CC: "CC"}
    low = min(priced, key=lambda p: p["best_net"])  # least favourable to "you could have got more"
    high = max(priced, key=lambda p: p["best_net"])
    gap = _bps(low["best_net"], a_out)
    better = sorted(x for x, n in low["net"].items() if n > a_out)
    out = {
        "trade": {"sell": symbols.get(s, sell), "buy": symbols.get(b, buy), "amount_in": _f(a_in),
                  "amount_out": _f(a_out), "time": _iso(t), "venue": v},
        "best_venue": low["best_venue"],
        "best_after_network_fee": _f(low["best_net"]),
        "shortfall_bps": gap if gap > 0 else 0.0,
        "shortfall_bps_range": sorted({max(gap, 0.0), max(_bps(high["best_net"], a_out), 0.0)}),
        "venues_that_returned_more": better,
        "readings": [{"time": p["time"], "minutes_from_trade": round((p["t"] - t) / 60, 1),
                      "best_venue": p["best_venue"], "best_after_network_fee": _f(p["best_net"]),
                      "by_venue": p["by_venue"], "not_trading": p["not_trading"],
                      "not_read": None if p["not_read"] is None else [x["text"] for x in p["not_read"]]}
                     for p in priced],
    }
    missing = {x["venue"]: x for p in priced for x in p["not_read"] or []}
    if missing:
        out["warning"] = gaps.line(list(missing.values()),
                                   "Not compared at that time, because we could not read them:")
    if v is not None:
        mine = [p["net"].get(v) for p in priced]
        if all(x is None for x in mine):
            out["your_venue"] = {"note": f"{v} could not fill this trade at these readings, or is not a venue we read"}
        else:
            got = min(x for x in mine if x is not None)
            # the best venue against yours at each reading, both from that reading, and the smallest
            # gap: least favourable to "you chose the wrong venue", as the shortfall is. Until 30 Nov
            # 2026 it set one reading's best against the other's lower output of yours, which
            # overstated the gap whenever the readings differed
            choice = min(_bps(p["best_net"], p["net"][v]) for p in priced if p["net"].get(v) is not None)
            out["your_venue"] = {
                "after_network_fee": _f(got),
                # what choosing the best venue would have added, and what your fill lost against your
                # own venue's market (price moved, slippage, a fee we do not see), both in bps
                "venue_choice_bps": max(choice, 0.0),
                "fill_vs_your_venue_bps": _bps(got, a_out),
            }
    if gap > 0:
        out["verdict"] = (f"{len(better)} venue{'s' if len(better) != 1 else ''} returned more than you received. "
                          f"{low['best_venue']} returned {gap / 100:.2f}% more after its network fee "
                          f"(at the reading least favourable to that).")
    else:
        out["verdict"] = "You received at least as much as the best venue we read returned after its network fee."
    out["method"] = METHOD
    out["network_fees"] = reads[0].get("fees")
    return out
