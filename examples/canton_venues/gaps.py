"""What a tick's figures leave out, in one list every output shows.

A venue that stops answering, a feed that stands still, a volume figure a venue does not give: the figure
beside it is then smaller, or a rival looks best, without being so. The rule (29 Dec 2026): whatever we could
not read is said next to the figure it is missing from, and nothing is ever filled in for it. Until then the
collector knew all of it (``down_since``, ``optional_down``, ``stale_feeds``, ``volume_partial``) and a reader
of the home page, best execution or an agent's answer mostly did not.

``build`` makes the list once a tick; it goes into the API files as ``not_read`` and from there to the home
page, the venue pages and the MCP server. Each entry::

    {"venue": "kora", "name": "Kora", "missing": "all", "affects": ["prices", "volume"], "since": 1798557861,
     "short": "Kora (not read since 29 Dec 15:24 UTC)", "text": "Kora: not read since ..., so it is in no ..."}

``missing``: ``all`` (nothing read), ``books`` (its prices, while its volume is read), ``volume`` (its 24h
volume, while its prices are read), ``volume_part`` (some of its markets have no figure), ``markets`` (some
books gave no usable prices, are halted or empty by the venue's own answer, or trade and are not read by us at all; ``states``
says which of them is what), those of ``SAID`` (read, and it cannot be so), ``coins`` (the coins launched on a venue, which are no
market here: always said, with what they traded), ``pairs`` (a comparison that could not be computed, no venue's fault).
``since`` is null when we do not know since when. The words say what we could not read, never whose fault it is.
One kind leaves nothing out: ``route``, books read by another route of the venue's than the usual one (temple_routes.py).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

DAY = 86400
SPOT, PERPS = ["prices", "volume"], ["perps"]
# a venue that publishes no volume at all is in no volume total either; said there, not a reading that failed
NO_VOLUME: dict[str, str] = {}  # OneSwap was here until its pools' tickers gave a 24h volume (30 Dec 2026)


def when(t: float, now: float) -> str:
    """"15:24 UTC" on the same UTC day, "27 Dec 15:24 UTC" within a week, "2 Nov 2026" further back."""
    d = datetime.fromtimestamp(t, UTC)
    if now - t > 7 * DAY:
        return f"{d.day} {d:%b %Y}"
    return f"{d:%H:%M} UTC" if int(t) // DAY == int(now) // DAY else f"{d.day} {d:%b %H:%M} UTC"


def listed(names: list[str], most: int = 4) -> str:
    """"A, B and C"; past ``most``, "A, B, C, D and 3 more"."""
    if len(names) > most:
        return f"{', '.join(names[:most])} and {len(names) - most} more"
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _market(symbol: str) -> str:
    return symbol.replace("-", "/").replace("USDCX", "USDCx")


def _usd(x: float) -> str:
    return f"${x / 1e9:.1f}B" if x >= 999_500_000 else f"${x / 1e6:.1f}M" if x >= 999_500 else f"${x / 1e3:.0f}K" if x >= 1000 else "under $1K"


def rate_words(x: float) -> str:
    """A rate or a fee as a percent, in four figures and without the zeros at its end: "0.125%", "0.00125%", "0%"."""
    return f"{float(f'{x * 100:.4g}'):.6f}".rstrip("0").rstrip(".") + "%" if x else "0%"


def base(symbol: str) -> str:
    """"CBTC-USDCX", "CBTC/USDC", "CBTC:USD" -> "CBTC"."""
    return re.split(r"[-/:]", symbol)[0].upper()


# Pool Party's team, in its own Canton Wallet app (cantonwallet.com, read 30 Dec 2026): "On November 10, the Canton
# Wallet security upgrade moved wallets to a new validator. We're retiring the pools on the previous one", with
# providers refunded. Said while its feed stands still; whether pools open again it does not say
RETIRING = {"poolparty": "its team is retiring its pools"}


def _entry(venue, name, missing, affects, since, short, text, markets=()) -> dict:
    return {"venue": venue, "name": name, "missing": missing, "affects": list(affects),
            "since": int(since) if since else None, "short": short, "text": text,
            **({"markets": sorted(markets)} if markets else {})}


def _many(times: float) -> str:
    """"1,000 times up", "100 times down"."""
    return f"{times:,.0f} times up" if times >= 1 else f"{1 / times:,.0f} times down" if times > 0 else "to nothing"


def _books_said(name: str, books: dict[str, float | None], states: dict[str, str]) -> list[str]:
    """The books that traded in 24 hours and are in none of our figures, one sentence a reason (``states``, by market:
    "halted", "no bids", "no offers", "empty", "in SBC": quoted in a token whose own dollar book there cannot be used), those
    never asked for last. Until 31 Dec 2026 all of them were "not read by us": Kora's CBTC/trUSD while Kora had it halted
    (case g2), and nine books of Edel's on the live site with one side empty."""
    out = []
    groups: dict[str, list[str]] = {}
    for k in sorted(books, key=lambda k: -(books[k] or 0)):
        state = states.get(k) or ""
        groups.setdefault("empty" if state in EMPTY else state, []).append(k)
    for state, ks in sorted(groups.items(), key=lambda x: (x[0] == "", x[0])):
        one, until = len(ks) == 1, " here"
        n, are = f"{len(ks)} order book{'' if one else 's'}", "is" if one else "are"
        names = [_market(k) for k in ks]
        if state == "halted":
            what, until = f"that traded in the last 24 hours {are} halted by {name} right now", f" here until {'it opens' if one else 'they open'}"
        elif state == "empty":
            sides = {states[k] for k in ks}
            if len(sides) == 1:
                what = f"that traded in the last 24 hours {are if sides == {'empty'} else 'has' if one else 'have'} {sides.pop()} right now"
            else:  # which side it is, for each
                what = "that traded in the last 24 hours are empty on one side or both right now"
                names = [f"{x}: {states[k]}" for x, k in zip(names, ks, strict=True)]
            until = " here until there are both bids and offers"
        elif state:
            token = state.removeprefix("in ")
            what = f"trade{'s' if one else ''} against {token}, whose own dollar book on {name} cannot be used right now"
        else:
            # 29 Dec 2026: gold read $1.3M a day with Kora's $6.0M in a book we do not read, said on no page but Kora's
            what = f"that trade{'s' if one else ''} {are} not read by us"
        usd = [books[k] for k in ks]  # a market we cannot value is in ``volume_missing_markets`` too
        much = "" if None in usd else f"; {_usd(sum(usd))} in 24 hours"
        out.append(f"{n} {what} ({listed(names)}{much}), so {'it is' if one else 'they are'} in no price, depth, comparison or "
                   f"token's volume{until}.")
    if books and None not in books.values():
        out.append(f"That volume is in {name}'s own figure and in the total.")
    return out


def state_words(state: str | None) -> str:
    """A book's state in a few words, "" for one whose reason we do not know."""
    return f"no dollar price for {state[3:]}" if (state or "").startswith("in ") else state or ""


EMPTY = ("no bids", "no offers", "empty")  # what a book with a side empty is called, in ``states``
# guards.py's kind -> ``missing``
SAID = {"volume": "volume_odd", "fee": "fees", "pool": "pools_odd", "list": "list", "levels": "levels", "funding": "funding", "route": "route",
        "size": "pools_size", "price": "books_odd", "quote": "books_quote", "still": "books_still", "depth": "depth_fell"}


def price(x: float) -> str:
    return f"${x:,.0f}" if x >= 1000 else f"${x:,.2f}" if x >= 1 else f"${x:.4g}"


def jump_words(prices: dict[str, list]) -> str:
    """One order book's price that cannot be so (guards.py ``prices``), after "its price is": "$509,340, against
    $50,934 at the reading before and $50,950 on the other venues"."""
    (was, now, beside), = prices.values()
    held = [*([f"{price(was)} at its last good reading"] if was else []), *([f"{price(beside)} on the other venues"] if beside else [])]
    return price(now) + (f", against {' and '.join(held)}" if held else "")


def size_words(times: dict[str, float]) -> str:
    """How far one pool's size moved, or several: "1,000 times up", "over 8 times"."""
    return _many(next(iter(times.values()))) if len(times) == 1 else "over 8 times"


def depth_words(x: dict) -> str:
    return f"from {_usd(x['was'])} to {_usd(x['now']) if x['now'] else 'nothing'}"


def volume_words(name: str, x: dict, when_, perps: bool = False) -> tuple[str, str]:
    """A 24h volume in doubt (guards.py ``Guards.volume_said``) in two sentences: what the venue reports and why it is
    not taken, and what is counted instead. For a reader, and for the owner (watchdog.py), who sees dates (``when_``)."""
    usd = lambda v: _usd(v) if v else "$0"  # noqa: E731
    ms = [_market(s) for s in x.get("names") or ()]
    them, both = "it" if len(ms) < 2 else "them", " together" if len(ms) > 1 else ""
    if x.get("gone"):
        why = f"{name}: it no longer gives a 24-hour volume for {listed(ms)}."
    else:
        why = f"{name}: it reports a 24-hour volume of {usd(x['now'])}{f' for {listed(ms)}{both}' if ms else ''}."
    if (edge := x.get("edge")) is not None:
        why += f" The {'highest' if x['now'] > edge else 'lowest'} we have on record from the last seven days is {usd(edge)}."
    elif x.get("was_t") and not x["was"]:
        why += f" At {when_(x['was_t'])} it gave none."
    elif x.get("was_t"):
        why += f" The last we could confirm was {usd(x['was'])}{both}, at {when_(x['was_t'])}."
    else:
        why += " That is far more than on any of the last seven days we have on record."
    if h := x.get("heard"):
        why += f" By {h['source']} it is {usd(h['usd'])}."
    elif x.get("asks"):
        why += " We asked a second source of its own and had no answer."
    elif x.get("sum") is not None:
        why += f" Its pools then add up to {usd(x['sum'])}, against the {usd(x['total'])} it states for all of them."
    else:
        why += " We have no second source to check it with."
    if x.get("mixed"):
        use = "Until it is confirmed, the last confirmed figure of each is counted while under an hour old, and then none."
    elif x.get("counted") is not None:
        use = f"Until it is confirmed, {usd(x['counted'])}{both}, read at {when_(x['counted_t'])}, is counted{f' for {them}' if ms else ''} instead."
    else:
        where = ("in no perps total" if perps else "in no token's volume" if x.get("sum") is not None
                 else "in no volume total and no token's volume")
        use = f"Until it is confirmed, it is {where} here."
    return why, use


def _volume_odd(v: str, name: str, x: dict, perps: bool, now: int) -> dict:
    usd = lambda n: _usd(n) if n else "$0"  # noqa: E731
    whose = f"{name}'s {listed([_market(s) for s in x['names']], 2)} volume" if x.get("names") else f"{name}'s 24h volume"
    says = "no figure given any more" if x.get("gone") else f"{usd(x['now'])} reported"
    stands = x.get("counted") is not None or x.get("mixed")
    if x.get("counted") is not None:
        says += f"; {usd(x['counted'])} from {when(x['counted_t'], now)} is counted instead"
    elif not x.get("gone"):
        says += ", which we could not confirm"
    return _entry(v, name, "volume_odd", PERPS if perps else ["volume"], x["since"], f"{whose} ({says})",
                  " ".join(volume_words(name, x, lambda t: when(t, now), perps)), x.get("names") or ()) | ({"doubt": True} if stands else {})


# what is wrong with the books our account key gives, against the same ones on the venue's public route (temple_routes.py
# ``judge``): of several books, of one
ROUTE = {"refused": ("cannot be read", "cannot be read"),
         "unusable": ("come with a side empty, crossed or stamped long ago", "comes with a side empty, crossed or stamped long ago"),
         "short": ("come with about {now} price levels instead of {was}", "comes with about {now} price levels instead of {was}"),
         "still": ("have stopped changing, and its public ones have not", "has stopped changing, and its public one has not"),
         "price": ("show other prices than its public ones", "shows another price than its public one"),
         "size": ("show other sizes than its public ones", "shows other sizes than its public one")}


def route_words(x: dict) -> str:
    """"the order books we read with our account key come with about 5 price levels instead of 57": for a reader, and for
    the owner (watchdog.py)."""
    names = [_market(s) for s in x.get("names") or ()]
    which = ("order books" if x.get("whole") else f"{names[0]} order book" if len(names) == 1 else f"{listed(names)} order books")
    return f"the {which} we read with our account key {ROUTE[x['why']][not x.get('whole') and len(names) == 1].format(**x)}"


def _odd(r: dict, found: list[dict], now: int) -> list[dict]:
    """What a venue that was read answered that cannot be so, or stopped listing, in words."""
    v, name, perps = r["id"], r["name"], r["kind"] == "Perpetuals"
    out = []
    for x in found:
        kind, at, names = x["kind"], when(x["since"], now), [_market(s) for s in x.get("names") or ()]
        if kind == "volume":
            out.append(_volume_odd(v, name, x, perps, now))
        elif kind == "fee":
            n, lost = len(names), x.get("out") or []
            short = (f"{name}'s {listed([_market(s) for s in lost], 2)}" if lost else
                     f"{name}'s fees on {n} market{'' if n == 1 else 's'}, taken from an earlier reading")
            out.append(_entry(v, name, "fees", ["prices"], x["since"], short,
                              f"{name}: since {at} the fee it states for {listed(names)} cannot be right"
                              + (", so its last good fee is used here" if len(lost) < n else "")
                              + (f"{', and' if len(lost) < n else ', so'} {listed([_market(s) for s in lost])} "
                                 f"{'is' if len(lost) == 1 else 'are'} left out, with no good fee read before" if lost else "") + ".",
                              x.get("names") or ()) | ({} if lost else {"doubt": True}))
        elif kind == "funding":
            over = [_market(s) for s in x["over"]] if "over" in x else names
            said = [f"since {at} the funding rate it states for {listed(over)} is over 4% an hour, which cannot be right"] if over else []
            if step := x.get("step"):
                rest = len(names) - len(over) - 1
                said.append(f"since {at} the funding rate it states for {_market(step['name'])}{f' and {rest} more' if rest else ''} is far "
                            f"from the last one before it ({rate_words(step['now'])} an hour, {rate_words(step['was'])} before), which we "
                            "could not confirm")
            out.append(_entry(v, name, "funding", PERPS, x["since"], f"{name}'s funding rate on {listed(names, 2)}",
                              f"{name}: {'; '.join(said)}, so {'they are' if len(names) > 1 else 'it is'} shown as unknown.",
                              [s.split(" ")[-1] for s in x.get("names") or ()]))  # "V2 BTC-USDCx" bears on BTC
        elif kind == "pool":
            n = len(names)
            out.append(_entry(v, name, "pools_odd", ["prices"], x["since"], f"{name}'s {listed(names, 2)}",
                              f"{name}: the price of {listed(names)} moved over three times between two readings and no other "
                              f"market of the token agrees, so {'it is' if n == 1 else 'they are'} in no price, depth or comparison here.",
                              x.get("names") or ()))
        elif kind == "size":
            n = len(names)
            out.append(_entry(v, name, "pools_size", ["prices"], x["since"], f"{name}'s {listed(names, 2)}",
                              f"{name}: at {at} the size of {listed(names)} changed {size_words(x['times'])} between two readings. Trading cannot do "
                              "that, only somebody who adds or takes out liquidity, "
                              f"so {'it is' if n == 1 else 'they are'} in no price, depth, liquidity or comparison here "
                              f"until {'its' if n == 1 else 'their'} size is back or has stood for an hour.", x.get("names") or ()))
        elif kind == "price":
            n = len(names)
            says = (f"the price of its {names[0]} book is {jump_words(x['prices'])}" if n == 1 else
                    f"the prices of its {listed(names)} books are far from their last ones and from the other venues'")
            lone = any(p[2] is None for p in x["prices"].values())
            out.append(_entry(v, name, "books_odd", ["prices"], x["since"], f"{name}'s {listed(names, 2)}",
                              f"{name}: since {at} {says}, so {'it is' if n == 1 else 'they are'} in no price, depth or comparison here until "
                              f"{'it is' if n == 1 else 'they are'} back in line{' or has held for an hour' if lone and n == 1 else ' or have held for an hour' if lone else ''}.",
                              x.get("names") or ()))
        elif kind == "quote":
            n, (q, usd) = len(names), next(iter(x["quotes"].items()))
            out.append(_entry(v, name, "books_quote", ["prices"], x["since"], f"{name}'s {listed(names, 2)}",
                              f"{name}: since {at} {quote_name(q, names)}, the dollar token {listed(names)} {'is' if n == 1 else 'are'} quoted in, "
                              f"trades at {price(usd)} there, so nothing is priced through it and {'that book is' if n == 1 else 'those books are'} "
                              "in no price, depth or comparison here until it is between $0.90 and $1.10.", x.get("names") or ()))
        elif kind == "still":
            n = len(names)
            far = f"{abs(next(iter(x['off'].values()))):.1%} away" if n == 1 else "away"
            out.append(_entry(v, name, "books_still", ["prices"], x["since"], f"{name}'s {listed(names, 2)}",
                              f"{name}: its {listed(names)} book{' has' if n == 1 else 's have'} not changed since {at} while the price on other "
                              f"venues moved {far}, so {'it is' if n == 1 else 'they are'} in no price, depth or comparison here until "
                              f"{'it moves' if n == 1 else 'they move'}.", x.get("names") or ()))
        elif kind == "list":
            what, one = "market" if r["kind"] != "Spot AMM" else "pool", x["gone"] == 1
            # the volume counted while the one it reports is in doubt is from when they were listed
            but = next((f" but the volume counted from {when(y['counted_t'], now)}" for y in found
                        if y["kind"] == "volume" and y.get("counted") is not None and not y.get("names")), "")
            out.append(_entry(v, name, "list", PERPS if perps else ["prices"], x["since"],
                              f"{x['gone']} {what}{'' if one else 's'} {name} no longer lists",
                              f"{name}: {x['gone']} of the {x['of']} {'live ' if x.get('live') else ''}{what}s it listed until {at} {'is' if one else 'are'} no longer on its list "
                              f"({listed(names)}), so {'it is' if one else 'they are'} in no figure here{but}.", x.get("names") or ()))
        elif kind == "levels":
            out.append(_entry(v, name, "levels", ["prices"], x["since"], f"most of the depth on {name}'s books",
                              f"{name}: since {at} its order books come with about {x['now']} price level{'' if x['now'] == 1 else 's'} "
                              f"instead of about {x['was']}"
                              + (f" and {x['near']:.0%} of the dollars near their price" if (x.get("near") or 1) < 0.9 else "")
                              + ", so its depth and its larger trades read low here."))
        elif kind == "route":  # nothing is missing: said because the figures come from elsewhere than usual
            one = not x.get("whole") and len(names) == 1
            out.append(_entry(v, name, "route", ["prices"], x["since"],
                              f"{name}'s {'order books' if x.get('whole') else listed(names, 2)} (its public route since {at})",
                              f"{name}: since {at} {route_words(x)}, so {'it is' if one else 'they are'} read from its public route here, "
                              "which needs no key. No figure here leaves "
                              f"{'it' if one else 'them'} out.", () if x.get("whole") else x.get("names") or ()))
    return out


def _coins(v: str, name: str, x: dict) -> dict:
    """The coins launched on ``name``: read as no market, so what they trade is in no figure, and always said with its size."""
    usd, unpriced = x.get("usd"), x.get("unpriced") or []
    out = _entry(v, name, "coins", ["volume"], None, f"{name}'s launched coins",
                 f"{name}: the coins launched on it are not read here as markets, so what they trade is in no venue's volume and "
                 "not in the volume total.", x.get("tokens") or ())
    if usd is None:
        return out | {"text": out["text"] + " How much that is could not be read right now."}
    much = f"{'at least ' if unpriced else ''}{_usd(usd)} in 24 hours"
    but = f", without those traded against {listed(unpriced)}, which we have no dollar price of" if unpriced else ""
    return out | {"short": f"{out['short']} ({much})", "text": f"{out['text']} By {name}'s own list they traded {much}{but}.",
                  "last_volume_usd": round(usd, 2)}


def quote_name(q: str, names: list[str]) -> str:
    """A quote token as its markets spell it: "TRUSD" -> "trUSD"."""
    return next((s.rpartition("/")[2] for s in names if s.rpartition("/")[2].upper() == q), q)


def _fell(x: dict, now: int) -> dict:
    """A token whose depth fell away (guards.py ``depths``): in the figures as it is, so it is said as a doubt."""
    k, at = x.get("name") or x["token"], when(x["since"], now)
    return _entry(None, k, "depth_fell", ["prices"], x["since"], f"{k}'s depth ({depth_words(x)} at {at})",
                  f"{k}: at {at} the dollars within 1% of its price fell {depth_words(x)} between two readings, over the venues we read, and "
                  "have not come back. Its price here rests on little, and a trade of any size costs more than before.", [k]) | {"doubt": True}


def build(rows: list[dict], now: int, *, since: dict[str, int], stale: dict[str, int],
          temple_books: bool = True, books: dict[str, list[str]] | None = None,
          unread: dict[str, dict[str, float]] | None = None, pairs: list[str] | None = None,
          halted: dict[str, int] | None = None, odd: list[dict] | None = None, states: dict[str, dict[str, str]] | None = None,
          priced: set[str] | None = None, unvalued: dict[str, list[str]] | None = None, coins: dict[str, dict] | None = None) -> list[dict]:
    """The tick's gaps, the widest first. ``rows`` are venues.json's; ``since`` a venue's last good read, or
    since when it is out; ``stale`` summary.json's ``stale_feeds``; ``temple_books`` whether Temple's books
    were read (its row stays up on its volume alone); ``books`` the books that gave no usable prices, by
    venue; ``unread`` the markets that trade by the venue's own report and whose book is in none of our figures,
    with their 24h volume in dollars; ``pairs`` the comparisons that failed; ``halted`` the venues whose every
    market is halted by the venue itself, and since when; ``odd`` what a venue answered that cannot be so (guards.py);
    ``states`` why a book of ``unread`` is in no figure, where the venue's own answer says it (``_books_said``); ``priced`` the
    venues with a price in this tick's figures (None: every row that says so); ``unvalued`` the markets whose volume is in
    the venue's own total while we cannot tell how many dollars of it are theirs; ``coins`` what the coins launched on a venue
    traded by its own list (``collect._coins``; {} when it was not read)."""
    out, books, unread = [], books or {}, unread or {}
    down = {r["id"] for r in rows if r["status"] == "down"}
    for r in rows:
        v, name, perps = r["id"], r["name"], r["kind"] == "Perpetuals"
        if r["status"] == "down":
            why = (f"its public feed has not changed since {when(stale[v], now)}" if v in stale
                   else f"not read since {when(since[v], now)}" if since.get(v) else "not read right now")
            if x := next((x for x in odd or () if x["venue"] == v and x["kind"] == "reserves"), None):
                why = (f"at {when(x['since'], now)} the reserves it states for {x['n']} of its {x['of']} pools all moved about "
                       f"{_many(x['times'])} at once, which trading cannot do")
            ending = v in stale and RETIRING.get(v)
            if ending:
                why = f"{ending}; its public feed has not changed since {when(stale[v], now)}"
            where = "it is in no perps figure" if perps else "it is in no price, depth, comparison or volume total"
            out.append(_entry(v, name, "all", PERPS if perps else SPOT, stale.get(v) or since.get(v),
                              f"{name} ({why})", f"{name}: {why}, so {where} here until it is."
                              if v not in stale else f"{name}: {why}, so {where} here"
                              f"{'' if ending else ' until it moves again'}."))
            continue
        if r["status"] not in ("priced", "volume"):
            continue  # no public market data, or a testnet: never read, and listed so
        if since_h := (halted or {}).get(v):  # it answers, and nothing on it is open (Kora, 30 Dec 2026)
            out.append(_entry(v, name, "books", ["prices"], since_h, f"{name}'s order books (every market halted by "
                              f"{name}; last seen open {when(since_h, now)})",
                              f"{name}: it has halted every one of its markets, last seen open {when(since_h, now)}, so it is in "
                              "no price, depth or comparison here until they open."
                              + (" Its 24-hour volume is what it traded before." if r.get("volume_24h_usd") else ""))
                       | {"halted": True})
        elif v == "temple" and not temple_books:
            at = f"since {when(since[v], now)}" if since.get(v) else "right now"
            what, been = f"not read {at}", f"are not read {at}"
            if v in stale:  # answered, but the same books every time (feed_watch.py)
                what = f"unchanged since {when(stale[v], now)}"
                been = f"have not changed since {when(stale[v], now)}"
            vol = "Its 24-hour volume is read and counted." if r.get("volume_24h_usd") is not None else \
                "Its 24-hour volume is not read either."
            out.append(_entry(v, name, "books", ["prices"], stale.get(v) or since.get(v), f"{name}'s order books ({what})",
                              f"{name}: its order books {been}, so it is in no price, depth or "
                              f"comparison here. {vol}"))
        elif books.get(v) or unread.get(v):
            failed = sorted(books.get(v) or ())
            never = {k: x for k, x in (unread.get(v) or {}).items() if k not in failed}
            said, them, state = [], [_market(k) for k in failed], {k: x for k, x in ((states or {}).get(v) or {}).items() if k in never}
            if n := len(failed):
                said.append(f"{n} order book{'' if n == 1 else 's'} gave no usable prices at the last read "
                            f"({listed(them)}), so {'it is' if n == 1 else 'they are'} in no price, depth or "
                            "comparison here.")
            said += _books_said(name, never, state)
            them += [_market(k) + (f" ({state_words(state[k])})" if k in state else "")
                     for k in sorted(never, key=lambda k: -(never[k] or 0))]
            out.append(_entry(v, name, "markets", ["prices"], None, f"{name}'s {listed(them, 2)}",
                              f"{name}: {' '.join(said)}", [*failed, *never]) | ({"states": state} if state else {}))
        if ms := sorted(set((unvalued or {}).get(v) or ()) - set(books.get(v) or ()) - set(unread.get(v) or ())):
            one = len(ms) == 1
            out.append(_entry(v, name, "markets", ["prices"], None, f"{name}'s {listed([_market(k) for k in ms], 2)}",
                              f"{name}: {len(ms)} market{' trades' if one else 's trade'} against a token we have no dollar price of "
                              f"({listed([_market(k) for k in ms])}). What {'it' if one else 'they'} traded is in {name}'s own 24-hour "
                              "volume and in no token's volume here.", ms))
        if coins and v in coins:
            out.append(_coins(v, name, coins[v]))
        out += _odd(r, [x for x in odd or () if x["venue"] == v], now)
        doubt = next((x for x in odd or () if x["venue"] == v and x["kind"] == "volume"), None)
        if doubt and r.get("volume_24h_usd") is None:
            continue  # said above, with what it reports
        if v in NO_VOLUME or perps and r.get("volume_24h_usd") is None:
            continue
        if r.get("volume_24h_usd") is None:
            out.append(_entry(v, name, "volume", ["volume"], None, f"{name}'s volume (no figure we can use)",
                              f"{name}: no 24-hour volume figure we can use right now, so it is not in the volume total."
                              # not of a venue whose volume alone is read (Cardiv, case i2), nor with every pool of it left out (e3b)
                              + (" Its prices are read." if r["status"] == "priced" and (priced is None or v in priced) else "")))
        elif r.get("volume_partial"):
            unheard = [s for s in r.get("volume_missing_markets") or [] if s not in ((doubt or {}).get("names") or ())]
            if doubt and not unheard:
                continue  # all it lacks is what is in doubt, said above
            ms = [_market(s) for s in unheard]
            n = len(ms)
            some = f"{n} market{'' if n == 1 else 's'} with no figure ({listed(ms)})" if n else "some of its markets"
            out.append(_entry(v, name, "volume_part", ["volume"], None, f"part of {name}'s volume",
                              f"{name}: its 24-hour volume leaves out {some}"
                              f"{'' if doubt else ', so it and the volume total read low'}.", unheard))
        elif r.get("volume_scope"):
            out.append(_entry(v, name, "volume_part", PERPS if perps else ["volume"], None, f"part of {name}'s volume",
                              f"{name}: its 24-hour volume covers its {r['volume_scope']} right now"
                              + ("." if doubt else f", so it and the {'perps' if perps else 'volume'} total read low.")))
    out += [_fell(x, now) for x in sorted((x for x in odd or () if x["kind"] == "depth"), key=lambda x: -x["was"])]
    if pairs:
        named = listed(sorted(p.replace(":", "/") for p in pairs))
        out.append(_entry(None, None, "pairs", ["prices"], None, f"{len(pairs)} comparison{'' if len(pairs) == 1 else 's'}",
                          f"The best-execution comparison for {named} could not be worked out this time and is not shown.",
                          pairs))
    # Rocky's spot and perps books are two rows of one venue: out together, they are one gap
    if {"rocky", "rocky_perp"} <= down:
        spot = next(x for x in out if x["venue"] == "rocky")
        spot["affects"] = SPOT + PERPS
        out = [x for x in out if x["venue"] != "rocky_perp"]
    rank = {"all": 0, "books": 1, "volume": 2, "volume_odd": 3, "volume_part": 3, "levels": 3, "list": 4, "markets": 4,
            "pools_odd": 4, "pools_size": 4, "books_odd": 4, "books_quote": 4, "books_still": 4, "coins": 4, "depth_fell": 5, "fees": 5,
            "funding": 5, "route": 5, "pairs": 6}
    return sorted(out, key=lambda x: (rank[x["missing"]], x["name"] or ""))


def of(entries: list[dict] | None, *what: str) -> list[dict]:
    """The entries that touch any of ``what`` ("prices", "volume", "perps")."""
    return [x for x in entries or [] if set(what) & set(x.get("affects") or ())]


# a pool or a book that was read and is left out for what it said, and why in a few words
LEFT_OUT = {"pools_odd": "price in doubt", "pools_size": "size in doubt", "books_odd": "price in doubt", "books_quote": "its dollar token in doubt",
            "books_still": "not moving"}
ONE_MARKET = tuple(LEFT_OUT)
BY_MARKET = ("markets", *ONE_MARKET, "list", "fees", "funding", "depth_fell")  # entries about the markets they name, not the whole venue


BOOK_VENUES = ("temple", "kora", "edel", "rocky")  # whose markets are order books; the others' are pools


def bears_on(x: dict) -> set[str]:
    """The tokens a gap in single markets bears on: a book's base (Temple's own CC/USDC is CC's), and either token of a
    pool but CC, which every other market of the token has too, and the dollar. A pool of CC against USDCx is CC's. Launched
    coins bear on the tokens they are traded against, which the entry names, CC among them."""
    if x["missing"] == "coins":
        return {s.upper() for s in x.get("markets") or ()}
    out: set[str] = set()
    for s in x.get("markets") or ():
        a, _, b = s.partition(" ")[0].upper().partition("/")
        out |= {base(s)} if not b or x.get("venue") in BOOK_VENUES else {a, b} - {"CC", "USDCX"} or {"CC"}
    return out


def touching(entries: list[dict] | None, *keys: str) -> list[dict]:
    """The entries that bear on a trade or a price of these tokens (keys, "CBTC"): every venue out, and a
    single book only when it trades one of them or CC, which a two-swap route goes through."""
    asked = {k.upper() for k in keys}
    want = asked | {"CC"}
    by_market = lambda x: x["missing"] in (*BY_MARKET, "coins") or x["missing"] in ("volume_odd", "route") and x.get("markets")  # noqa: E731
    return [x for x in entries or [] if x["missing"] != "pairs"
            # no route goes through a launched coin: said for the tokens they are traded against alone
            and (not by_market(x) or bool((asked if x["missing"] == "coins" else want) & bears_on(x)))]


def hides(entries: list[dict] | None, venue: str, what: str, now: int, value: float | None = None) -> list[dict]:
    """The gaps that could make ``venue`` look first, or hold a larger share, only because a rival was not
    read: with Temple out for an hour, Kora's page would have called it Canton's largest spot venue. No such
    claim is made while one stands. A gap older than a week leaves the claim, with the gap named beside it.
    ``value``: the venue's own figure; a rival whose last 24h volume was under half of it hides nothing."""
    out = []
    for x in of(entries, what):
        if x["missing"] == "volume_odd" and x["venue"] == venue:  # nor is one made on a figure that jumped
            out.append(x)
            continue
        if x["venue"] in (None, venue) or x["missing"] in ("markets", "pairs", "fees", "funding", "coins", "route", *ONE_MARKET):
            continue  # ``coins`` stands every day, so it leaves the claim and is named beside it
        if x.get("since") and now - x["since"] > 7 * DAY:
            continue
        last = x.get("last_volume_usd")
        if what == "volume" and value and last is not None and last * 2 < value:
            continue
        out.append(x)
    return out


DOUBT = "Not confirmed:"
ELSEWHERE = "Read by another route:"


def line(entries: list[dict], lead: str) -> str:
    """"``lead`` Kora (not read since 15:24 UTC) and part of Edel's volume.", or "" with nothing left out. What the
    figures hold an earlier reading of (``doubt``) is said apart, and what they took from another route: neither is left out."""
    here = [x["short"] for x in entries if x["missing"] == "route"]
    entries = [x for x in entries if x["missing"] != "route"]
    out, doubt = [x["short"] for x in entries if not x.get("doubt")], [x["short"] for x in entries if x.get("doubt")]
    return " ".join([*([f"{lead} {listed(out, 12)}."] if out else []),  # every venue by name
                     *([f"{DOUBT} {listed(doubt, 12)}."] if doubt else []),
                     *([f"{ELSEWHERE} {listed(here, 12)}."] if here else [])])


def outside_total(entries: list[dict] | None) -> list[dict]:
    """What a 24h spot volume total leaves out, those that publish none included: the note beside the total. A
    volume in doubt is there too, with ``doubt`` while an earlier figure is counted in its place."""
    return [{k: x[k] for k in ("venue", "name", "missing", "since", "short", "text", "doubt") if k in x} for x in of(entries, "volume")
            if not x.get("doubt") or x["missing"] == "volume_odd"] + [
        {"venue": v, "name": n, "missing": "volume", "since": None, "short": f"{n} (publishes no volume)",
         "text": f"{n}: publishes no volume, so it is not in the volume total."} for v, n in NO_VOLUME.items()
        if v not in {x["venue"] for x in entries or []}]
