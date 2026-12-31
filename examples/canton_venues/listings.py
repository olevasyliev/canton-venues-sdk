"""New pools on the AMMs, told to the owner (11 Dec 2026).

Every tick reads each AMM's whole pool list (Cantex, Tradecraft, OneSwap, Pool Party, Supanova), so a new listing is on the
site at the next tick, but nobody was told: on 11 Dec the founder saw aSOL on Tradecraft, iSOL on Cantex and
cBNB/USDXLR on Tradecraft on X first. Now the owner's chat (CONTACT_CHAT_ID, the watchdog's) gets one message on
the tick a pool first holds ``MIN_USD`` or more at our prices, the moment an X reply with our figure fits.

A pool is told once, ever. Not on the tick it is listed: iSOL's Cantex pool was listed on 8 Dec holding $0.01 and
filled later, and a listing nobody funds is no news; a pool listed earlier says when, or that it was
there before we watched. The pools there when we start
watching, and every pool of a venue seen for the first time (Pool Party's frozen feed has kept its pools out since
2 Nov; when it comes back they are not news), are recorded without a message. A pool marked not trading is not told.
The record (``<state>/listings.json``) keeps every pool by venue and pair; nothing is dropped for being unseen, so a
venue out for a while comes back without a message for each of its pools.
"""

from __future__ import annotations

from datetime import UTC, datetime
from html import escape

import model as m

MIN_USD = 1_000
MAX_LINES = 10  # past this, one line says how many more
SITE = "https://cantonvenues.com"


def pool_rows(lp: dict) -> list[dict]:
    """Every pool of lp.json: its CC pools, the CC pools it cannot price and its pools of two other tokens, each
    ``{"key", "venue", "pair", "tvl_usd", "still"}``."""
    out = []
    for kind in ("pools", "unpriced_pools", "other_pools"):
        for r in lp.get(kind) or []:
            out.append({"key": f"{r['venue']}:{m.key(r['pair'])}", "venue": r["venue"], "pair": r["pair"],
                        "tvl_usd": r.get("tvl_usd"), "still": bool(r.get("not_trading_since"))})
    return out


def update(state: dict, rows: list[dict], now: int) -> list[dict]:
    """Record this tick's pools in ``state`` and return the ones to tell now (each row with ``first``, when the
    pool was first seen). The caller marks them told (``told``) once the message is out."""
    seen: dict = state.setdefault("pools", {})
    quiet = not seen  # the first run: everything already listed is known, not new
    venues = {k.partition(":")[0] for k in seen}
    out = []
    for r in rows:
        big = (r["tvl_usd"] or 0) >= MIN_USD
        s = seen.get(r["key"])
        if s is None:
            s = seen[r["key"]] = {"first": now, "told": None}
            if quiet or r["venue"] not in venues:  # there before we watched it: ``first`` is not its listing
                s["before"] = True
                if big:
                    s["told"] = 0  # recorded, not told
        s["last"] = now
        if big and s["told"] is None and not r["still"]:
            out.append({**r, "first": s["first"], "before": bool(s.get("before"))})
    return sorted(out, key=lambda r: -(r["tvl_usd"] or 0))


def told(state: dict, rows: list[dict], now: int) -> None:
    for r in rows:
        state["pools"][r["key"]]["told"] = now


def _money(x: float) -> str:
    return f"${x / 1e6:.2f}M" if x >= 1e6 else f"${x / 1e3:.1f}K" if x >= 1e4 else f"${x:,.0f}"


def token_message(symbol: str, usd: float, venues: list[str], fell: list[str], now: int) -> str:
    """One HTML message for the owner on a token name first seen with real depth. ``fell``: the tokens whose own depth
    fell away in the last hour, one of which may be what it was called."""
    sym = escape(symbol)
    text = (f"<b>cantonvenues.com: a new token, {sym}</b>\n{_money(usd)} within 1% of its price on "
            f"{escape(' and '.join(venues) or 'pools')}, first seen with that much {datetime.fromtimestamp(now, UTC):%d %b %H:%M} UTC. "
            f"It is on the site already, under the name the venue gives it: {SITE}/#t/{escape(m.key(symbol))}")
    if fell:
        text += (f"\nIn the same hour {escape(', '.join(fell))} lost over 90% of {'its' if len(fell) == 1 else 'their'} depth, so {sym} may "
                 "be an old token under a new name. The site never joins the two by itself.\nWhat to do: look at the venue. If it "
                 "is a rename, open a Canton session to join its history.")
    else:
        text += "\nNothing for you to do, unless it is an old token under a new name: then open a Canton session."
    return text


def _price(x: float) -> str:
    return f"${x:,.2f}" if x >= 1 else f"${x:.4g}"


def message(new: list[dict], tokens: list[dict], venue_names: dict[str, str], now: int) -> str:
    """One HTML message for the owner: a line per pool (venue, pair, what it holds, the price and page of each of
    its tokens but CC, when it was listed if not in the last day), then what to do."""
    by_key = {t["key"]: t for t in tokens}
    lines = []
    for r in new[:MAX_LINES]:
        toks = []
        for sym in r["pair"].removesuffix(" V7").split("/"):
            t = by_key.get(m.key(sym))
            if m.key(sym) == m.CC or t is None:
                continue
            toks.append(f'<a href="{SITE}/#t/{escape(t["key"])}">{escape(t["symbol"])}</a> {_price(t["price_usd"])}')
        day = f"{datetime.fromtimestamp(r['first'], UTC):%d %b}"
        when = (f", under ${MIN_USD // 1000}K since before we watched it ({day}), crossed ${MIN_USD // 1000}K now"
                if r.get("before") else
                f", listed {day} and crossed ${MIN_USD // 1000}K now" if now - r["first"] > 86400 else "")
        lines.append(f"• <b>{escape(venue_names.get(r['venue'], r['venue']))}</b> {escape(r['pair'])}: "
                     f"{_money(r['tvl_usd'])} in the pool{when}" + (f". {', '.join(toks)}" if toks else ""))
    if len(new) > MAX_LINES:
        lines.append(f"• and {len(new) - MAX_LINES} more (lp.json)")
    head = "a new pool" if len(new) == 1 else f"{len(new)} new pools"
    return (f"<b>cantonvenues.com: {head} with ${MIN_USD // 1000}K+</b>\n" + "\n".join(lines)
            + "\nWhat to do: if the venue or the issuer posts it on X, a reply with our figure (radar). "
              "It is on the site already.")
