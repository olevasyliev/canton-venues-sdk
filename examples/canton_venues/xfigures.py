"""The figures and the words of the X posts (xauto.py): one function per kind of post.

Each builds a ``Story``: the headline, the numbers the card draws (xcards.py) and the post's text. Rules:

- Every figure is worked out twice, the second time from another record or by another road, and a post
  whose two answers disagree is not made (``Odd``). What is checked against what is in each function. The
  markets Temple's settled volume leaves out are read a second time by the daily cross-check, not here
  (``Data.beyond``).
- Data that is missing or old is ``NotReady``: the caller may ask again some minutes later.
- The headline is picked by rule from a few fixed sentences, in order, and one whose figure has barely
  moved since it last went out is passed over; with none left there is no post (``Repeat``).
- A text is under 280 characters as X counts them and carries no link and no domain: a post with a link
  costs 13 times one without (docs.x.com, read 14 Dec 2026); the address is on the card.
"""

from __future__ import annotations

import json
import logging
import math
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import gaps
import market_archive
from crosscheck import TEMPLE, TEMPLE_DOLLARS, http_get, temple_listed, temple_tape
from model import OWN_DOLLARS, STABLES, metals_open
from xpost import LIMIT, LINK, x_len

log = logging.getLogger("xfigures")

DAY, HOUR = 86400, 3600
API = "https://cantonvenues.com/api/v1"
DAY_RECORDS = "weekly/days.json"  # each venue's own record of every day we read, from 23 Sep 2026 (weekly.py)
KORA = "https://spot.api.prod.kora.so/public/v1/exchange/candlesticks/"
COINBASE = "https://api.exchange.coinbase.com/products/"
NEW_YORK = ZoneInfo("America/New_York")
DOMAIN = re.compile(r"\w\.[a-z]{2,}", re.IGNORECASE)   # a full stop inside a word is an address to X
FRESH_S = 20 * 60          # a file the collector writes every five minutes
COVER = 0.9                # the readings a window must have, of those it should
MOST_ASKED = 40            # times one card asks Temple whether a market traded on days the daily record does not name it on

# what a token is, for people: token key -> asset
ASSET = {"CBTC": "Bitcoin", "CETH": "Ether", "BETH": "Ether", "EXAU": "Gold", "EXAG": "Silver", "CSOL": "Solana",
         "CC": "Canton Coin", "CHYPE": "HYPE"}
ICON = {"Bitcoin": "CBTC", "Ether": "CETH", "Gold": "EXAU", "Silver": "EXAG", "Solana": "CSOL", "Canton Coin": "CC", "HYPE": "CHYPE"}
METALS = "Gold and silver"
TRADED_ON = {"temple": "Temple", "kora": "Kora"}
VENUE = {"temple": "Temple", "kora": "Kora", "rocky": "Rocky", "cantex": "Cantex", "oneswap": "OneSwap",
         "tradecraft": "Tradecraft", "poolparty": "Pool Party", "supanova": "Supanova", "cardiv": "Cardiv"}


class Hold(Exception):
    """No post, and why, in a line for the owner."""


class NotReady(Hold):
    """Data missing or old: it may be there in a few minutes."""


class Odd(Hold):
    """Two readings of the same figure disagree, or it is far from its usual size."""


class Repeat(Hold):
    """Nothing new to say: every headline's figure barely moved since it last went out."""


class Nothing(Hold):
    """No occasion today (the Friday milestone): nobody needs telling."""


@dataclass
class Story:
    kind: str
    title: str
    sub: str
    src: str
    text: str
    d: dict
    key: str                    # which headline this is, for "barely moved"
    value: float
    subject: str = ""
    series: str = ""
    poll: list[str] | None = None
    note: dict = field(default_factory=dict)  # kept in the ledger for a later post


@dataclass
class Line:
    """One possible headline: its figure, and how far that must move before it can be said again."""
    key: str
    value: float
    tol: float
    title: str
    text: str
    relative: bool = True


Last = Callable[[str, str, str], float | None]   # (kind, subject, headline key) -> its last figure


# === sources ================================================================

class Data:
    """The collector's files, or the same files over the open API when ``api`` is None, the state
    directory's archive, and the outside records the second readings come from."""

    def __init__(self, now: datetime, api: Path | None = None, state: Path | None = None, get=http_get):
        self.now, self.t, self.api, self.state, self.get = now, int(now.timestamp()), api, state, get
        self._docs: dict[str, dict] = {}
        self._temple: dict[tuple[int, int], dict[str, float]] = {}
        self._markets: set[str] | None = None
        self._traded: dict[tuple[str, int, int], date | None] = {}

    def doc(self, name: str, fresh: int | None = FRESH_S) -> dict:
        if name not in self._docs:
            place = DAY_RECORDS if name == "days" else f"api/v1/{name}.json"  # under the site's root
            try:
                raw = (json.loads((self.api.parent.parent / place).read_text()) if self.api
                       else self.get(f"{API.removesuffix('api/v1')}{place}"))
            except Exception as exc:  # noqa: BLE001
                raise NotReady(f"{name}.json could not be read ({type(exc).__name__})") from None
            if not isinstance(raw, dict):
                raise NotReady(f"{name}.json is not what it should be")
            self._docs[name] = raw
        d = self._docs[name]
        t = d.get("t") or 0
        age = self.t - int((t or [0])[-1] if isinstance(t, list) else t)
        if fresh is not None and age > fresh:
            raise NotReady(f"{name}.json is {age // 60} minutes old")
        return d

    def _outside(self, what: str, url: str, params: dict):
        try:
            return self.get(url, params)
        except Exception as exc:  # noqa: BLE001
            raise NotReady(f"{what} did not answer ({type(exc).__name__})") from None

    def temple(self, a: int, b: int) -> dict[str, float]:
        """Dollars settled on Temple from ``a`` to ``b`` by market; no window over 24 hours (it answers 400). The
        markets quoted in a dollar only: the others are in ``beyond``."""
        if not 0 < b - a <= DAY:
            raise ValueError("Temple takes windows of up to 24 hours")
        if (a, b) not in self._temple:
            iso = lambda t: datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            raw = self._outside("Temple", TEMPLE, {"start_time": iso(a), "end_time": iso(b)})
            try:
                out: dict[str, float] = {}
                for m in raw["markets"]:
                    out[_dollar(m["symbol"])] = out.get(_dollar(m["symbol"]), 0.0) + float(m["quote_volume"])
                total = float(raw["total_volume_usd"])
            except (KeyError, TypeError, ValueError):
                raise NotReady("Temple's volume came without its markets") from None
            if abs(sum(out.values()) - total) > max(1.0, 0.001 * total):
                raise Odd(f"Temple's markets add up to {sum(out.values()):,.0f}, its total says {total:,.0f}")
            self._temple[a, b] = out
        return self._temple[a, b]

    def temple_many(self, windows: list[tuple[int, int]]) -> list[dict[str, float]]:
        with ThreadPoolExecutor(3) as ex:
            return list(ex.map(lambda w: self.temple(*w), windows))

    def quoted_otherwise(self) -> set[str]:
        """The markets on Temple's public list that are quoted in another token than a dollar."""
        if self._markets is None:
            try:
                self._markets = {s for s in temple_listed(self.get) if _otherwise(s)}
            except Exception as exc:  # noqa: BLE001
                raise NotReady(f"Temple's list of markets could not be read ({type(exc).__name__})") from None
        return self._markets

    def traded(self, symbol: str, a: int, b: int) -> date | None:
        """The day of a market's last settled trade from ``a`` to ``b``, None without one: one trade is asked for."""
        if (symbol, a, b) not in self._traded:
            rows, _ = temple_tape(lambda url, q: self._outside("Temple's list of trades", url, q), symbol, a + 1, b, limit=1)
            try:
                self._traded[symbol, a, b] = datetime.fromtimestamp(int(rows[0]["trade_timestamp"]) / 1000, UTC).date() if rows else None
            except (KeyError, TypeError, ValueError):
                raise NotReady("Temple's list of trades is not what it should be") from None
        return self._traded[symbol, a, b]

    def beyond(self, days: list[date]) -> dict[date, dict[str, float]]:
        """Dollars a day on Temple's markets quoted in another token than a dollar (cSOL/SBC, CBTC/eXAU), which its
        settled volume leaves out (31 Dec 2026: Solana stood at $7.1M for a week of $13.1M). They are the daily
        record's figures: volume.json, the records it is made from for days older than its month, ``EARLIER`` for
        days before those were kept. The record adds them up from Temple's list of trades, and the daily cross-check
        does so again for the last seven days: while the two are over 10% apart the cards wait (``_held``).

        They are not added up here a third time: cSOL/SBC has some 100,000 trades a day, 5,000 a page. What is
        asked is that none is missing: for each run of days the record does not name a market on, one trade, and
        ``MOST_ASKED`` times at most. A market that did trade then makes no card."""
        month = {d["day"]: d.get("markets_usd") for v in self.doc("volume", fresh=30 * HOUR).get("venues") or []
                 if v["slug"] == "temple" for d in v["days"]}
        out: dict[date, dict[str, float]] = {}
        for d in days:
            markets = month.get(d.isoformat())
            if not markets:
                kept = self.doc("days", fresh=None).get("temple") or {}
                markets = (kept.get(str(_midnight(d))) or {}).get("markets") or {}
            out[d] = {s: float(v) for s, v in {**_earlier(d), **markets}.items() if _otherwise(s)}
        silent = [(s, a, b) for s in sorted(self.quoted_otherwise() | {s for m in out.values() for s in m})
                 for a, b in _runs([_midnight(d) for d in days if s not in out[d]], DAY)]
        if len(silent) > MOST_ASKED:
            raise Odd(f"the daily record has {len(silent)} gaps in Temple's markets in another token than a dollar, too many to ask about")
        for s, a, b in silent:
            if d := self.traded(s, a, b):
                raise NotReady(f"Temple's {s} market traded on {d.day} {d:%B} and the daily record has no figure for it")
        return out

    def kora(self, symbol: str, start: int) -> dict[int, tuple[float, float]]:
        """Kora's hourly candles from ``start``: hour -> (base volume, close)."""
        iso = datetime.fromtimestamp(start, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        raw = self._outside("Kora", KORA + symbol, {"interval": "1h", "startTime": iso})
        out = {}
        for c in (raw or {}).get("candles") or []:
            try:
                out[int(datetime.fromisoformat(c["openTime"]).timestamp())] = (float(c["v"]), float(c["c"]))
            except (KeyError, TypeError, ValueError):
                raise NotReady(f"Kora's hourly record of {symbol} is not what it should be") from None
        return out

    def coinbase(self, product: str, a: int, b: int) -> dict[int, float]:
        """Coinbase's hourly prices, each the middle of the hour's range."""
        out = {}
        while a < b:
            end = min(a + 299 * HOUR, b)
            raw = self._outside("Coinbase", f"{COINBASE}{product}/candles", {"granularity": HOUR, "start": a, "end": end})
            out |= {int(r[0]): (float(r[1]) + float(r[2])) / 2 for r in raw}
            a = end
        return out

    def archive(self, hours: int = 24) -> list[dict]:
        """One reading an hour from the collector's archive, newest first; empty without a state directory
        (a run by hand against the open API)."""
        if self.state is None:
            return []
        out = []
        for h in range(hours):
            before, _ = market_archive.around(self.state / "market", self.t - h * HOUR, 900)
            if before:
                out.append(before)
        if len(out) < hours / 2:
            raise NotReady(f"the archive has {len(out)} of the last {hours} hours")
        return out


# === words ==================================================================

def span(a: date, b: date, month: str = "%B") -> str:
    """7 to 13 December; 28 December to 3 January."""
    return f"{a.day} to {b.day} {b:{month}}" if a.month == b.month else f"{a.day} {a:{month}} to {b.day} {b:{month}}"


def low(asset: str) -> str:
    """The asset inside a sentence: gold, silver; names keep their capital."""
    return asset.lower() if asset in ("Gold", "Silver") else asset


def usd(v: float, digits: int | None = None) -> str:
    from xcards import usd as _usd
    return _usd(v, digits)


def choose(lines: list[Line], kind: str, subject: str, last: Last) -> Line:
    """The first headline whose figure has moved since it last went out."""
    told = []
    for x in lines:
        was = last(kind, subject, x.key)
        if was is None or abs(x.value - was) > (x.tol * abs(was) if x.relative else x.tol) + 1e-12:
            return x
        told.append(f"{x.key} {was:,.4g} then, {x.value:,.4g} now")
    raise Repeat("barely moved since last time: " + "; ".join(told))


def checked(s: Story) -> Story:
    """The limits every post keeps, whatever wrote it."""
    if x_len(s.text) > LIMIT:
        raise Odd(f"the text is {x_len(s.text)} characters")
    if LINK.search(s.text) or DOMAIN.search(s.text):
        raise Odd("the text carries a link")
    if s.poll is not None and not (2 <= len(s.poll) <= 4 and all(1 <= len(o) <= 25 for o in s.poll)):
        raise Odd("the poll's options break X's limits")
    return s


def agree(what: str, a: float, b: float, rel: float, absolute: float = 0.0) -> None:
    if not (math.isfinite(a) and math.isfinite(b)) or abs(a - b) > max(rel * max(abs(a), abs(b)), absolute):
        raise Odd(f"{what}: {a:,.6g} by one record, {b:,.6g} by the other")


def rotate(subjects: list[str], used: Callable[[str], int]) -> list[str]:
    """The subjects, the one longest unused first; never used before used, in the order given."""
    return sorted(subjects, key=used)


# === volume by asset (Temple and Kora) =========================================

def _midnight(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp())


def _days(a: date, n: int) -> list[date]:
    return [a + timedelta(days=i) for i in range(n)]


def last_week(today: date) -> list[date]:
    """The last whole Monday to Sunday before ``today``."""
    return _days(today - timedelta(days=today.weekday() + 7), 7)


def _dollar(symbol: str) -> str:
    """Temple's market under one name through the move of 29 Dec 2026: its CC/USDC is the CC/USDCx it was
    before, so a token's days join up and no moved pair reads as a new listing."""
    base, _, quote = symbol.partition("/")
    return f"{base}/USDCx" if quote == "USDC" else symbol


def _base(symbol: str) -> tuple[str, str]:
    base, _, quote = symbol.replace("/", "-").partition("-")
    return base.upper(), quote.upper()


def _otherwise(symbol: str) -> bool:
    """Whether a market of Temple's is quoted in another token than a dollar."""
    return _base(symbol)[1] not in TEMPLE_DOLLARS


# CBTC/eXAU in dollars a day, 1 October to 29 November 2026. The daily record holds the markets in another token than
# a dollar from 30 November on, and this one traded up to $2.5M a day before that. Added up once, on 31 Dec 2026, from
# Temple's list of trades by the code the record uses (crosscheck.temple_beyond): a day in October has up to 419,000
# trades, 84 pages, too many to ask for in a card. cSOL/SBC opened on 8 December. ``mix`` needs these days until
# February 2027, ``new`` for ``LOOK_BACK`` days.
EARLIER: dict[str, tuple[date, tuple[int, ...]]] = {"CBTC/eXAU": (date(2026, 10, 1), (
        25_354, 18_830, 35_562, 29_984, 556_081, 2_247_473, 2_133_776, 2_417_338, 1_563_111, 2_493_823, 2_360_936,
        1_966_501, 1_589_706, 1_400_297, 1_143_366, 835_095, 912_945, 983_312, 517_305, 1_006_008, 709_892, 257_775,
        122_506, 224, 16, 551, 244, 170, 169, 0, 0,
        599, 203, 0, 0, 462, 0, 176_837, 421_501, 415_059, 365_054, 209_396, 278_097, 296_823, 261_483, 212_935,
        254_003, 270_024, 146_449, 7123, 19_437, 14_605, 6520, 14_681, 2560, 73, 6066, 214, 190, 2422,
))}


def _earlier(d: date) -> dict[str, float]:
    """``EARLIER``'s dollars for one day by market, those that traded."""
    return {s: float(usd[i]) for s, (first, usd) in EARLIER.items() if 0 <= (i := (d - first).days) < len(usd) and usd[i]}


def _source(listed: bool) -> str:
    """Where a card of Temple's volume has it from; ``listed``: with a market its settled volume leaves out."""
    return "Source: Temple settled volume" + (" and list of trades" if listed else "")


def by_asset(data: Data, days: list[date]) -> Counter:
    """Dollars traded by asset on Temple and Kora over ``days``, from the volume ledger's record of each
    market and day (volume.json). Checked per asset against the venues themselves, the same markets on both
    sides: Temple's settled volume asked again beside the record's markets that it holds, and Kora's hourly
    candles (base volume at the hour's close). The markets Temple's settled volume leaves out are counted as
    recorded (``Data.beyond``: none may be missing)."""
    doc = data.doc("volume", fresh=30 * HOUR)
    out: Counter = Counter()
    rows = {v["slug"]: {d["day"]: d for d in v["days"]} for v in doc.get("venues") or []}
    for slug, name in TRADED_ON.items():
        for d in days:
            rec = rows.get(slug, {}).get(d.isoformat()) or {}
            markets = rec.get("markets_usd")
            if not markets or not rec.get("usd"):
                raise NotReady(f"no volume by market for {name} on {d.day} {d:%B}")
            agree(f"{name}'s markets on {d.isoformat()}", sum(markets.values()), float(rec["usd"]), 0.01)
            for sym, v in markets.items():
                out[ASSET.get(_base(sym)[0], "Other")] += float(v)
    again: Counter = Counter()
    once: Counter = Counter()  # what the second reading does not hold
    more = data.beyond(days)
    for d, w in zip(days, data.temple_many([(_midnight(d), _midnight(d) + DAY) for d in days])):
        for sym, v in w.items():
            again[ASSET.get(_base(sym)[0], "Other")] += v
        for sym, v in more[d].items():
            if sym not in w:
                once[ASSET.get(_base(sym)[0], "Other")] += v
    t0, t1 = _midnight(days[0]), _midnight(days[-1]) + DAY
    candles = {s: data.kora(s, t0) for s in {s for d in days for s in rows["kora"][d.isoformat()]["markets_usd"]}}
    price: dict[str, dict[int, float]] = {}
    for sym, c in candles.items():
        base, quote = _base(sym)
        if quote == "USDCX":
            price[base] = {t: p for t, (_, p) in c.items()}
    for sym, c in candles.items():
        base, quote = _base(sym)
        for t, (v, p) in c.items():
            if t0 <= t < t1:
                q = 1.0 if quote == "USDCX" else _at(price.get(quote) or {}, t)
                again[ASSET.get(base, "Other")] += v * p * q
    for asset in set(out) | set(again):
        agree(f"{asset}, {span(days[0], days[-1])}", out[asset] - once[asset], again[asset], 0.03, 60_000)
    return out


def _at(series: dict[int, float], t: int) -> float:
    """The series' value at ``t``, else the nearest one before or after."""
    if not series:
        raise NotReady("no price for one of Kora's quote tokens")
    return series[t] if t in series else series[min(series, key=lambda x: abs(x - t))]


def _ordinary(data: Data, days: list[date]) -> bool:
    """No day on either venue under half its usual one; with such a day the change from one week to the next
    is a story of that day, not of the week."""
    for v in data.doc("volume", fresh=30 * HOUR)["venues"]:
        if v["slug"] in TRADED_ON:
            usual = statistics.median(float(d["usd"]) for d in v["days"] if d.get("usd"))
            on = {d["day"]: float(d["usd"] or 0) for d in v["days"]}
            if any(on.get(d.isoformat(), 0) < usual / 2 for d in days):
                return False
    return True


def _grouped(v: Counter) -> dict[str, float]:
    out = {k: x for k, x in v.items() if k not in ("Gold", "Silver")}
    out[METALS] = v["Gold"] + v["Silver"]
    return out


def _held(data: Data) -> None:
    """The self-check's word on the week (selfcheck.held): an open finding on the weekly card holds these too."""
    if data.state is None:
        return
    import selfcheck
    if why := selfcheck.held(data.state, "weekly", data.doc("weekly", fresh=None)):
        raise Odd(f"the week's figures are not confirmed: {why}")


def week(data: Data, last: Last, **_) -> Story:
    """The week by asset, drawn to scale. Headlines in order: the largest shift of share (2 points or
    more), the metals' share, the change of the total, Bitcoin's share."""
    _held(data)
    days = last_week(data.now.date())
    v, before = by_asset(data, days), by_asset(data, [d - timedelta(days=7) for d in days])
    total, was = sum(v.values()), sum(before.values())
    g, g0 = _grouped(v), _grouped(before)
    share, share0 = {k: x / total for k, x in g.items()}, {k: x / was for k, x in g0.items()}
    when = span(days[0], days[-1])
    plain = _ordinary(data, days) and _ordinary(data, [d - timedelta(days=7) for d in days])
    change = total / was - 1 if plain else 0.0
    tail = f"{usd(total, 0)} on Temple and Kora, {when}"
    tail += f", {abs(change):.0%} {'more' if change > 0 else 'less'} than the week before." if abs(change) >= 0.05 else ", drawn to scale."
    lines = []
    moved = max((k for k in share if k != "Other"), key=lambda k: abs(share[k] - share0.get(k, 0)))
    if plain and abs(d := share[moved] - share0.get(moved, 0)) >= 0.02:
        lines.append(Line(f"shift:{moved}", share[moved], 0.01,
                          f"{moved} {'rose' if d > 0 else 'fell'} to {share[moved]:.0%} of order book trading on Canton",
                          f"{moved} made {share[moved]:.0%} of order book trading on Canton last week, "
                          f"{share0.get(moved, 0):.0%} the week before.\n\n{tail}", relative=False))
    lines.append(Line("metals", share[METALS], 0.01, f"{METALS} made {share[METALS]:.0%} of order book trading on Canton",
                      f"{METALS} made {share[METALS]:.0%} of order book trading on Canton last week.\n\n{tail}", relative=False))
    if abs(change) >= 0.1:
        word = "rose" if change > 0 else "fell"
        lines.append(Line("total", total, 0.05, f"Order book trading on Canton {word} {abs(change):.0%} to {usd(total, 0)}",
                          f"Order book trading on Canton {word} {abs(change):.0%} last week.\n\n{tail}"))
    lines.append(Line("bitcoin", share["Bitcoin"], 0.01, f"Bitcoin made {share['Bitcoin']:.0%} of order book trading on Canton",
                      f"Bitcoin made {share['Bitcoin']:.0%} of order book trading on Canton last week.\n\n{tail}", relative=False))
    x = choose(lines, "week", "", last)
    tiles = [("CC" if k == "Canton Coin" else k, ICON.get(k, ""), a) for k, a in v.most_common() if a / total >= 0.03]
    return checked(Story("week", x.title, f"{usd(total, 0)} on Temple and Kora, {when}, drawn to scale",
                         "Source: Temple and Kora daily records", x.text, {"tiles": tiles, "total": total},
                         x.key, x.value, series="Week by asset"))


def _weekend(today: date) -> list[date]:
    sunday = today - timedelta(days=today.weekday() + 1)
    return [sunday - timedelta(days=1), sunday]


def question(data: Data, last: Last, **_) -> Story:
    """A poll on the weekend's volume: four assets, the two that always lead left out, in alphabetical order."""
    _held(data)
    days = _weekend(data.now.date())
    v = by_asset(data, days)
    ranked = [(k, x) for k, x in v.most_common() if k != "Other"]
    four = ranked[2:6]
    if len(four) < 4 or four[-1][1] < 100_000:
        raise Odd("fewer than four assets to ask about")
    if four[0][1] < four[1][1] * 1.02:
        raise Odd(f"{four[0][0]} and {four[1][0]} are within 2% of each other: no clear answer")
    names = sorted(k for k, _ in four)
    return checked(Story("question", "", "", "", "Which traded most on Temple and Kora last weekend?", {}, "weekend",
                         float(_midnight(days[0])), series="Question of the week", poll=names,
                         note={"options": names, "weekend": days[0].isoformat()}))


def answer(data: Data, last: Last, asked: dict | None = None, **_) -> Story:
    """The poll's answer, only for a question that went out."""
    _held(data)
    if not asked:
        raise Odd("no question went out this week, so there is nothing to answer")
    sat = date.fromisoformat(asked["weekend"])
    v = by_asset(data, [sat, sat + timedelta(days=1)])
    rows = sorted(((k, ICON[k], v[k]) for k in asked["options"]), key=lambda r: -r[2])
    (a, _, x), (b, _, y) = rows[0], rows[1]
    if x < y * 1.005:
        raise Odd(f"{a} and {b} came out even")
    return checked(Story("answer", f"{a} traded more than {low(b)} on Canton last weekend",
                         f"Volume on Temple and Kora, Saturday {sat.day} and Sunday {(sat + timedelta(days=1)).day} "
                         f"{sat + timedelta(days=1):%B}", "Source: Temple and Kora daily records",
                         f"{a}.\n\n{usd(x, 2)} of it traded on Temple and Kora last weekend, against {usd(y, 2)} of {low(b)}.",
                         {"rows": rows}, "weekend", float(_midnight(sat)), series="Question of the week"))


# === market hours ============================================================

# the standard contracts, which stop from Friday 17:00 to Sunday 18:00 New York time (cmegroup.com, read 14
# Dec 2026; the small 1 oz and 100 oz contracts trade around the clock, so the size is always named)
COMEX = {"EXAU": ("Gold", "eXAU", "100 oz"), "EXAG": ("Silver", "eXAG", "5,000 oz")}


@lru_cache(maxsize=8)
def _odd_fridays(year: int) -> set[date]:
    """Fridays COMEX does not close at its usual hour: holidays, and the short day after Thanksgiving."""
    a, b, c = year % 19, year // 100, year % 100          # Gregorian Easter (Meeus)
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    nov = date(year, 11, 1)
    thanksgiving = nov + timedelta(days=(3 - nov.weekday()) % 7 + 21)
    fixed = {date(year, *x) for x in ((1, 1), (6, 19), (7, 3), (7, 4), (7, 5), (12, 24), (12, 25), (12, 26), (12, 31))}
    return fixed | {date(year, month, day + 1) - timedelta(days=2), thanksgiving + timedelta(days=1)}


def hours(data: Data, last: Last, used=lambda s: 0, subject: str | None = None, **_) -> Story:
    """What a metal traded on Temple while its COMEX contract was shut, hour by hour. The sum of the 49 hourly
    windows is checked against the same time asked for in windows of up to a day. Both are Temple's settled
    volume, which leaves out a market in another token than a dollar: with one such trade of the metal's in
    these hours there is no card."""
    today = data.now.date()
    friday = today - timedelta(days=(today.weekday() - 4) % 7 or 7)
    if friday > today - timedelta(days=3):
        friday -= timedelta(days=7)
    if friday in _odd_fridays(friday.year):
        raise Nothing(f"COMEX kept holiday hours on {friday.day} {friday:%B}")
    at = lambda d, h: int(datetime(d.year, d.month, d.day, h, tzinfo=NEW_YORK).timestamp())
    shut, opens = at(friday, 17), at(friday + timedelta(days=2), 18)
    start, end = shut - 10 * HOUR, opens + 9 * HOUR
    if data.t < end + 600:
        raise NotReady("the hours after the reopening are not over")
    ts = list(range(start, end, HOUR))
    windows = data.temple_many([(t, t + HOUR) for t in ts])
    wide = [(a, min(a + DAY, opens)) for a in range(shut, opens, DAY)]
    coarse = data.temple_many(wide)
    inside = [shut <= t < opens for t in ts]
    why = None
    for key in [subject] if subject else rotate(list(COMEX), used):
        asset, sym, contract = COMEX[key]
        v = [w.get(f"{sym}/USDCx", 0.0) for w in windows]
        total = sum(x for x, i in zip(v, inside) if i)
        agree(f"{asset} while COMEX was closed", total, sum(w.get(f"{sym}/USDCx", 0.0) for w in coarse), 0.005)
        empty = sum(1 for x, i in zip(v, inside) if i and x <= 0)
        if empty > 2 or total < 250_000:
            raise Odd(f"{asset}: {empty} hours of the break without a trade, {usd(total)} in all")
        for other in sorted(data.quoted_otherwise()):
            if _base(other)[0] == key and data.traded(other, start, end):
                raise Odd(f"{asset}: {other} traded in these hours too and is not in the hourly figures")
        n, before = sum(inside), statistics.mean(v[:10])
        name = low(asset)
        lines = [Line("break", total, 0.05, f"{asset} kept trading on Canton while COMEX was closed",
                      f"COMEX's {contract} {name} contract closes on Friday at 5 pm in New York and opens again on Sunday at 6."
                      f"\n\nIn those {n} hours, {usd(total, 2)} of {name} traded on Temple, on Canton.")]
        try:
            x = choose(lines, "hours", key, last)
        except Repeat as exc:
            why = exc
            continue
        src = span(datetime.fromtimestamp(start, UTC).date(), datetime.fromtimestamp(end, UTC).date(), "%b")
        return checked(Story("hours", x.title, f"{asset} ({sym}) traded on Temple each hour, New York time",
                             f"Source: Temple settled volume, {src} {friday.year}", x.text,
                             {"usd": v, "inside": inside, "before": before, "contract": contract, "ticks": _ny_days(ts)},
                             x.key, x.value, subject=key, series="Market hours"))
    raise why


def _ny_days(ts: list[int]) -> list[dict]:
    """The New York midnights among the hours ``ts`` and the day names between them."""
    local = [datetime.fromtimestamp(t, NEW_YORK) for t in ts]
    cuts = [i for i, x in enumerate(local) if x.hour == 0]
    out = []
    for a, b in zip([0, *cuts], [*cuts, len(ts)]):
        out.append({"at": a if a in cuts else None, "mid": (a + b) / 2,
                    "name": f"{local[a]:%A}" if b - a >= 20 else f"{local[a]:%a}" if b - a >= 10 else ""})
    return out


# === the market now: cost, depth, the order book =================================

def _walk(levels: list, want: float, buying: bool) -> float | None:
    """What a market order gets from a book's levels: the quote for selling ``want`` of the token, or the
    tokens for spending ``want`` of the quote; None when the book ends first."""
    got = 0.0
    for p, q in levels:
        p, q = float(p), float(q)
        size = p * q if buying else q
        take = min(size, want)
        got += take / p if buying else take * p
        want -= take
        if want <= 1e-12:
            return got
    return None


def _dollar_books(pools: dict, key: str) -> dict[str, dict]:
    """Each venue's order book for a token against a dollar: USDCx, USDC where it counts as USDCx (Temple's), or
    a dollar token the venue trades for USDCx on another book of its own (Kora's trUSD), which comes along as
    ``on``: a trade for USDCx is then an order on each."""
    every = pools.get("books") or {}

    def usdcx(k: str) -> dict[str, dict]:
        return {b["venue"]: b for b in (every.get(k) or {}).values()
                if "USDCX" in (b.get("quote"), b.get("counts_as")) and b.get("bids") and b.get("asks")}
    out = usdcx(key)
    for b in (every.get(key) or {}).values():
        if b.get("quote") in OWN_DOLLARS and b["venue"] not in out and b.get("bids") and b.get("asks"):
            if on := usdcx(b["quote"]).get(b["venue"]):
                out[b["venue"]] = {**b, "on": on}
    return out


def _sold(b: dict, qty: float) -> float | None:
    """Dollars a sale of ``qty`` brings on a book, its fee off, through its second book where it has one; None
    when a book ends first."""
    got = _walk(b["bids"], qty, False)
    if got is None:
        return None
    got *= 1 - float(b["fee"])
    return _sold(b["on"], got) if b.get("on") else got * float(b["quote_usd"])


def _bought(b: dict, usd_in: float) -> float | None:
    """The tokens ``usd_in`` dollars buy, as ``_sold``."""
    pay = _bought(b["on"], usd_in) if b.get("on") else usd_in / float(b["quote_usd"])
    got = None if pay is None else _walk(b["asks"], pay, True)
    return None if got is None else got * (1 - float(b["fee"]))


QUOTED = {"USDC": "USDC", "TRUSD": "trUSD", "SBC": "SBC"}  # how a card writes what a book is quoted in, else USDCx
SIZES = (1_000, 10_000, 50_000, 100_000, 250_000, 500_000)
# what a trade is priced on: token key -> its row in execution.json
COST = {"CC": "USDCX", "CBTC": "CBTC:USD", "EXAU": "EXAU:USD", "CSOL": "CSOL:USD", "EXAG": "EXAG:USD"}


def _prices(data: Data) -> dict[str, float | None]:
    """The published price of every token, Canton Coin among them."""
    return {x["key"]: x.get("price_usd") for x in data.doc("exit")["tokens"]}


def _left(doc: dict, *keys: str) -> str:
    """What this file's prices leave out for these tokens, in a few words, or "": the venues not read and the
    single books (``not_read``, gaps.py). It goes on the card and in the post (F, 29 Dec 2026): a sum of the
    venues we read is not a sum of Canton."""
    want, out = {k.upper() for k in keys} | {"CC"}, []
    for x in gaps.touching(gaps.of(doc.get("not_read"), "prices"), *keys):
        if x["missing"] in ("fees", "route"):  # priced, at its last good fee, or from its venue's other route
            continue
        if x["missing"] in ("levels", "list"):
            out.append(f"part of {x['name']}")
        elif x["missing"] in ("markets", *gaps.ONE_MARKET):  # "Kora's gold and Bitcoin books"
            bases = dict.fromkeys(b for b in sorted(gaps.bears_on(x)) if b in want)
            names = list(dict.fromkeys(low(ASSET.get(b, b)) for b in bases))
            # why, where the venue's own answer says it: halted, or nobody bids or offers (31 Dec 2026)
            why = {gaps.state_words((x.get("states") or {}).get(sym)) for sym in x.get("markets") or () if gaps.base(sym) in want}
            why = "" if not why or "" in why else f" ({why.pop() if len(why) == 1 else 'halted or empty'})"
            why = f" ({gaps.LEFT_OUT[x['missing']]})" if x["missing"] in gaps.LEFT_OUT else why  # read, and not used for what it said
            out.append(f"{x['name']}'s {gaps.listed(names, 3)} {'pool' if x['missing'].startswith('pools') else 'book'}{'' if len(names) == 1 else 's'}{why}")
        elif x["venue"]:
            out.append(f"{x['name']} (halted)" if x.get("halted") else x["name"])
    return gaps.listed(out) if out else ""


def _not_in(lead: str, left: str) -> str:
    """The post's own sentence on it: "not read" is said of what we could not read, not of a venue that has
    halted its markets (Kora, 30 Dec 2026) or of a book with a side empty."""
    return f"\n\n{lead}: {left}." if "(" in left else f"\n\n{lead}, because we could not read them: {left}."


def _when(t: int) -> str:
    x = datetime.fromtimestamp(t, UTC)
    return f"{x.day} {x:%b %Y, %H:%M} UTC"


def cost(data: Data, last: Last, used=lambda s: 0, subject: str | None = None, **_) -> Story:
    """What selling and buying cost by order size, the best venue at each (execution.json), the next token in
    turn. Each size is priced again here by walking that venue's own book (pools.json), read in the same tick,
    and the headline's cost must be within half and double its middle value over the last day."""
    ex, pools = data.doc("execution"), data.doc("pools")
    if ex["t"] != pools["t"]:
        raise NotReady("the prices and the order books are of different ticks")
    prices = _prices(data)
    pairs = {p["key"]: p for p in ex.get("pairs") or []}
    told: list[str] = []
    for key in [subject] if subject else rotate(list(COST), used):
        try:
            return _cost(data, key, pairs.get(COST[key]), _dollar_books(pools, key), prices.get(key), ex, last)
        except Hold as exc:
            told.append(f"{ASSET[key]}: {exc}")
    raise Odd("no token to price. " + "; ".join(told))


def _cost(data: Data, key: str, pair: dict | None, books: dict, price: float | None, ex: dict, last: Last) -> Story:
    if not pair or not price:
        raise NotReady("no price this tick")
    asset, rows = ASSET[key], {(r["side"], r["size_usd"]): r for r in pair["rows"]}
    sizes, bps, venues = [], {"sell": [], "buy": []}, set()
    for size in SIZES:
        got = {}
        for side in bps:
            r = rows.get((side, size)) or {}
            v = r.get("best_net")
            if not v or r["cost_bps"].get(v) is None:
                break
            got[side] = (v, float(r["cost_bps"][v]) + float((r.get("fee_usd") or {}).get(v) or 0) / size * 1e4)
        if len(got) < 2 or max(x for _, x in got.values()) > 100:
            break  # no venue fills this size whole, or only at over 1%
        if min(x for _, x in got.values()) <= 0:
            if sizes:
                raise Odd(f"{usd(size)} shows no cost against the middle price")
            continue  # the best venue's price is better than the middle one: nothing to draw at this size
        for side, (v, x) in got.items():
            b = books.get(v)
            if b is None:
                raise Odd(f"the best price at {usd(size)} is not on an order book")
            # against the pair's own middle price: CC's is in USDCx, a token's in dollars
            mid = pair["market_mid"] * b["quote_usd"] if pair["kind"] == "cc" else price
            out = _sold(b, size / mid) if side == "sell" else _bought(b, size)
            if out is None:
                raise Odd(f"{VENUE.get(v, v)}'s book does not hold {usd(size)}")
            back = out if side == "sell" else out * mid
            agree(f"{side}ing {usd(size)}, hundredths of a percent", x, (1 - back / size) * 1e4, 0.03, 0.3)
            bps[side].append(x)
            venues.add(v)
        sizes.append(size)
    if len(sizes) < 4:
        raise Odd(f"whole fills only up to {usd(sizes[-1]) if sizes else 'nothing'}")
    at = sizes.index(100_000)
    past = [_sale_cost(_dollar_books(r, key), p, 100_000) for r in data.archive() if (p := _then(r, key))]
    if past and not 0.5 <= bps["sell"][at] * 10 / max(usual := statistics.median(past), 0.01) <= 2:
        was = f"${usual:,.0f}" if usual < 100_000 else "more than the books held"
        raise Odd(f"selling {usd(100_000)} costs ${bps['sell'][at] * 10:,.0f} now, {was} in the middle of the last day")
    c, most = bps["sell"][at] * 10, bps["sell"][-1] * sizes[-1] / 1e4
    text = f"Selling $100,000 of {low(asset)} costs about ${c:,.0f}: spread, price impact and fee together."
    if sizes[-1] > 100_000:
        text += f"\n\nAt ${sizes[-1]:,} it is ${most:,.0f}."
    if left := _left(ex, key):
        text += _not_in("Not compared", left)
    x = choose([Line("sell100k", c, 0.05, f"Selling $100,000 of {low(asset)} costs about ${c:,.0f}", text)], "cost", key, last)
    best = f"{VENUE.get(v := venues.pop(), v)}, the best price at every size" if len(venues) == 1 else "The best venue at each size"
    return checked(Story("cost", x.title, "Spread, price impact and fee against the middle price, by order size",
                         f"{f'Not compared: {left}.{chr(10)}' if left else ''}{best}, {_when(ex['t'])}", x.text, {"sizes": sizes, **bps}, x.key, x.value, subject=key,
                         series="Cost of a trade"))


def _sale_cost(books: dict, price: float, size: float) -> float:
    """Dollars lost against ``price`` selling ``size`` on the best of the books; infinity when none holds it."""
    got = [out for b in books.values() if (out := _sold(b, size / price)) is not None]
    return size - max(got) if got else math.inf


def _sells_within(b: dict, price: float, limit: float = 0.01) -> float:
    """The largest sale, in dollars at ``price``, a book takes at an average cost of ``limit`` or less."""
    if b.get("on"):  # through two books: halved down to the largest size that still brings enough
        def holds(q: float) -> bool:
            return (got := _sold(b, q)) is not None and got >= (1 - limit) * price * q
        lo, hi = 0.0, sum(float(q) for _, q in b["bids"])
        for _ in range(40):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if holds(mid) else (lo, mid)
        return lo * price
    unit = (1 - float(b["fee"])) * float(b.get("quote_usd") or 1)
    qty = got = 0.0
    for p, q in b["bids"]:
        p, q = float(p) * unit, float(q)
        if (got + p * q) >= (1 - limit) * price * (qty + q):
            qty, got = qty + q, got + p * q
            continue
        room = got - (1 - limit) * price * qty        # what the earlier levels leave to give away
        short = (1 - limit) * price - p
        return (qty + (room / short if room > 0 and short > 0 else 0)) * price
    return qty * price


def depth(data: Data, last: Last, **_) -> Story:
    """The five tokens that sell the most at a cost of 1% or less, the venues we read together (exit.json). Each
    order book's part is worked out again from its own levels, and the figure must be near its usual size
    over the last day (the archive): a book that has just emptied or filled is not the story."""
    ex, pools = data.doc("exit"), data.doc("pools")
    if ex["t"] != pools["t"]:
        raise NotReady("the exit table and the order books are of different ticks")
    rows = []
    for x in ex["tokens"]:
        if x["key"] in STABLES or x["key"] not in ASSET:
            continue
        cap = x["capacity_usd"]["1pct"]
        rows.append((ASSET[x["key"]], x["key"], float(cap["all_venues"]), cap["by_venue"], float(x["price_usd"])))
    rows = sorted(rows, key=lambda r: -r[2])
    seen: set[str] = set()
    top = [r for r in rows if not (r[0] in seen or seen.add(r[0]))][:5]
    if len(top) < 5 or top[-1][2] < 10_000:
        raise Odd("fewer than five tokens with $10K to sell within 1%")
    past = data.archive()
    for name, key, v, by_venue, price in top:
        books = _dollar_books(pools, key)
        for venue, b in books.items():
            agree(f"{name} on {VENUE.get(venue, venue)}", float(by_venue.get(venue) or 0), _sells_within(b, price), 0.03, 3_000)
        if sum(float(by_venue.get(s) or 0) for s in books) < 0.8 * v:
            raise Odd(f"{name}: most of it is not on an order book we can check")
        _usual(f"{name} within 1%", sum(_sells_within(b, price) for b in books.values()),
               [sum(_sells_within(b, p) for b in _dollar_books(r, key).values()) for r in past if (p := _then(r, key))])
    table = "\n".join(f"{n} {usd(v)}" for n, _, v, *_ in top)
    if left := _left(ex, *(r[1] for r in top)):
        table += _not_in("Not counted", left)
    lines = [Line(key, v, 0.05, f"{usd(v)} of {low(name)} can be sold at a cost of 1% or less",
                  f"How much sells on Canton at a cost of 1% or less:\n\n{table}") for name, key, v, *_ in top[:3]]
    x = choose(lines, "depth", "", last)
    return checked(Story("depth", x.title, "Price impact and fees, one route at each venue we read. Five deepest tokens",
                         f"{f'Not counted: {left}.{chr(10)}' if left else ''}Stablecoins left out. Read {_when(ex['t'])}", x.text, {"rows": [r[:3] for r in top]},
                         x.key, x.value, series="Market depth"))


def _then(r: dict, key: str) -> float | None:
    """A token's price in an archived reading."""
    return r.get("cc_usd") if key == "CC" else (r["tokens"].get(key) or [None, None])[1]


def _usual(what: str, v: float, past: list[float], wide: float = 0.4) -> None:
    if past and abs(v / (statistics.median(past) or 1e-9) - 1) > wide:
        raise Odd(f"{what} is {usd(v)} now, {usd(statistics.median(past))} in the middle of the last day")


def _cumulative(levels: list, mid: float, unit: float, steps: int = 200, reach: float = 0.01) -> list[float]:
    """Dollars resting within each of ``steps`` even distances from the middle price out to ``reach``."""
    out = [0.0] * (steps + 1)
    for p, q in levels:
        gap = abs(float(p) / mid - 1)
        i = max(0, math.ceil(gap / reach * steps - 1e-9))
        if i <= steps:
            out[i] += float(p) * float(q) * unit
    for i in range(1, steps + 1):
        out[i] += out[i - 1]
    return out


BOOKS = ["CBTC", "CC", "EXAU", "CSOL", "EXAG"]
BOOK_MIN = 150_000


def _book_sides(pools: dict, key: str) -> tuple[list[float], list[float], dict[str, dict], list[float]]:
    books = _dollar_books(pools, key)
    bids, asks, mids = [0.0] * 201, [0.0] * 201, []
    for b in books.values():
        mid, unit = (float(b["bids"][0][0]) + float(b["asks"][0][0])) / 2, float(b.get("quote_usd") or 1)
        mids.append(mid * unit)
        bids = [x + y for x, y in zip(bids, _cumulative(b["bids"], mid, unit))]
        asks = [x + y for x, y in zip(asks, _cumulative(b["asks"], mid, unit))]
    return bids, asks, books, mids


def book(data: Data, last: Last, used=lambda s: 0, subject: str | None = None, **_) -> Story:
    """The orders resting within 1% of the middle price, every venue's dollar book added up, the next token in
    turn. Counted again level by level, each venue's middle price held against the token's published one,
    and the size against the last day's."""
    pools, prices = data.doc("pools"), _prices(data)
    past, told = data.archive(), []
    for key in [subject] if subject else rotate(BOOKS, used):
        asset = ASSET[key]
        try:
            bids, asks, books, mids = _book_sides(pools, key)
            if not books or bids[-1] + asks[-1] < BOOK_MIN:
                raise Odd(f"{usd(bids[-1] + asks[-1])} of orders, too few to draw")
            for v, m in zip(books, mids):
                agree(f"the middle price on {VENUE.get(v, v)}", m, float(prices.get(key) or 0), 0.01)
            total, again = bids[-1] + asks[-1], 0.0
            for b in books.values():
                mid = (float(b["bids"][0][0]) + float(b["asks"][0][0])) / 2
                again += sum(float(p) * float(q) for p, q in [*b["bids"], *b["asks"]] if 0.99 <= float(p) / mid <= 1.01 + 1e-12) * float(b["quote_usd"])
            agree(f"{asset} orders", total, again, 0.001)
            _usual(f"{asset} orders within 1%", total, [sum(x[-1] for x in _book_sides(r, key)[:2]) for r in past if r["books"].get(key)])
            n = len(books)
            on = f"{('one', 'two', 'three', 'four', 'five')[n - 1]} Canton venue{'s' if n > 1 else ''}"
            x = choose([Line("orders", total, 0.05, f"{usd(total)} of {low(asset)} orders wait within 1% of the price",
                             f"{asset} orders on {on}, within 1% of the price: {usd(bids[-1])} to buy, {usd(asks[-1])} to sell.")],
                       "book", key, last)
        except Hold as exc:
            told.append(f"{asset}: {exc}")
            continue
        sym = next(iter(books.values()))["symbol"] if n == 1 else next((b["symbol"] for v, b in books.items() if v == "temple"), None)
        token = (sym or key).replace("/", "-").partition("-")[0]
        paid = gaps.listed(sorted({QUOTED.get(b["quote"], "USDCx") for b in books.values()}, reverse=True))
        if left := _left(pools, key):
            x.text += _not_in("Not counted", left)
        return checked(Story("book", x.title, f"{token} for {paid} on {on.replace(' Canton', '')}, by distance from the middle price",
                             f"{f'Not counted: {left}.{chr(10)}' if left else ''}"
                             f"{', '.join(sorted(VENUE.get(v, v) for v in books))}, {_when(pools['t'])}", x.text,
                             {"bids": bids, "asks": asks, "near": bids[20] + asks[20]}, x.key, x.value, subject=key,
                             series="Order book"))
    raise Odd("no order book to draw. " + "; ".join(told))


# === the price against the world ================================================

def _premiums(data: Data, key: str, t0: int, t1: int, spot: bool = False) -> list[tuple[int, float, float]]:
    """(time, dollars on Canton, gap to the outside price) of every reading in the window that has both."""
    h = data.doc("history")
    usd_, gap = (h.get("usd") or {}).get(key) or [], (h.get("premium") or {}).get(key) or []
    return [(t, float(p), float(g)) for t, p, g in zip(h["t"], usd_, gap)
            if t0 <= t < t1 and p and g is not None and (not spot or metals_open(t))]


def _hourly(rows: list[tuple[int, float]], t0: int, n: int) -> list[float | None]:
    o: dict[int, list[float]] = defaultdict(list)
    for t, v in rows:
        o[(t - t0) // HOUR].append(v)
    return [statistics.median(o[j]) if o.get(j) else None for j in range(n)]


def _against_coinbase(data: Data, what: str, product: str, rows: list[tuple[int, float, float]], within: float) -> None:
    """Our gap's middle value against the one Coinbase's own hourly prices give: another outside source."""
    cb = data.coinbase(product, rows[0][0] // HOUR * HOUR, rows[-1][0])
    ours: dict[int, list[float]] = defaultdict(list)
    for t, p, _ in rows:
        ours[t // HOUR * HOUR].append(p)
    gaps = [statistics.median(v) / cb[t] - 1 for t, v in ours.items() if cb.get(t)]
    if len(gaps) < 0.8 * len(ours):
        raise NotReady(f"Coinbase has {len(gaps)} of {len(ours)} hours of {product}")
    agree(f"{what}'s gap", statistics.median(g for *_, g in rows), statistics.median(gaps), 0, within)


def _p95(gaps: list[float]) -> float:
    v = sorted(map(abs, gaps))
    return v[max(0, int(0.95 * len(v)) - 1)]


SPOT = {"EXAU": ("Gold", "eXAU", "PAXG-USD", 0.015), "EXAG": ("Silver", "eXAG", None, 0)}


def world_metal(data: Data, last: Last, used=lambda s: 0, subject: str | None = None, **_) -> Story:
    """A metal's price on Canton and its spot price over the last whole week, the two drawn by turns. The gap
    counts only while the spot market trades. Second looks: the Canton price against the mid of Temple's own
    book in the archive, and gold's spot against a gold token on Coinbase, a coarse test that the index lives."""
    days = last_week(data.now.date())
    t0, t1 = _midnight(days[0]), _midnight(days[-1]) + DAY
    rows = {k: _premiums(data, k, t0, t1, spot=True) for k in SPOT}
    due = sum(1 for t in range(t0, t1, 300) if metals_open(t))
    for k, r in rows.items():
        if len(r) < COVER * due:
            raise NotReady(f"{SPOT[k][0]}: {len(r)} of {due} readings of the week")
    cb = data.coinbase("PAXG-USD", t0, t1)
    spot_mid = statistics.median(p / (1 + g) for _, p, g in rows["EXAU"])
    agree("gold's spot price", spot_mid, statistics.median(cb.values()) if cb else 0, 0.02)
    gaps = {k: [g for *_, g in r] for k, r in rows.items()}
    when, why = span(days[0], days[-1]), None
    for key in [subject] if subject else rotate(list(SPOT), used):
        name, sym, _, _ = SPOT[key]
        other = next(k for k in SPOT if k != key)
        med, p95 = statistics.median(map(abs, gaps[key])), _p95(gaps[key])
        if p95 > 0.01:
            raise Odd(f"{name} sat {p95:.2%} or more from spot in one reading of twenty: look before it is said")
        _canton_price(data, key, f"{sym}/USDCx", rows[key])
        h = data.doc("history")
        pts = [(t, float(p) if p else None, float(p) / (1 + g) if p and g is not None and metals_open(t) else None)
               for t, p, g in zip(h["t"], h["usd"][key], h["premium"][key]) if t0 <= t < t1]
        prices = [p for _, p, _ in pts if p]
        move, held = max(prices) - min(prices), math.ceil(p95 * 1000 - 1e-9) / 10
        tail = f"Spot closed for the weekend. {name} on Canton kept trading."
        sign = f"${move:,.0f}" if move >= 10 else f"${move:,.2f}"
        lines = [Line("held", held, 0.05, f"{name} on Canton held within {held:.1f}% of the spot price",
                      f"{name} on Canton against {low(name)} spot, {when}: the median gap was {med:.2%}. For {low(SPOT[other][0])}, "
                      f"{statistics.median(map(abs, gaps[other])):.2%}.\n\n{tail}", relative=False),
                 Line("range", move, 0.1, f"{name} moved {sign} in a week, and Canton moved with it",
                      f"{name} moved {sign} an ounce between its low and its high, {when}. On Canton it stayed a median "
                      f"{med:.2%} from spot.\n\n{tail}")]
        try:
            x = choose(lines, "world_metal", key, last)
        except Repeat as exc:
            why = exc
            continue
        shut = [t for t in range(t0, t1, 300) if not metals_open(t)]
        closed = [(a, b) for a, b in _runs(shut, 300) if b - a > 6 * HOUR]
        return checked(Story("world_metal", x.title, f"Price of an ounce, {when}. 95% of readings are within {held:.1f}%",
                             "Temple, Kora, Rocky and pools. Spot: Ekiden index", x.text,
                             {"points": pts, "start": t0, "end": t1, "closed": closed, "days": [f"{d:%a}" for d in days],
                              "name": f"{name} on Canton ({sym})", "spot_name": f"{name} spot",
                              "stats": [(f"{med:.2%}", f"median gap, {low(name)}"),
                                        (f"{statistics.median(map(abs, gaps[other])):.2%}", f"median gap, {low(SPOT[other][0])}"),
                                        (f"{len(gaps[key]):,}", "readings, spot open")]},
                             x.key, x.value, subject=key, series="Price against the world"))
    raise why


def _runs(ts: list[int], step: int) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for t in ts:
        if out and t - out[-1][1] <= 0:
            out[-1] = (out[-1][0], t + step)
        else:
            out.append((t, t + step))
    return out


def _canton_price(data: Data, key: str, symbol: str, rows: list[tuple[int, float, float]]) -> None:
    """Our published price against the middle of Temple's own book, an hour apart over the last day."""
    h = data.doc("history")
    ours = {t: float(p) for t, p in zip(h["t"], h["usd"][key]) if p}
    off = []
    for r in data.archive():
        b = next((x for n, x in (r["books"].get(key) or {}).items() if _dollar(n) == symbol), None)
        near = min(ours, key=lambda t: abs(t - r["t"]), default=None)
        if b and b["bids"] and b["asks"] and near is not None and abs(near - r["t"]) <= 600:
            off.append((float(b["bids"][0][0]) + float(b["asks"][0][0])) / 2 * float(b["quote_usd"]) / ours[near] - 1)
    if off:
        agree(f"{key} on Canton against Temple's book", statistics.median(off), 0.0, 0, 0.005)


LONG = {5: "five days", 6: "six days", 7: "a week"}
WORLD = (("Bitcoin", "CBTC", "BTC-USD"), ("Ether", "CETH", "ETH-USD"), ("HYPE", "CHYPE", "HYPE-USD"))


def world_crypto(data: Data, last: Last, **_) -> Story:
    """Three tokens' gap to the price outside Canton, hour by hour over up to seven whole days. The middle gap
    is worked out again from Coinbase's hourly prices."""
    end = _midnight(data.now.date())
    days = 7
    while days >= 5:  # a first day with holes is left off rather than drawn broken
        t0 = end - days * DAY
        rows = {k: _premiums(data, k, t0, end) for _, k, _ in WORLD}
        first = {k: sum(1 for t, *_ in r if t < t0 + DAY) for k, r in rows.items()}
        if min(first.values()) >= COVER * DAY / 300:
            break
        days -= 1
    else:
        raise NotReady("fewer than five whole days of readings")
    out = []
    for name, key, product in WORLD:
        r = rows[key]
        if len(r) < COVER * days * DAY / 300:
            raise NotReady(f"{name}: {len(r)} of {days * 288} readings")
        _against_coinbase(data, name, product, r, 0.0015)
        hourly = _hourly([(t, g) for t, _, g in r], t0, days * 24)
        out.append({"name": name, "key": key, "median": statistics.median(abs(g) for *_, g in r), "hours": hourly,
                    "range": max(p for _, p, _ in r) / min(p for _, p, _ in r) - 1})
    widest = max(abs(v) for r in out for v in r["hours"] if v is not None)
    if max(r["median"] for r in out) > 0.0025 or widest > 0.02:
        raise Odd(f"a gap up to {widest:.2%} from the world price: look before it is said")
    a, b = data.now.date() - timedelta(days=days), data.now.date() - timedelta(days=1)
    when, m = span(a, b), [f"{r['median']:.2%}" for r in out]
    btc = out[0]["range"]
    lines = [Line("gap", max(r["median"] for r in out), 0.0003, "Bitcoin, Ether and HYPE on Canton follow the world price",
                  f"Bitcoin, Ether and HYPE on Canton against their price outside it: a median gap of {m[0]}, {m[1]} and {m[2]}, {when}.",
                  relative=False),
             Line("range", btc, 0.01, f"Bitcoin moved {btc:.0%} in {LONG[days]}, and Canton moved with it",
                  f"Bitcoin moved {btc:.0%} between its low and its high, {when}. On Canton it stayed a median {m[0]} from the price "
                  f"outside.\n\nEther {m[1]}, HYPE {m[2]}.", relative=False)]
    x = choose(lines, "world_crypto", "", last)
    return checked(Story("world_crypto", x.title, f"Gap to the price outside Canton by hour, {when}",
                         "cBTC, cETH, CHYPE. Outside price: CoinGecko", x.text,
                         {"rows": out, "band": 0.0025 if widest <= 0.005 else 0.005 if widest <= 0.01 else 0.01,
                          "days": [f"{d:%a}" for d in _days(a, days)]}, x.key, x.value, series="Price against the world"))


# === months, and a token's first weeks =============================================

def mix(data: Data, last: Last, **_) -> Story:
    """Each asset's share of Temple's volume, month by month: the last two whole months and this one so far, or
    three whole months in a month's first week. Temple's settled volume, and the markets it leaves out as the
    daily record counts them (``Data.beyond``). The days volume.json holds are checked against the settled
    volume, the markets it holds on both sides."""
    _held(data)
    today = data.now.date()
    cur = today.replace(day=1)
    back = lambda d: (d - timedelta(days=1)).replace(day=1)
    partial = today.day > 7
    starts = [back(back(cur)), back(cur), cur] if partial else [back(back(back(cur))), back(back(cur)), back(cur)]
    stop = today if partial else cur
    days = _days(starts[0], (stop - starts[0]).days)
    more = data.beyond(days)
    got = dict(zip(days, data.temple_many([(_midnight(d), _midnight(d) + DAY) for d in days])))
    ledger = next((v for v in data.doc("volume", fresh=30 * HOUR)["venues"] if v["slug"] == "temple"), {"days": []})
    both = [(sum(got[d].values()), float(rec["usd"]) - sum(v for s, v in more[d].items() if s not in got[d]))
            for rec in ledger["days"] if (d := date.fromisoformat(rec["day"])) in got and rec.get("usd")]
    if len(both) < 7:
        raise NotReady("the volume ledger has under a week of these days")
    # one day may have been settled late, after the ledger read it; the rest must match to 1%
    agree("Temple's volume these months", sum(a for a, _ in both), sum(b for _, b in both), 0.01)
    if sum(1 for a, b in both if abs(a - b) > 0.01 * b) > max(1, len(both) // 20):
        raise Odd("Temple's volume differs from the ledger on several days")
    months: dict[date, Counter] = {s: Counter() for s in starts}
    for d, w in got.items():
        if not w:
            raise Odd(f"Temple shows no volume at all on {d.day} {d:%B}")
        for sym, v in {**more[d], **w}.items():  # a market both name counts once
            months[d.replace(day=1)][ASSET.get(_base(sym)[0], "Other")] += v
    shares = []
    for s in starts:
        g = _grouped(months[s])
        shares.append({k: v / sum(g.values()) for k, v in g.items()})
    a, z, since = shares[0], shares[-1], f"{starts[0]:%B}"
    first = f"the first {(stop - cur).days} days of {cur:%B}" if partial else f"{starts[-1]:%B}"
    fresh = [k for k in ("Solana", "HYPE", "Ether", "Canton Coin", METALS, "Bitcoin") if z.get(k, 0) >= 0.01 and a.get(k, 0) == 0]
    lines = []
    if fresh:
        names, part = " and ".join(fresh[:2]), sum(z[k] for k in fresh[:2])
        lines.append(Line("new:" + "+".join(fresh[:2]), part, 0.015, f"{names} went from zero to {part:.0%} of trading since {since}",
                          f"{names} made {part:.0%} of trading on Temple in {first}.\n\n"
                          f"{'Neither' if len(fresh) > 1 else 'It'} {'traded' if len(fresh) > 1 else 'did not trade'} there in {since}.",
                          relative=False))
    k = max((k for k in z if k != "Other" and a.get(k)), key=lambda k: abs(z[k] - a[k]))
    if abs(z[k] - a[k]) >= 0.03:
        lines.append(Line(f"shift:{k}", z[k], 0.015, f"{k} went from {a[k]:.0%} to {z[k]:.0%} of trading since {since}",
                          f"{k} made {z[k]:.0%} of trading on Temple in {first}, {a[k]:.0%} in {since}.", relative=False))
    if not lines:
        raise Nothing("no asset's share moved three points in three months")
    x = choose(lines, "mix", "", last)
    labels = [f"{s:%B}" for s in starts]
    if partial:
        labels[-1] = f"{cur:%B} 1 to {(stop - timedelta(days=1)).day}"
    return checked(Story("mix", x.title, "Share of each month on Temple, by asset", _source(any(more.values())), x.text,
                         {"months": list(zip(labels, shares))}, x.key, x.value, series="Month by month"))


ROUND_USD = (1e6, 5e6, 10e6, 25e6, 50e6, 100e6, 250e6)
AGES = (7, 14, 30, 60)
# what else is worth a third figure, as its issuer says it; and whom the post names
FACT = {"CHYPE": ("1 to 1", "redeemable for HYPE, says BitSafe")}
TAGS = {"CHYPE": "@BitSafe_Finance @temple_ny"}
LOOK_BACK = 70


def new(data: Data, last: Last, subject: str | None = None, **_) -> Story:
    """A token's first weeks on Temple, when one of them passed an age or a round sum in the last seven days:
    all its markets there, Temple's settled volume and the markets that leaves out as the daily record counts
    them (``Data.beyond``). The days volume.json holds are checked against the settled volume, the markets it
    holds on both sides. It names one team, so it is only ever drafted for the owner (xauto.py)."""
    _held(data)
    today = data.now.date()
    days = _days(today - timedelta(days=LOOK_BACK), LOOK_BACK)
    more = data.beyond(days)
    settled = dict(zip(days, data.temple_many([(_midnight(d), _midnight(d) + DAY) for d in days])))
    got = [{**more[d], **settled[d]} for d in days]  # a market both name counts once
    of = lambda w, base: {s: v for s, v in w.items() if s.partition("/")[0] == base}
    found = []
    for base in {s.partition("/")[0] for w in got for s in w}:
        col = [sum(of(w, base).values()) for w in got]
        at = next((i for i, v in enumerate(col) if v > 0), 0)
        if at == 0 or base.upper() in STABLES or (subject and base.upper() != subject):
            continue
        opening = of(got[at], base)
        sym = max(opening, key=opening.get)  # the market it opened with, the larger of two
        run = col[at:]
        cum = [sum(run[:i + 1]) for i in range(len(run))]
        then = cum[-8] if len(cum) > 7 else 0.0
        if subject or any(len(run) - 7 < a <= len(run) for a in AGES) or any(then < r <= cum[-1] for r in ROUND_USD):
            found.append((cum[-1], sym, base, days[at], run, cum))
    if not found:
        raise Nothing("no token passed a mark this week")
    total, sym, base, opened, run, cum = max(found)
    n = len(run)
    ledger = next((v for v in data.doc("volume", fresh=30 * HOUR)["venues"] if v["slug"] == "temple"), {"days": []})
    for rec in ledger["days"]:
        d = date.fromisoformat(rec["day"])
        if d < opened or d not in settled:
            continue
        there = {s: float(x) for s, x in of(rec.get("markets_usd") or {}, base).items() if s in settled[d] or not _otherwise(s)}
        if any(there.values()):
            agree(f"{base} on {rec['day']}", sum(of(settled[d], base).values()), sum(there.values()), 0.01, 100)
    if n < 5 or total < 500_000:
        raise Nothing(f"{base}: too early or too small to say")
    best = max(range(n), key=lambda i: run[i])
    top = opened + timedelta(days=best)
    whole = sum(sum(w.values()) for w in got[-n:])
    fact = FACT.get(base.upper())
    third = fact or (f"{total / whole:.0%}", "of all trading on Temple in that time")
    listed = any(m if fact is None else of(m, base) for m in list(more.values())[-n:])
    title = f"{base} traded {usd(total, 1)} in its first {n} days on Temple"
    x = choose([Line("total", total, 0.1, title, f"{usd(total, 1)} of {base} traded in its first {n} days on Temple."
                     f"\n\n{TAGS.get(base.upper(), '@temple_ny')}")], "new", base.upper(), last)
    step = max(1, round((n - 1) / 4))
    marks = [i for i in range(0, n, step) if n - 1 - i >= step * 0.7 or i == 0] + [n - 1]
    labels = [(i, f"{(opened + timedelta(days=i)).day}" + (f" {opened + timedelta(days=i):%b}" if i in (0, n - 1) else "")) for i in marks]
    return checked(Story("new", x.title, f"Cumulative volume since the {sym} book opened on {opened.day} {opened:%B}",
                         _source(listed), x.text,
                         {"cumulative": cum, "labels": labels,
                          "stats": [(usd(total / n, 2), "average day"), (usd(run[best], 2), f"busiest day, {top.day} {top:%B}"), third]},
                         x.key, x.value, subject=base.upper(), series="New on Canton"))


BUILD = {"week": week, "question": question, "answer": answer, "hours": hours, "cost": cost, "depth": depth, "book": book,
         "world_metal": world_metal, "world_crypto": world_crypto, "mix": mix, "new": new}


def icons(data: Data, cache: Path | None, fetch: Callable[[str], bytes]) -> dict[str, bytes]:
    """Every asset's own icon (tokens.json's image), kept in ``cache``; one that cannot be had is left out."""
    urls = {x["key"]: x.get("image") for x in data.doc("tokens", fresh=None)["tokens"]}
    urls["CC"] = data.doc("summary", fresh=None).get("cc_image") or urls.get("CC")
    out = {}
    for key in ICON.values():
        kept = cache / f"{key}.img" if cache else None
        if kept and kept.exists():
            out[key] = kept.read_bytes()
        elif urls.get(key):
            try:
                out[key] = fetch(urls[key])
            except Exception as exc:  # noqa: BLE001 - the card goes without it
                log.warning("no icon for %s: %s", key, type(exc).__name__)
                continue
            if kept:
                kept.parent.mkdir(parents=True, exist_ok=True)
                kept.write_bytes(out[key])
    return out
