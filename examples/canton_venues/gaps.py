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
books gave no usable prices, or trade and are not read by us at all), ``pairs`` (a comparison that could not be computed, no venue's fault).
``since`` is null when we do not know since when. The words say what we could not read, never whose fault it is.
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
    return f"${x / 1e6:.1f}M" if x >= 999_500 else f"${x / 1e3:.0f}K" if x >= 1000 else "under $1K"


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


def build(rows: list[dict], now: int, *, since: dict[str, int], stale: dict[str, int],
          temple_books: bool = True, books: dict[str, list[str]] | None = None,
          unread: dict[str, dict[str, float]] | None = None, pairs: list[str] | None = None,
          halted: dict[str, int] | None = None) -> list[dict]:
    """The tick's gaps, the widest first. ``rows`` are venues.json's; ``since`` a venue's last good read, or
    since when it is out; ``stale`` summary.json's ``stale_feeds``; ``temple_books`` whether Temple's books
    were read (its row stays up on its volume alone); ``books`` the books that gave no usable prices, by
    venue; ``unread`` the markets that trade by the venue's own report and whose book is in none of our figures,
    with their 24h volume in dollars; ``pairs`` the comparisons that failed; ``halted`` the venues whose every
    market is halted by the venue itself, and since when."""
    out, books, unread = [], books or {}, unread or {}
    down = {r["id"] for r in rows if r["status"] == "down"}
    for r in rows:
        v, name, perps = r["id"], r["name"], r["kind"] == "Perpetuals"
        if r["status"] == "down":
            why = (f"its public feed has not changed since {when(stale[v], now)}" if v in stale
                   else f"not read since {when(since[v], now)}" if since.get(v) else "not read right now")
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
            said, them = [], [_market(k) for k in failed]
            if n := len(failed):
                said.append(f"{n} order book{'' if n == 1 else 's'} gave no usable prices at the last read "
                            f"({listed(them)}), so {'it is' if n == 1 else 'they are'} in no price, depth or "
                            "comparison here.")
            if n := len(never):
                # 29 Dec 2026: gold read $1.3M a day with Kora's $6.0M in a book we do not read, said on no page but Kora's
                most = [_market(k) for k in sorted(never, key=lambda k: -(never[k] or 0))]
                known = None not in never.values()  # a market we cannot value is in ``volume_missing_markets`` too
                said.append(f"{n} order book{'' if n == 1 else 's'} that trade{'s' if n == 1 else ''} "
                            f"{'is' if n == 1 else 'are'} not read by us ({listed(most)}"
                            f"{f'; {_usd(sum(never.values()))} in 24 hours' if known else ''}), so "
                            f"{'it is' if n == 1 else 'they are'} in no price, depth, comparison or token's volume here."
                            f"{f' That volume is in {name}{chr(39)}s own figure and in the total.' if known else ''}")
                them += most
            out.append(_entry(v, name, "markets", ["prices"], None, f"{name}'s {listed(them, 2)}",
                              f"{name}: {' '.join(said)}", [*failed, *never]))
        if v in NO_VOLUME or perps and r.get("volume_24h_usd") is None:
            continue
        if r.get("volume_24h_usd") is None:
            out.append(_entry(v, name, "volume", ["volume"], None, f"{name}'s volume (no figure we can use)",
                              f"{name}: no 24-hour volume figure we can use right now, so it is not in the volume "
                              "total. Its prices are read."))
        elif r.get("volume_partial"):
            ms = [_market(s) for s in r.get("volume_missing_markets") or []]
            n = len(ms)
            some = f"{n} market{'' if n == 1 else 's'} with no figure ({listed(ms)})" if n else "some of its markets"
            out.append(_entry(v, name, "volume_part", ["volume"], None, f"part of {name}'s volume",
                              f"{name}: its 24-hour volume leaves out {some}, so it and the volume total read low.",
                              r.get("volume_missing_markets") or ()))
        elif r.get("volume_scope"):
            out.append(_entry(v, name, "volume_part", PERPS if perps else ["volume"], None, f"part of {name}'s volume",
                              f"{name}: its 24-hour volume covers its {r['volume_scope']} right now, so it and the "
                              f"{'perps' if perps else 'volume'} total read low."))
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
    rank = {"all": 0, "books": 1, "volume": 2, "volume_part": 3, "markets": 4, "pairs": 5}
    return sorted(out, key=lambda x: (rank[x["missing"]], x["name"] or ""))


def of(entries: list[dict] | None, *what: str) -> list[dict]:
    """The entries that touch any of ``what`` ("prices", "volume", "perps")."""
    return [x for x in entries or [] if set(what) & set(x.get("affects") or ())]


def touching(entries: list[dict] | None, *keys: str) -> list[dict]:
    """The entries that bear on a trade or a price of these tokens (keys, "CBTC"): every venue out, and a
    single book only when it trades one of them or CC, which a two-swap route goes through."""
    want = {k.upper() for k in keys} | {"CC"}
    return [x for x in entries or [] if x["missing"] not in ("markets", "pairs")
            or x["missing"] == "markets" and any(base(s) in want for s in x.get("markets") or ())]


def hides(entries: list[dict] | None, venue: str, what: str, now: int, value: float | None = None) -> list[dict]:
    """The gaps that could make ``venue`` look first, or hold a larger share, only because a rival was not
    read: with Temple out for an hour, Kora's page would have called it Canton's largest spot venue. No such
    claim is made while one stands. A gap older than a week leaves the claim, with the gap named beside it.
    ``value``: the venue's own figure; a rival whose last 24h volume was under half of it hides nothing."""
    out = []
    for x in of(entries, what):
        if x["venue"] in (None, venue) or x["missing"] in ("markets", "pairs"):
            continue
        if x.get("since") and now - x["since"] > 7 * DAY:
            continue
        last = x.get("last_volume_usd")
        if what == "volume" and value and last is not None and last * 2 < value:
            continue
        out.append(x)
    return out


def line(entries: list[dict], lead: str) -> str:
    """"``lead`` Kora (not read since 15:24 UTC) and part of Edel's volume.", or "" with nothing left out."""
    return f"{lead} {listed([x['short'] for x in entries], 12)}." if entries else ""  # every venue by name


def outside_total(entries: list[dict] | None) -> list[dict]:
    """What a 24h spot volume total leaves out, those that publish none included: the note beside the total."""
    return [{k: x[k] for k in ("venue", "name", "missing", "since", "short", "text")} for x in of(entries, "volume")] + [
        {"venue": v, "name": n, "missing": "volume", "since": None, "short": f"{n} (publishes no volume)",
         "text": f"{n}: publishes no volume, so it is not in the volume total."} for v, n in NO_VOLUME.items()
        if v not in {x["venue"] for x in entries or []}]
