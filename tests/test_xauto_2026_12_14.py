"""Offline tests for the X posts that make and send themselves (xauto.py, xfigures.py, xcards.py, xclient.py).

X is ``FakeX``: it keeps what it was sent, turns down a token it did not give out and takes a refresh token
once. The books, prices and gaps are one recorded tick of the open API (data/xauto_2026_12_14.json.gz); the
volumes are made up, the same trades told through every source a figure is checked against.
"""

from __future__ import annotations

import asyncio
import copy
import gzip
import io
import json
import logging
import multiprocessing
import re
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

HERE = Path(__file__).resolve().parent
VENUES = HERE.parent / "examples" / "canton_venues"
sys.path.insert(0, str(VENUES))

import collect  # noqa: E402
import crosscheck  # noqa: E402
import market_archive  # noqa: E402
import xauto  # noqa: E402
import xcards  # noqa: E402
import xclient  # noqa: E402
import xfigures as xf  # noqa: E402
from xpost import LINK, x_len  # noqa: E402

TICK = json.loads(gzip.decompress((HERE / "data" / "xauto_2026_12_14.json.gz").read_bytes()))
MADRID = ZoneInfo("Europe/Madrid")
T = TICK["t"]
NOW = datetime.fromtimestamp(T + 60, UTC)           # Monday 14 December 2026, 10:44 UTC


def NEVER(*_):
    return None


def at(day: str, clock: str) -> datetime:
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=MADRID).astimezone(UTC)


# === the world the figures are read from ======================================

TEMPLE_HOUR = {"CBTC/USDCx": 240_000, "eXAU/USDCx": 70_000, "eXAG/USDCx": 60_000, "CC/USDCx": 45_000, "BETH/USDCx": 55_000,
               "cSOL/USDCx": 43_000, "CHYPE/USDCx": 37_000}
OPENED = {"cSOL/USDCx": date(2026, 11, 25), "CHYPE/USDCx": date(2026, 12, 1), "cSOL/SBC": date(2026, 12, 3)}
# what Temple's settled volume leaves out: the markets in another token than a dollar (31 Dec 2026)
OTHER_HOUR = {"cSOL/SBC": 36_000, "CBTC/eXAU": 2_000}
KORA_HOUR = {"CBTC-USDCx": 50_000, "cETH-USDCx": 80_000, "eXAU-USDCx": 20_000, "CBTC-eXAU": 4_000}
PRICE = {"CBTC-USDCx": 85_000.0, "cETH-USDCx": 2_600.0, "eXAU-USDCx": 3_700.0, "CBTC-eXAU": 85_000 / 3_700}


def temple_hour(sym: str, t: int) -> float:
    d = datetime.fromtimestamp(t, UTC)
    if d.date() < OPENED.get(sym, date(2026, 1, 1)):
        return 0.0
    silver = 1.6 if sym.startswith("eXAG") and d.weekday() >= 5 else 1.0
    return (TEMPLE_HOUR | OTHER_HOUR)[sym] * silver * (0.9 + 0.2 * (d.hour in range(13, 20)))


class World:
    """Every outside address the figures ask, answered from the same made-up trades. ``others``: the markets in
    another token than a dollar that trade; Temple lists them all the same."""
    others: tuple[str, ...] = ()

    def __init__(self):
        self.docs = {k: copy.deepcopy(TICK[k]) for k in ("exit", "pools", "execution", "history")}
        self.docs |= {"tokens": {"t": T, "tokens": []}, "summary": {"t": T}, "weekly": {"t": T}, "volume": self._volume(), "days": self._days()}
        self.listed = [*TEMPLE_HOUR, *OTHER_HOUR, "eXAU/USDA"]
        self.temple_factor = self.kora_factor = self.coinbase_factor = 1.0
        self.asked: list[str] = []
        self.probes: list[str] = []

    @classmethod
    def _markets(cls, d: date) -> dict[str, float]:
        """A day of Temple's by market, as the daily record has it."""
        m = {s: sum(temple_hour(s, xf._midnight(d) + 3600 * h) for h in range(24)) for s in (*TEMPLE_HOUR, *cls.others)}
        return {s: v for s, v in m.items() if v}

    @classmethod
    def _days(cls) -> dict:
        """weekly/days.json: the days the ledger's month is made from, and those before it."""
        days = [date(2026, 12, 13) - timedelta(days=n) for n in range(120)]
        return {"temple": {str(xf._midnight(d)): {"usd": sum(cls._markets(d).values()), "markets": cls._markets(d)} for d in days}}

    @classmethod
    def _volume(cls) -> dict:
        rows = {"temple": [], "kora": []}
        for i in range(30):
            d = date(2026, 12, 13) - timedelta(days=29 - i)
            m = cls._markets(d)
            rows["temple"].append({"day": d.isoformat(), "usd": sum(m.values()), "markets_usd": m, "check": "agree"})
            k = {s: 24.0 * v for s, v in KORA_HOUR.items()}
            rows["kora"].append({"day": d.isoformat(), "usd": sum(k.values()), "markets_usd": k, "check": "agree"})
        return {"t": T, "venues": [{"slug": s, "days": v} for s, v in rows.items()]}

    def get(self, url: str, params: dict | None = None, **_):
        self.asked.append(url)
        if url.startswith(xf.API) or url == "https://cantonvenues.com/weekly/days.json":
            return self.docs[url.rsplit("/", 1)[1].removesuffix(".json")]
        if url == crosscheck.TEMPLE_LIST:
            return [dict(zip(("base_currency", "target_currency"), s.split("/"), strict=True), target_volume="0", last_price="1")
                    for s in self.listed]
        if url == crosscheck.TEMPLE_TAPE:
            assert params["settled_only"] == "true" and params["limit"] == 1, "a card asks for one trade, never for a day's"
            self.probes.append(params["ticker_id"])
            a, b = (int(datetime.fromisoformat(params[k]).timestamp()) for k in ("start_time", "end_time"))
            s = params["ticker_id"].replace("_", "/")
            at_ = [t for t in range(a // 3600 * 3600, b, 3600) if s in self.others and temple_hour(s, t)]
            return {"buy": [{"price": "1", "target_volume": "1", "trade_timestamp": str(at_[-1] * 1000 + 1)}], "has_more": True} if at_ else {"has_more": False}
        if url == xf.TEMPLE:
            a, b = (int(datetime.fromisoformat(params[k]).timestamp()) for k in ("start_time", "end_time"))
            assert b - a <= 86400, "Temple answers 400 over 24 hours"
            m = {s: self.temple_factor * sum(temple_hour(s, t) for t in range(a, b, 3600)) for s in TEMPLE_HOUR}
            return {"total_volume_usd": sum(m.values()), "markets": [{"symbol": s, "quote_volume": v} for s, v in m.items() if v]}
        if url.startswith(xf.KORA):
            s, t0 = url.removeprefix(xf.KORA), int(datetime.fromisoformat(params["startTime"]).timestamp())
            rate = PRICE["eXAU-USDCx"] if s.endswith("eXAU") else 1.0
            return {"candles": [{"openTime": datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "c": str(PRICE[s]),
                                 "v": str(self.kora_factor * KORA_HOUR[s] / PRICE[s] / rate)} for t in range(t0, T, 3600)]}
        if url.startswith(xf.COINBASE):
            key = {"BTC": "CBTC", "ETH": "CETH", "HYPE": "CHYPE", "PAXG": "EXAU"}[url.split("/")[-2].split("-")[0]]
            h, hours = self.docs["history"], {}
            for t, p, g in zip(h["t"], h["usd"][key], h["premium"][key]):
                if params["start"] <= t // 3600 * 3600 <= params["end"] and p and g is not None:
                    hours.setdefault(t // 3600 * 3600, []).append(p / (1 + g) * self.coinbase_factor)
            return [[t, min(v), max(v), v[0], v[-1], 1.0] for t, v in hours.items()]
        raise AssertionError(url)


class Quoted(World):
    """The same trades and, beside them, those of two markets that Temple's settled volume leaves out."""
    others = tuple(OTHER_HOUR)


@pytest.fixture(autouse=True)
def _no_real_days(monkeypatch):
    """What Temple really traded in October and November 2026 is not of this made-up world."""
    monkeypatch.setattr(xf, "EARLIER", {})


@pytest.fixture
def world() -> World:
    return World()


@pytest.fixture
def quoted() -> Quoted:
    return Quoted()


def data(world: World, now: datetime = NOW, state: Path | None = None) -> xf.Data:
    return xf.Data(now, None, state, get=world.get)


def build(kind: str, world: World, last=NEVER, **kw) -> xf.Story:
    return xf.BUILD[kind](data(world), last, **kw)


KINDS = [k for k in xauto.NAME if k != "answer"]


# === the figures =============================================================

@pytest.mark.parametrize("kind", KINDS)
def test_every_kind_builds_and_keeps_x_limits(kind, world):
    s = build(kind, world)
    assert x_len(s.text) <= 280 and not LINK.search(s.text) and "cantonvenues" not in s.text.lower()
    assert "—" not in s.text + s.title + s.sub + s.src and s.kind == kind
    if kind != "question":
        assert s.title and s.sub and s.src and s.series and xcards.draw(s, {}).size == (1200, 1200)


def test_week_shares_and_total_are_the_venues_own(world):
    s = build("week", world)
    day = {"Bitcoin": 0.0, "Gold": 0.0, "Silver": 0.0}
    for v in world.docs["volume"]["venues"]:
        for d in v["days"][-7:]:
            for m, x in d["markets_usd"].items():
                a = {"CBTC": "Bitcoin", "eXAU": "Gold", "eXAG": "Silver"}.get(re.split("[/-]", m)[0])
                if a:
                    day[a] += x
    total = sum(d["usd"] for v in world.docs["volume"]["venues"] for d in v["days"][-7:])
    share = (day["Gold"] + day["Silver"]) / total
    assert s.d["total"] == pytest.approx(total) and f"made {share:.0%} of order book trading" in s.title
    assert "7 to 13 December" in s.sub and {n: v for n, _, v in s.d["tiles"]}["Bitcoin"] == pytest.approx(day["Bitcoin"])


def test_week_says_the_change_only_between_two_ordinary_weeks(world):
    days = world.docs["volume"]["venues"][0]["days"]
    half = copy.deepcopy(days)
    for d in half[-14:-7]:  # the week before at seven tenths, in the ledger and at the venue alike
        for m in d["markets_usd"]:
            d["markets_usd"][m] *= 0.7
        d["usd"] *= 0.7
    world.docs["volume"]["venues"][0]["days"] = half
    low, real = {d["day"] for d in half[-14:-7]}, temple_hour
    scale = lambda s, t: real(s, t) * (0.7 if datetime.fromtimestamp(t, UTC).date().isoformat() in low else 1)
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(globals(), "temple_hour", scale)
        assert "more than the week before" in build("week", world).text
        half[-8]["usd"] *= 0.4                       # one day far under the others
        for m in half[-8]["markets_usd"]:
            half[-8]["markets_usd"][m] *= 0.4
        mp.setitem(globals(), "temple_hour", lambda s, t: scale(s, t) * (
            0.4 if datetime.fromtimestamp(t, UTC).date().isoformat() == half[-8]["day"] else 1))
        s = build("week", world)
        assert "week before" not in s.text and not s.key.startswith(("shift", "total"))


@pytest.mark.parametrize("kind,attr,factor", [("week", "temple_factor", 1.06), ("week", "kora_factor", 1.2), ("question", "temple_factor", 0.9),
                                              ("mix", "temple_factor", 1.02), ("new", "temple_factor", 1.03),
                                              ("world_crypto", "coinbase_factor", 1.003), ("world_metal", "coinbase_factor", 1.03)])
def test_two_records_that_disagree_make_no_post(kind, attr, factor, world):
    setattr(world, attr, factor)
    with pytest.raises(xf.Odd):
        build(kind, world)


def test_temple_total_must_be_the_sum_of_its_markets(world):
    real = world.get

    def get(url, params=None, **kw):
        raw = real(url, params, **kw)
        return {**raw, "total_volume_usd": raw["total_volume_usd"] * 1.01} if url == xf.TEMPLE else raw
    world.get = get
    with pytest.raises(xf.Odd, match="add up"):
        build("hours", world)


def test_hours_is_the_49_hours_comex_is_shut(world):
    s = build("hours", world)
    shut = at("2026-12-11", "23:00:00")  # 17:00 in New York
    want = sum(temple_hour("eXAU/USDCx", int(shut.timestamp()) + 3600 * h) for h in range(49))
    assert s.value == pytest.approx(want) and sum(s.d["inside"]) == 49 and s.subject == "EXAU"
    assert "100 oz gold contract" in s.text and f"${want / 1e6:.2f}M of gold" in s.text
    assert [x["name"] for x in s.d["ticks"]] == ["Fri", "Saturday", "Sunday", ""]
    silver = build("hours", world, used=lambda k: {"EXAU": 5}.get(k, 0))
    assert silver.subject == "EXAG" and "5,000 oz silver contract" in silver.text


def test_hours_keeps_quiet_after_a_holiday_friday(world):
    for friday in (date(2026, 12, 25), date(2027, 1, 1), date(2027, 3, 26), date(2026, 11, 27), date(2027, 11, 26)):
        assert friday in xf._odd_fridays(friday.year), friday
    assert not xf._odd_fridays(2026) & {date(2026, 12, 11), date(2026, 12, 18)}
    with pytest.raises(xf.Nothing):
        xf.hours(data(world, at("2026-12-29", "10:01:00")), NEVER)


def test_question_then_answer_agree(world):
    q = build("question", world)
    assert len(q.poll) == 4 and q.poll == sorted(q.poll) and all(len(o) <= 25 for o in q.poll)
    assert not {"Bitcoin", "Ether"} & set(q.poll)
    a = build("answer", world, asked=q.note)
    assert a.title.startswith("Silver traded more than gold") and [r[0] for r in a.d["rows"]][:2] == ["Silver", "Gold"]
    with pytest.raises(xf.Odd, match="no question"):
        build("answer", world, asked=None)


def test_question_needs_a_clear_winner(world, monkeypatch):
    monkeypatch.setitem(TEMPLE_HOUR, "eXAG/USDCx", (70_000 + 20_000) / 1.6)
    world.docs["volume"] = World._volume()
    with pytest.raises(xf.Odd, match="within 2%"):
        build("question", world)


def test_cost_is_the_best_venues_own_book_walked(world):
    s = build("cost", world, subject="CC")
    pair = next(p for p in TICK["execution"]["pairs"] if p["key"] == "USDCX")
    row = next(r for r in pair["rows"] if (r["side"], r["size_usd"]) == ("sell", 100_000))
    assert s.value == pytest.approx(row["cost_bps"][row["best_net"]] * 10, rel=1e-6) and f"${s.value:,.0f}" in s.title
    for book in world.docs["pools"]["books"]["CC"].values():  # the books no longer say what the table says
        book["bids"] = [[p, float(q) * 0.2] for p, q in book["bids"]]
    with pytest.raises(xf.Odd):
        build("cost", world, subject="CC")


def test_cost_never_shows_a_size_no_venue_fills_whole(world):
    for r in world.docs["execution"]["pairs"][0]["rows"]:
        if r["size_usd"] == 250_000 and r["side"] == "buy":
            r["best_net"] = None
    key = next(k for k, v in xf.COST.items() if v == world.docs["execution"]["pairs"][0]["key"])
    try:
        assert max(build("cost", world, subject=key).d["sizes"]) <= 100_000
    except xf.Odd as exc:
        assert "whole fills only up to" in str(exc)


def test_depth_is_worked_out_again_from_the_books(world):
    s = build("depth", world)
    assert [v for *_, v in s.d["rows"]] == sorted((v for *_, v in s.d["rows"]), reverse=True) and len(s.d["rows"]) == 5
    assert not {"USDCX", "SBC"} & {k for _, k, _ in s.d["rows"]}
    cap = next(x for x in world.docs["exit"]["tokens"] if x["key"] == "CBTC")["capacity_usd"]["1pct"]
    cap["by_venue"]["temple"] *= 1.2
    cap["all_venues"] *= 1.2
    with pytest.raises(xf.Odd, match="Bitcoin on Temple"):
        build("depth", world)


def _gap(venue, name, missing="all", markets=None):
    return {"venue": venue, "name": name, "missing": missing, "affects": ["prices"], "since": T - 7200,
            "short": f"{name} (not read since 10:00 UTC)", "text": "", **({"markets": markets} if markets else {})}


def test_a_post_that_adds_up_or_compares_venues_names_those_it_could_not_read(world):
    """The post of 29 Dec 2026, "every venue together", had two of Kora's largest books in no figure."""
    for kind, kw in (("depth", {}), ("cost", {"subject": "CBTC"}), ("book", {"subject": "CBTC"})):
        assert "could not read" not in build(kind, world, **kw).text  # all read: nothing to say
    said = [_gap("rocky", "Rocky"), _gap("poolparty", "Pool Party"),
            _gap("kora", "Kora", "markets", ["CBTC-trUSD", "eXAU-trUSD"])]
    for doc in ("exit", "pools", "execution"):
        world.docs[doc]["not_read"] = said
    s = build("depth", world)
    assert s.text.endswith("Not counted, because we could not read them: Rocky, Pool Party and Kora's Bitcoin and gold books.")
    assert "Not counted: Rocky, Pool Party and Kora's Bitcoin and gold books." in s.src and "every venue" not in s.sub
    assert xcards.draw(s, {}).size == (1200, 1200)
    for kind, lead in (("cost", "Not compared"), ("book", "Not counted")):
        s = build(kind, world, subject="CBTC")
        assert f"{lead}, because we could not read them: Rocky, Pool Party and Kora's Bitcoin book." in s.text
        assert s.src.startswith(f"{lead}: Rocky, Pool Party and Kora's Bitcoin book.\n") and xcards.draw(s, {}).size == (1200, 1200)
    # Kora's gold and Bitcoin books say nothing about Solana
    assert "Kora" not in xf._left(world.docs["exit"], "CSOL")
    # a day with most venues out still fits a post
    world.docs["exit"]["not_read"] = [_gap(x.lower(), x) for x in ("Rocky", "Pool Party", "OneSwap", "Tradecraft", "Cantex", "Ekiden")]
    s = build("depth", world)
    assert "Tradecraft and 2 more." in s.text and xcards.draw(s, {}).size == (1200, 1200)


def test_sells_within_is_the_average_not_the_last_price():
    book = {"bids": [[100, 10], [98.5, 10], [90, 100]], "fee": 0, "quote_usd": 1}
    # 10 at 100 leaves 10 to give away at a 1% limit (99): 98.5 is 0.5 short a token, so 10 more; then 90 is 9 short
    assert xf._sells_within(book, 100) == pytest.approx((20 + (10 - 5) / 9) * 100)


def _archive(state: Path, factor: float) -> None:
    """A day of hourly readings, every order ``factor`` times today's size."""
    prices = {x["key"]: x["price_usd"] for x in TICK["exit"]["tokens"]}
    books = copy.deepcopy(TICK["pools"]["books"])
    for m in books.values():
        for b in m.values():
            b["bids"], b["asks"] = ([[p, float(q) * factor] for p, q in b[side]] for side in ("bids", "asks"))
    for h in range(24, -1, -1):
        market_archive.record(state / "market", {"t": T - 3600 * h, "cc_usd": prices["CC"], "pools": {}, "books": books,
                                                 "tokens": {k: [k, p] for k, p in prices.items() if k != "CC"}})


@pytest.mark.parametrize("kind", ["depth", "book", "cost"])
def test_a_book_far_from_its_usual_size_is_not_the_story(kind, world, tmp_path):
    _archive(tmp_path / "usual", 1.1)
    _archive(tmp_path / "odd", 0.1)
    if kind == "cost":  # the other tokens' turn would come otherwise
        world.docs["execution"]["pairs"] = [p for p in world.docs["execution"]["pairs"] if p["key"] == "USDCX"]
    assert xf.BUILD[kind](data(world, state=tmp_path / "usual"), NEVER)
    with pytest.raises(xf.Odd, match="in the middle of the last day"):
        xf.BUILD[kind](data(world, state=tmp_path / "odd"), NEVER)


def test_an_archive_with_holes_is_not_enough(tmp_path, world):
    with pytest.raises(xf.NotReady, match="the archive has 0"):
        xf.depth(data(world, state=tmp_path), NEVER)


def test_old_or_missing_files_are_not_ready(world):
    late = datetime.fromtimestamp(T + 3600, UTC)
    for kind in ("cost", "depth", "book", "world_metal", "world_crypto"):
        with pytest.raises(xf.NotReady, match="minutes old"):
            xf.BUILD[kind](data(world, late), NEVER)
    del world.docs["exit"]
    with pytest.raises(xf.NotReady, match="could not be read"):
        build("depth", world)


def test_two_files_of_different_ticks_are_not_ready(world):
    world.docs["pools"]["t"] += 300
    for kind in ("cost", "depth"):
        with pytest.raises(xf.NotReady, match="different ticks"):
            build(kind, world)


def test_world_prices_need_their_readings(world):
    h = world.docs["history"]
    cut = xf._midnight(date(2026, 12, 9))
    for name in ("CBTC", "EXAU"):
        h["premium"][name] = [None if cut <= t < cut + 2 * 86400 else g for t, g in zip(h["t"], h["premium"][name])]
    for kind in ("world_metal", "world_crypto"):
        with pytest.raises(xf.NotReady):
            build(kind, world)


def test_a_wide_gap_is_looked_at_before_it_is_said(world):
    h = world.docs["history"]
    h["premium"]["EXAU"] = [None if g is None else g - 0.03 for g in h["premium"]["EXAU"]]
    with pytest.raises(xf.Odd):
        build("world_metal", world)


def test_metals_gap_counts_spot_hours_only(world):
    h = world.docs["history"]
    for i, t in enumerate(h["t"]):  # a wild weekend that must not enter the figure
        if not xf.metals_open(t):
            h["premium"]["EXAU"][i] = 0.2
    s = build("world_metal", world)
    assert s.subject == "EXAU" and s.value <= 0.5 and s.d["closed"] and len(s.d["days"]) == 7


def test_a_window_of_six_days_is_not_called_a_week(world):
    h, cut = world.docs["history"], xf._midnight(date(2026, 12, 8))
    for k in h["premium"]:
        h["premium"][k] = [None if t < cut else g for t, g in zip(h["t"], h["premium"][k])]
    gap = build("world_crypto", world)
    s = build("world_crypto", world, last=lambda k, s, key: gap.value if key == "gap" else None)
    assert len(s.d["days"]) == 6 and " in six days, and Canton moved with it" in s.title and "8 to 13 December" in s.text


def test_barely_moved_takes_the_next_headline_then_none(world):
    first = build("week", world)
    second = build("week", world, last=lambda k, s, key: first.value + 0.005 if key == first.key else None)
    assert first.key == "metals" and second.key != "metals" and second.title != first.title
    with pytest.raises(xf.Repeat, match="barely moved"):
        build("week", world, last=lambda k, s, key: {first.key: first.value, second.key: second.value}.get(key))
    assert build("week", world, last=lambda k, s, key: first.value + 0.03 if key == first.key else None).key == "metals"


def test_turns_pass_to_the_one_longest_unused(world):
    assert build("book", world).subject == "CBTC"
    used = {"CBTC": 30, "CC": 20, "EXAU": 10}.get
    assert build("book", world, used=lambda s: used(s, 5)).subject in ("CSOL", "EXAG")
    with pytest.raises(xf.Hold):  # every asset said the same last time
        xf.book(data(world), lambda k, s, key: sum(x[-1] for x in xf._book_sides(TICK["pools"], s)[:2]))


def test_mix_tells_what_came_from_zero(world):
    s = build("mix", world)
    assert s.title.startswith("Solana and HYPE went from zero to") and [m for m, _ in s.d["months"]] == ["October", "November", "December 1 to 13"]
    assert all(sum(v.values()) == pytest.approx(1) for _, v in s.d["months"])
    early = xf.mix(data(world, at("2026-12-02", "10:01:00")), NEVER) if world.docs["volume"].update(t=xf._midnight(date(2026, 12, 2))) is None else None
    assert [m for m, _ in early.d["months"]] == ["September", "October", "November"]


def test_new_only_at_a_mark(world):
    s = build("new", world)
    assert s.subject in ("CHYPE", "CSOL") and "first" in s.title
    with pytest.raises(xf.Nothing):
        xf.new(data(world), NEVER, subject="NOPE")


# --- Temple's markets in another token than a dollar (31 Dec 2026) ---

def _dropped(world: World, day: str, symbol: str = "cSOL/SBC") -> None:
    """The daily record of ``day`` without one market: in the ledger and in the records it is made from."""
    rec = next((d for d in world.docs["volume"]["venues"][0]["days"] if d["day"] == day), None)
    if rec:
        rec["usd"] -= rec["markets_usd"].pop(symbol)
    del world.docs["days"]["temple"][str(xf._midnight(date.fromisoformat(day)))]["markets"][symbol]


def _spent(sym: str, first: date, n: int) -> float:
    return sum(temple_hour(sym, xf._midnight(first) + 3600 * h) for h in range(24 * n))


@pytest.mark.parametrize("kind", KINDS)
def test_every_kind_builds_with_markets_in_another_token(kind, quoted):
    """On 30 Dec 2026 the record began to count cSOL/SBC; week, question, answer and mix then refused themselves."""
    s = build(kind, quoted)
    assert x_len(s.text) <= 280 and "—" not in s.text + s.title + s.sub + s.src
    if kind != "question":
        assert xcards.draw(s, {}).size == (1200, 1200)


def test_by_asset_counts_every_market_the_record_counts(world, quoted):
    days = xf.last_week(NOW.date())
    was, now = xf.by_asset(data(world), days), xf.by_asset(data(quoted), days)
    assert now["Solana"] - was["Solana"] == pytest.approx(_spent("cSOL/SBC", days[0], 7))
    assert now["Bitcoin"] - was["Bitcoin"] == pytest.approx(_spent("CBTC/eXAU", days[0], 7))
    assert {k: v for k, v in now.items() if k not in ("Solana", "Bitcoin")} == pytest.approx({k: v for k, v in was.items() if k not in ("Solana", "Bitcoin")})


def test_the_week_and_the_answer_draw_the_whole_of_solana(quoted):
    whole = _spent("cSOL/USDCx", date(2026, 12, 7), 7) + _spent("cSOL/SBC", date(2026, 12, 7), 7)
    assert {n: v for n, _, v in build("week", quoted).d["tiles"]}["Solana"] == pytest.approx(whole)
    q = build("question", quoted)
    assert "Solana" in q.poll
    rows = {n: v for n, _, v in build("answer", quoted, asked=q.note).d["rows"]}
    assert rows["Solana"] == pytest.approx(_spent("cSOL/USDCx", date(2026, 12, 12), 2) + _spent("cSOL/SBC", date(2026, 12, 12), 2))


def test_mix_counts_them_in_every_month_also_past_the_ledgers_own(world, quoted):
    s, plain = build("mix", quoted), build("mix", world)
    months = dict(s.d["months"])
    assert list(months) == ["October", "November", "December 1 to 13"]
    dec = {a: sum(_spent(m, date(2026, 12, 1), 13) for m in (TEMPLE_HOUR | OTHER_HOUR) if m.startswith(a)) for a in ("cSOL", "CBTC", "")}
    assert months["December 1 to 13"]["Solana"] == pytest.approx(dec["cSOL"] / dec[""])
    # October is in days.json alone: Bitcoin's part there holds CBTC/eXAU
    october = {a: sum(_spent(m, date(2026, 10, 1), 31) for m in (TEMPLE_HOUR | OTHER_HOUR) if m.startswith(a)) for a in ("CBTC", "")}
    assert months["October"]["Bitcoin"] == pytest.approx(october["CBTC"] / october[""]) and "https://cantonvenues.com/weekly/days.json" in quoted.asked
    assert s.src == "Source: Temple settled volume and list of trades" and plain.src == "Source: Temple settled volume"


def test_on_the_server_the_older_days_are_beside_the_api_files(quoted, tmp_path):
    api = tmp_path / "www" / "api" / "v1"
    (tmp_path / "www" / "weekly").mkdir(parents=True)
    api.mkdir(parents=True)
    (api / "volume.json").write_text(json.dumps(quoted.docs["volume"]))
    (tmp_path / "www" / "weekly" / "days.json").write_text(json.dumps(quoted.docs["days"]))
    s = xf.mix(xf.Data(NOW, api, None, get=quoted.get), NEVER)
    assert dict(s.d["months"]) == dict(build("mix", quoted).d["months"])
    (tmp_path / "www" / "weekly" / "days.json").unlink()
    with pytest.raises(xf.NotReady, match="days.json could not be read"):
        xf.mix(xf.Data(NOW, api, None, get=quoted.get), NEVER)


def test_the_days_before_the_record_kept_them_come_from_the_list_of_that_time(quoted, monkeypatch):
    for d in xf._days(date(2026, 10, 1), 60):  # as the records of October and November 2026 are
        quoted.docs["days"]["temple"][str(xf._midnight(d))]["markets"].pop("CBTC/eXAU")
        rec = next((r for r in quoted.docs["volume"]["venues"][0]["days"] if r["day"] == d.isoformat()), None)
        if rec:
            rec["usd"] -= rec["markets_usd"].pop("CBTC/eXAU")
    with pytest.raises(xf.NotReady, match="CBTC/eXAU market traded on 29 November and the daily record has no figure"):
        build("mix", quoted)
    monkeypatch.setattr(xf, "EARLIER", {"CBTC/eXAU": (date(2026, 10, 1), tuple(_spent("CBTC/eXAU", d, 1) for d in xf._days(date(2026, 10, 1), 60)))})
    got = dict(build("mix", quoted).d["months"])
    assert got == {k: pytest.approx(v) for k, v in dict(build("mix", Quoted()).d["months"]).items()}


def test_the_days_kept_by_hand_are_october_and_november():
    import importlib.util
    spec = importlib.util.spec_from_file_location("xfigures_as_shipped", VENUES / "xfigures.py")
    real = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = real  # its dataclasses look themselves up there
    spec.loader.exec_module(real)
    first, usd = real.EARLIER["CBTC/eXAU"]
    assert first == date(2026, 10, 1) and len(usd) == 60 and all(v >= 0 for v in usd)
    assert real._earlier(date(2026, 10, 1)) == {"CBTC/eXAU": usd[0]} and real._earlier(date(2026, 11, 29)) == {"CBTC/eXAU": usd[-1]}
    assert real._earlier(date(2026, 9, 30)) == real._earlier(date(2026, 11, 30)) == {}  # from 30 Nov the record holds them


def test_a_tokens_first_weeks_are_all_its_markets(world, quoted):
    s, plain = build("new", quoted, subject="CSOL"), build("new", world, subject="CSOL")
    n = (NOW.date() - OPENED["cSOL/USDCx"]).days
    want = _spent("cSOL/USDCx", OPENED["cSOL/USDCx"], n) + _spent("cSOL/SBC", OPENED["cSOL/USDCx"], n)
    assert s.value == pytest.approx(want) and s.d["cumulative"][-1] == pytest.approx(want) and plain.value < want
    assert "since the cSOL/USDCx book opened on 25 November" in s.sub and s.src.endswith("and list of trades")
    everything = sum(_spent(m, OPENED["cSOL/USDCx"], n) for m in TEMPLE_HOUR | OTHER_HOUR)
    assert s.d["stats"][2][0] == f"{want / everything:.0%}" and plain.src == "Source: Temple settled volume"


@pytest.mark.parametrize("kind", ["week", "question", "answer", "mix", "new"])
def test_a_market_that_traded_and_is_not_in_the_record_makes_no_card(kind, quoted):
    kw = {"asked": build("question", quoted).note} if kind == "answer" else {}
    assert build(kind, quoted, **kw)
    _dropped(quoted, "2026-12-12")
    with pytest.raises(xf.NotReady, match="Temple's cSOL/SBC market traded on 12 December and the daily record has no figure for it"):
        build(kind, quoted, **kw)


def test_a_market_the_record_never_heard_of_makes_no_card(quoted):
    quoted.listed.append("BETH/SBC")
    assert build("week", quoted)  # listed and never traded: nothing is missing
    quoted.others += ("BETH/SBC",)
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(OTHER_HOUR, "BETH/SBC", 10.0)
        with pytest.raises(xf.NotReady, match="BETH/SBC market traded on 13 December"):
            build("week", quoted)


def test_without_temples_list_of_markets_there_is_no_card(quoted):
    quoted.listed = []
    for kind in ("week", "mix"):
        with pytest.raises(xf.NotReady, match="list of markets could not be read"):
            build(kind, quoted)


@pytest.mark.parametrize("kind,attr,factor", [("week", "temple_factor", 1.06), ("question", "temple_factor", 0.9), ("mix", "temple_factor", 1.02),
                                              ("new", "temple_factor", 1.03)])
def test_the_dollar_markets_are_still_held_against_the_settled_volume(kind, attr, factor, quoted):
    setattr(quoted, attr, factor)
    with pytest.raises(xf.Odd, match="by one record"):
        build(kind, quoted)


@pytest.mark.parametrize("kind", ["week", "question", "mix", "new"])
def test_a_card_waits_while_the_cross_check_disagrees(kind, quoted, tmp_path):
    """The record's own figure for these markets is held against Temple's list of trades there, once a day."""
    told = {"t": int(__import__("time").time()), "figures": ["weekly volume:temple:own: $121.2M, Temple settled_volume and trade list, same days $90.0M"]}
    (tmp_path / "crosscheck.json").write_text(json.dumps({"disagree": {**told, "figures": []}}))
    assert xf.BUILD[kind](data(quoted, state=tmp_path), NEVER)
    (tmp_path / "crosscheck.json").write_text(json.dumps({"disagree": told}))
    with pytest.raises(xf.Odd, match="volume:temple:own"):
        xf.BUILD[kind](data(quoted, state=tmp_path), NEVER)


def test_a_market_the_settled_volume_begins_to_hold_counts_once(quoted, monkeypatch):
    want = {k: build(k, quoted) for k in ("week", "mix")}
    monkeypatch.setitem(TEMPLE_HOUR, "cSOL/SBC", OTHER_HOUR["cSOL/SBC"])  # the report's list; the record is as it was
    quoted.others = ("CBTC/eXAU",)
    assert build("week", quoted).d["tiles"] == want["week"].d["tiles"]
    assert dict(build("mix", quoted).d["months"]) == {k: pytest.approx(v) for k, v in dict(want["mix"].d["months"]).items()}


def test_a_card_never_adds_the_trades_up_itself(quoted):
    """One trade at a time (the world refuses more), and once for a run of days, not once a day."""
    build("week", quoted)
    assert sorted(quoted.probes) == ["cSOL_SBC", "eXAU_USDA", "eXAU_USDA"]  # the days before 3 Dec; two weeks
    quoted.probes.clear()
    build("mix", quoted)
    assert sorted(quoted.probes) == ["cSOL_SBC", "eXAU_USDA"]
    for d in xf._days(date(2026, 10, 1), 31)[::2]:  # a record with a hole every other day
        for s in ("CBTC/eXAU", "cSOL/USDCx"):
            quoted.docs["days"]["temple"][str(xf._midnight(d))]["markets"].pop(s, None)
    quoted.others, quoted.probes = ("cSOL/SBC",), []
    assert build("mix", quoted) and len(quoted.probes) == 18
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(xf, "MOST_ASKED", 10)
        quoted.probes.clear()
        with pytest.raises(xf.Odd, match="has 18 gaps in Temple's markets"):
            build("mix", quoted)
        assert not quoted.probes


def test_hours_needs_the_metal_to_trade_for_a_dollar_alone(world, quoted, monkeypatch):
    # gold paid for Bitcoin is a trade of Bitcoin here, as in every card: the metal's hours are the same
    assert build("hours", quoted).d == build("hours", world).d
    monkeypatch.setitem(OTHER_HOUR, "eXAU/USDA", 50.0)
    quoted.others += ("eXAU/USDA",)
    with pytest.raises(xf.Odd, match="Gold: eXAU/USDA traded in these hours too and is not"):
        build("hours", quoted)
    assert build("hours", quoted, subject="EXAG").subject == "EXAG"


def test_the_limits_stop_a_bad_text():
    ok = {"kind": "week", "title": "t", "sub": "s", "src": "s", "d": {}, "key": "k", "value": 1}
    for text, why in (("x" * 281, "281 characters"), ("see https://a.com", "link"), ("on cantonvenues.com", "link"), ("read temple.ag now", "link")):
        with pytest.raises(xf.Odd, match=why):
            xf.checked(xf.Story(**ok, text=text))
    with pytest.raises(xf.Odd, match="poll"):
        xf.checked(xf.Story(**ok, text="ok", poll=["a" * 26, "b"]))


# === the cards ===============================================================

def test_a_headline_too_long_for_the_frame_makes_no_card(world):
    s = build("depth", world)
    s.title = "A headline that is far too long for two lines of the card " * 3
    with pytest.raises(xcards.Unfit):
        xcards.draw(s, {})


def test_tiles_keep_area_to_scale():
    v = [49.6, 23.4, 15.3, 11.7, 7.5, 7.4, 6.2]
    boxes = xcards.tiles(v)
    unit = boxes[0][2] * boxes[0][3] / v[0]
    assert all(w * h / x == pytest.approx(unit, rel=1e-6) for x, (_, _, w, h) in zip(v, boxes))
    assert max(x + w for x, _, w, _ in boxes) == pytest.approx(1128) and max(y + h for _, y, _, h in boxes) == pytest.approx(1096)


def test_a_low_tile_keeps_its_text_inside(world):
    """The week of 21 to 27 December: two assets of 4 and 5% share a row 129 high."""
    s = build("week", world)
    rows = [("Bitcoin", "", 80.52e6), ("Gold", "", 47.35e6), ("CC", "", 16.25e6), ("Silver", "", 10.85e6), ("Ether", "", 8.89e6), ("Solana", "", 7.1e6)]
    s.d["tiles"], s.d["total"] = rows, 178.85e6
    boxes = xcards.tiles([r[2] for r in rows])
    assert 118 <= boxes[4][3] < 130
    img = xcards.draw(s, {}).convert("RGB")
    k = img.width / 1200
    for x, y, w, h in boxes[4:]:
        dark = [py for py in range(round(y * k), round((y + h) * k)) for px in range(round((x + 8) * k), round((x + w - 8) * k), 2)
                if sum(img.getpixel((px, py))) < 200]
        assert dark and max(dark) < (y + h - 14) * k
    for x, y, w, h in boxes[4:]:  # nothing written on the edge between the tiles or below them
        assert all(sum(img.getpixel((px, round((y + h + 3) * k)))) > 740 for px in range(round(x * k), round((x + w) * k), 3))


def test_the_video_plays_and_ends_on_the_still(world, tmp_path):
    if xcards.ffmpeg() is None:
        pytest.skip("no ffmpeg on this machine")
    import subprocess
    s = build("hours", world)
    path = xcards.hours_video(s, tmp_path / "v.mp4", seconds=9)
    subprocess.run([xcards.ffmpeg(), "-y", "-loglevel", "error", "-sseof", "-0.2", "-i", str(path), "-frames:v", "1", str(tmp_path / "last.png")], check=True)
    last, still = Image.open(tmp_path / "last.png").convert("L"), xcards.draw(s, {}).convert("L")
    assert last.size == (1200, 1200) and path.stat().st_size < 5_000_000
    far = sum(1 for a, b in zip(last.resize((300, 300)).tobytes(), still.resize((300, 300)).tobytes()) if abs(a - b) > 40)
    assert far < 300


def test_without_ffmpeg_the_still_goes_out(world, monkeypatch):
    monkeypatch.setattr(xcards, "ffmpeg", lambda: None)
    png, mp4 = xauto.media(build("hours", world), {})
    assert mp4 is None and Image.open(io.BytesIO(png)).size == (1200, 1200)


# === a fake X ================================================================

KEYS = {"client_id": "cid-SECRET", "client_secret": "cs-SECRET", "access_token": "at-SECRET-0", "refresh_token": "rt-SECRET-0",
        "expires_at": 0, "scope": "tweet.write", "account": "CantonVenues"}


class FakeX:
    def __init__(self, keys: Path):
        self.keys, self.posts, self.media, self.calls = keys, [], {}, []
        self.live, self.refresh, self.n = "at-SECRET-0", "rt-SECRET-0", 0
        self.on_post = None
        self.on_refresh = None
        self.processing = 0

    def __call__(self, method, url, headers, body, timeout):
        assert url.startswith(xclient.API) and "SECRET" not in url
        path = url.removeprefix(xclient.API)
        self.calls.append((method, path))
        if path == "/2/oauth2/token":
            if self.on_refresh:
                return self.on_refresh()
            form = dict(x.split("=") for x in body.decode().split("&"))
            if headers["Authorization"] != "Basic Y2lkLVNFQ1JFVDpjcy1TRUNSRVQ=" or form["refresh_token"] != self.refresh:
                return 400, b'{"error":"invalid_request","error_description":"Value passed for the token was invalid."}'
            self.n += 1
            self.live, self.refresh = f"at-SECRET-{self.n}", f"rt-SECRET-{self.n}"
            return 200, json.dumps({"access_token": self.live, "refresh_token": self.refresh, "expires_in": 7200, "scope": "tweet.write"}).encode()
        # a new token is on the disk before X ever sees it
        assert headers["Authorization"] != f"Bearer {self.live}" or json.loads(self.keys.read_text())["access_token"] == self.live
        if headers["Authorization"] != f"Bearer {self.live}":
            return 401, b'{"title":"Unauthorized","detail":"Unauthorized","status":401}'
        if path == "/2/media/upload/initialize":
            mid = str(1000 + len(self.media))
            self.media[mid] = {"ask": json.loads(body), "parts": {}, "done": False}
            return 200, json.dumps({"data": {"id": mid}}).encode()
        if m := re.fullmatch(r"/2/media/upload/(\d+)/append", path):
            edge = headers["Content-Type"].split("boundary=")[1].encode()
            parts = [p.split(b"\r\n\r\n", 1) for p in body.split(b"--" + edge)[1:-1]]
            got = {re.search(rb'name="(\w+)"', h)[1].decode(): v[:-2] for h, v in parts}
            self.media[m[1]]["parts"][int(got["segment_index"])] = got["media"]
            return 200, b"{}"
        if m := re.fullmatch(r"/2/media/upload/(\d+)/finalize", path):
            one = self.media[m[1]]
            blob = b"".join(one["parts"][i] for i in sorted(one["parts"]))
            assert len(blob) == one["ask"]["total_bytes"] and len(one["parts"]) == max(one["parts"]) + 1
            one["done"], one["blob"] = True, blob
            info = {"processing_info": {"state": "pending", "check_after_secs": 1}} if one["ask"]["media_category"] == "tweet_video" else {}
            return 200, json.dumps({"data": {"id": m[1], **info}}).encode()
        if path.startswith("/2/media/upload?command=STATUS"):
            self.processing += 1
            return 200, json.dumps({"data": {"processing_info": {"state": "succeeded" if self.processing > 1 else "in_progress"}}}).encode()
        assert path == "/2/tweets", path
        if self.on_post and (got := self.on_post(json.loads(body))):
            return got
        doc = json.loads(body)
        assert all(self.media[i]["done"] for i in doc.get("media", {}).get("media_ids", []))
        self.posts.append(doc)
        return 201, json.dumps({"data": {"id": str(2000 + len(self.posts)), "text": doc["text"]}}).encode()


@pytest.fixture
def keys(tmp_path) -> Path:
    d = tmp_path / "x"
    d.mkdir(mode=0o700)
    xclient.write_private(d / "token.json", KEYS)
    return d


@pytest.fixture
def x(keys) -> FakeX:
    return FakeX(keys / "token.json")


def client(x: FakeX, now=lambda: 1_000.0) -> xclient.XClient:
    return xclient.XClient(x.keys, http=x, now=now, sleep=lambda s: None)


def test_the_refresh_token_is_used_once_and_kept_before_use(x, keys):
    c = client(x)
    assert c.token() == "at-SECRET-1"
    on_disk = json.loads((keys / "token.json").read_text())
    assert on_disk["refresh_token"] == "rt-SECRET-1" and on_disk["expires_at"] == 8200 and on_disk["client_secret"] == "cs-SECRET"
    assert (keys / "token.json").stat().st_mode & 0o777 == 0o600 and not (keys / "token.json.new").exists()
    assert c.token() == "at-SECRET-1" and x.n == 1
    assert client(x, now=lambda: 8_000.0).token() == "at-SECRET-2"  # five minutes early


def test_a_disk_that_cannot_be_written_spends_no_token(x, keys, monkeypatch):
    def full(path):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(xclient, "open_private", full)
    with pytest.raises(OSError):
        client(x).token()
    assert x.n == 0 and x.refresh == "rt-SECRET-0"


def test_a_refresh_without_an_answer_keeps_the_old_keys(x, keys):
    before = (keys / "token.json").read_text()
    for answer in ((500, b"oops"), (200, b"{}"), (200, b"not json")):
        x.on_refresh = lambda answer=answer: answer
        with pytest.raises(xclient.Refused):
            client(x).token()
        assert (keys / "token.json").read_text() == before and not (keys / "token.json.new").exists()


def test_a_dead_sign_in_says_so_without_a_key(x):
    x.refresh = "another"
    with pytest.raises(xclient.SignIn, match="connect the account again") as e:
        client(x).token()
    assert "SECRET" not in str(e.value)


def test_x_words_never_carry_a_key(x):
    x.on_refresh = lambda: (400, b'{"error_description":"bad token rt-SECRET-0 for cid-SECRET"}')
    with pytest.raises(xclient.SignIn) as e:
        client(x).token()
    assert "SECRET" not in str(e.value) and "bad token" in str(e.value)


def test_a_token_x_turns_down_is_renewed_once(x, keys):
    xclient.write_private(keys / "token.json", {**KEYS, "expires_at": 99_999, "access_token": "at-SECRET-old"})
    assert client(x).post("hello") == "2001" and x.n == 1
    assert [p for _, p in x.calls] == ["/2/tweets", "/2/oauth2/token", "/2/tweets"]


def _renew_in_a_process(folder: str, start, out) -> None:
    path, log_ = Path(folder) / "token.json", Path(folder) / "spent"

    def http(method, url, headers, body, timeout):
        used = body.decode().split("refresh_token=")[-1]
        with open(log_, "a") as f:
            f.write(used + "\n")
        n = int(used.rsplit("-", 1)[1]) + 1
        return 200, json.dumps({"access_token": f"at-{n}", "refresh_token": f"rt-{n}", "expires_in": 7200}).encode()
    start.wait()
    out.put(xclient.XClient(path, http=http, now=lambda: 1_000.0).token())


def test_two_processes_spend_one_refresh_token(keys):
    xclient.write_private(keys / "token.json", {**KEYS, "refresh_token": "rt-0"})
    mp = multiprocessing.get_context("fork")
    start, out = mp.Event(), mp.Queue()
    ps = [mp.Process(target=_renew_in_a_process, args=(str(keys), start, out)) for _ in range(4)]
    [p.start() for p in ps]
    start.set()
    got = {out.get(timeout=20) for _ in ps}
    [p.join() for p in ps]
    assert got == {"at-1"} and (keys / "spent").read_text().split() == ["rt-0"]


def test_media_goes_up_in_parts_and_a_video_is_waited_for(x, monkeypatch):
    monkeypatch.setattr(xclient, "CHUNK", 1000)
    blob = bytes(range(256)) * 10 + b"\r\n--x\r\n"
    mid = client(x).upload(blob, "video/mp4")
    assert x.media[mid]["blob"] == blob and len(x.media[mid]["parts"]) == 3 and x.processing == 2
    assert x.media[mid]["ask"] == {"media_type": "video/mp4", "total_bytes": len(blob), "media_category": "tweet_video"}
    assert x.media[client(x).upload(b"png", "image/png")]["ask"]["media_category"] == "tweet_image"


@pytest.mark.parametrize("answer,raises", [((403, b'{"detail":"no credits"}'), xclient.Refused), ((429, b"{}"), xclient.Refused), ((503, b""), xclient.Unsure),
                                           ((200, b"{}"), xclient.Unsure), (xclient.NoAnswer("ReadTimeout", sent=True), xclient.Unsure),
                                           (xclient.NoAnswer("ConnectError", sent=False), xclient.Refused)])
def test_a_post_that_may_be_up_is_told_from_one_that_is_not(x, answer, raises):
    def on_post(doc):
        if isinstance(answer, Exception):
            raise answer
        return answer
    x.on_post = on_post
    with pytest.raises(raises):
        client(x).post("hello")


# === the schedule ============================================================

def test_the_two_weeks():
    got = {d.isoformat(): [k for _, k, _ in xauto.slots(d)] for d in (date(2026, 12, 14) + timedelta(days=i) for i in range(14))}
    assert got["2026-12-14"] == got["2026-12-21"] == ["week", "world_metal"]
    assert (got["2026-12-15"], got["2026-12-22"]) == (["question", "depth"], ["hours", "depth"])
    assert (got["2026-12-16"], got["2026-12-23"]) == (["answer", "world_crypto"], ["mix", "world_crypto"])
    assert got["2026-12-17"] == ["cost", "book"] and got["2026-12-18"] == ["new"]
    assert got["2026-12-19"] == got["2026-12-20"] == []
    assert xauto.kind_at(date(2026, 12, 29), xauto.MORNING) == "question"


def test_the_hour_is_barcelonas_in_winter_and_summer():
    assert xauto.due(datetime(2026, 12, 15, 9, 1, tzinfo=UTC))[0] == "2026-12-15 10:00"
    assert xauto.due(datetime(2027, 4, 6, 8, 1, tzinfo=UTC))[0] == "2027-04-06 10:00"
    assert xauto.due(datetime(2027, 4, 6, 9, 1, tzinfo=UTC)) is None and xauto.due(datetime(2026, 12, 15, 8, 59, tzinfo=UTC)) is None
    assert xauto.due(datetime(2026, 12, 15, 14, 31, tzinfo=UTC))[1] == "depth"


def test_the_timer_starts_in_every_slot_and_its_last_try_is_final():
    text = (VENUES / "deploy" / "canton-venues-xauto.timer").read_text()
    starts = [f"{h}:{m}" for hour in re.findall(r"^OnCalendar=\*-\*-\* (\S+):00 Europe/Madrid$", text, re.MULTILINE)
              for h, ms in [hour.split(":")] for m in ms.split(",")]
    assert sorted(starts) == ["10:01", "10:17", "10:36", "15:31", "15:47", "16:06"] and "Persistent=false" in text
    for group in (starts[:3], starts[3:]):
        late = [(at("2026-12-15", f"{s}:00") - xauto.due(at("2026-12-15", f"{s}:00"))[2]).total_seconds() for s in group]
        assert late[-1] >= xauto.LAST_TRY_S > late[-2]


# === a run ===================================================================

class Chat:
    def __init__(self):
        self.got, self.ok = [], True

    def __call__(self, token, method, fields, timeout=15, files=None):
        self.got.append((method, fields, files))
        return 200 if self.ok else 400

    def texts(self) -> list[str]:
        return [f.get("text") or f.get("caption") for _, f, _ in self.got]


def story(kind="depth", value=1.0, **kw) -> xf.Story:
    return xf.Story(kind, f"{kind} title", "sub", "src", f"{kind} text", {}, "k", value, series="s", **kw)


TUE = at("2026-12-15", "15:31:00")  # market depth


@pytest.fixture
def chat(monkeypatch) -> Chat:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:BOT-SECRET")
    monkeypatch.setenv("CONTACT_CHAT_ID", "42")
    monkeypatch.delenv("XAUTO", raising=False)
    monkeypatch.delenv("XAUTO_MONTH_CAP", raising=False)
    return Chat()


class Bench:
    """One state directory, one fake X and one chat, run after run."""

    def __init__(self, tmp: Path, keys: Path, x: FakeX, chat: Chat):
        self.state, self.keys, self.x, self.chat, self.built = tmp / "state", keys, x, chat, []

    def run(self, now=TUE, make=None, draw=None, again=None) -> str:
        def build_(kind, mode, sid):
            self.built.append((kind, mode, sid))
            return make(kind, mode, sid) if make else story(kind, poll=["A", "B"]) if kind == "question" else story(kind)
        return xauto.Run(self.state, self.keys, None, now, xauto.Owner(self.chat),
                         lambda path: xclient.XClient(path, http=self.x, now=now.timestamp, sleep=lambda s: None),
                         build=build_, sleep=lambda s: None, draw=draw or (lambda s, icons: (b"png", b"mp4" if s.kind == "hours" else None)),
                         icons=dict).go(again)

    def slots(self) -> dict:
        return json.loads((self.state / "xauto.json").read_text())["slots"]


@pytest.fixture
def bench(tmp_path, keys, x, chat) -> Bench:
    return Bench(tmp_path, keys, x, chat)


def raising(exc):
    def make(*_):
        raise exc
    return make


def test_by_default_it_only_drafts(bench):
    assert bench.run() == "draft" and bench.x.calls == []
    (method, fields, files), = bench.chat.got
    assert method == "sendPhoto" and files["photo"][2] == b"png" and fields["chat_id"] == "42"
    assert fields["caption"] == "X draft, 2026-12-15 15:30, Market depth.\n\ndepth text"
    assert bench.run(TUE + timedelta(minutes=16)) == "done already" and len(bench.chat.got) == 1


@pytest.mark.parametrize("word", ["", "dry", "LVIE", "yes", "1"])
def test_only_a_plain_live_posts(bench, word, monkeypatch):
    monkeypatch.setenv("XAUTO", word)
    assert bench.run() == "draft" and bench.x.posts == []


def test_live_posts_once_and_sends_the_link(bench, monkeypatch):
    monkeypatch.setenv("XAUTO", " Live ")
    assert bench.run() == "posted"
    assert bench.x.posts == [{"text": "depth text", "media": {"media_ids": ["1000"]}}]
    assert bench.chat.texts() == ["Posted on X, Market depth: https://x.com/CantonVenues/status/2001"]
    for minutes in (0, 16, 35):
        assert bench.run(TUE + timedelta(minutes=minutes)) == "done already"
    assert len(bench.x.posts) == 1 and bench.slots()["2026-12-15 15:30"]["id"] == "2001"


def test_live_without_the_sign_in_is_a_draft(bench, monkeypatch):
    monkeypatch.setenv("XAUTO", "live")
    (bench.keys / "token.json").unlink()
    assert bench.run() == "draft" and "X is not connected" in bench.chat.texts()[0]


def test_the_stop_file_and_the_switch_beat_live(bench, monkeypatch):
    monkeypatch.setenv("XAUTO", "live")
    (bench.keys / "STOP").touch()
    assert bench.run() == "off" and bench.built == [] and bench.x.calls == []
    (bench.keys / "STOP").unlink()
    monkeypatch.setenv("XAUTO", "off")
    assert bench.run() == "off" and bench.chat.got == []


def test_a_stop_while_the_card_is_made_still_stops(bench, monkeypatch):
    monkeypatch.setenv("XAUTO", "live")

    def draw(s, icons):
        (bench.keys / "STOP").touch()
        return b"png", None
    assert bench.run(draw=draw) == "skipped" and bench.x.posts == []


def test_a_crash_while_posting_never_posts_again(bench, monkeypatch):
    monkeypatch.setenv("XAUTO", "live")

    def die(doc):
        bench.x.posts.append(doc)  # X has it; we never hear so
        assert bench.slots()["2026-12-15 15:30"]["state"] == "sending"
        raise KeyboardInterrupt
    bench.x.on_post = die
    with pytest.raises(KeyboardInterrupt):
        bench.run()
    bench.x.on_post = None
    assert bench.run(TUE + timedelta(minutes=16)) == "done already" and len(bench.x.posts) == 1
    assert bench.slots()["2026-12-15 15:30"]["state"] == "unknown" and "may be up or not" in bench.chat.texts()[-1]
    n = len(bench.chat.got)
    bench.run(TUE + timedelta(minutes=35))
    assert len(bench.chat.got) == n  # told once


def test_no_answer_to_the_post_is_not_tried_again(bench, monkeypatch):
    monkeypatch.setenv("XAUTO", "live")
    bench.x.on_post = raising(xclient.NoAnswer("ReadTimeout", sent=True))
    assert bench.run() == "unknown" and "may be up or not" in bench.chat.texts()[-1]
    bench.x.on_post = None
    assert bench.run(TUE + timedelta(minutes=16)) == "done already" and bench.x.posts == []


def test_a_refusal_is_tried_again_and_told_at_the_end(bench, monkeypatch):
    monkeypatch.setenv("XAUTO", "live")
    bench.x.on_post = lambda doc: (403, b'{"detail":"Your account has no credits"}')
    assert [bench.run(TUE + timedelta(minutes=m)) for m in (0, 16)] == ["later", "later"] and bench.chat.got == []
    assert bench.run(TUE + timedelta(minutes=35)) == "failed"
    assert bench.chat.texts() == ["X, 2026-12-15 15:30 (Market depth): no post. X said 403 Your account has no credits."]
    bench.x.on_post = None
    assert bench.run(TUE + timedelta(minutes=40)) == "done already" and bench.x.posts == []


def test_a_refusal_then_a_yes_posts_once(bench, monkeypatch):
    monkeypatch.setenv("XAUTO", "live")
    bench.x.on_post = lambda doc: (429, b'{"title":"Too Many Requests"}')
    bench.run()
    bench.x.on_post = None
    assert bench.run(TUE + timedelta(minutes=16)) == "posted" and len(bench.x.posts) == 1


def test_a_ledger_that_cannot_be_read_stops_everything(bench, monkeypatch):
    monkeypatch.setenv("XAUTO", "live")
    bench.run()
    (bench.state / "xauto.json").write_text('{"slots": {"2026-12-15 15:3')
    assert bench.run(TUE + timedelta(minutes=16)) == "no ledger" and len(bench.x.posts) == 1
    assert "ledger cannot be read" in bench.chat.texts()[-1]


def test_a_second_run_at_the_same_time_steps_back(bench, monkeypatch):
    monkeypatch.setenv("XAUTO", "live")
    inner = []

    def make(kind, mode, sid):
        inner.append(bench.run())
        return story(kind)
    assert bench.run(make=make) == "posted" and inner == ["busy"] and len(bench.x.posts) == 1


def test_the_months_cap(bench, monkeypatch):
    monkeypatch.setenv("XAUTO", "live")
    monkeypatch.setenv("XAUTO_MONTH_CAP", "2")
    days = [at("2026-12-15", "15:31:00"), at("2026-12-16", "15:31:00"), at("2026-12-17", "15:31:00")]
    assert [bench.run(d) for d in days] == ["posted", "posted", "skipped"]
    assert "2 posts are used up" in bench.chat.texts()[-1] and len(bench.x.posts) == 2
    assert bench.run(at("2027-01-05", "15:31:00")) == "posted"  # a new month


def test_data_trouble_is_told_once_at_the_last_try(bench):
    make = raising(xf.Odd("Gold: 5 by one record, 7 by the other"))
    assert [bench.run(TUE + timedelta(minutes=m), make) for m in (0, 16)] == ["later", "later"] and bench.chat.got == []
    assert bench.run(TUE + timedelta(minutes=35), make) == "skipped"
    assert bench.chat.texts() == ["X, 2026-12-15 15:30 (Market depth): no post. Gold: 5 by one record, 7 by the other."]


def test_not_ready_is_asked_again_within_the_run(bench):
    tries = []

    def make(kind, mode, sid):
        tries.append(kind)
        if len(tries) < 3:
            raise xf.NotReady("pools.json is 21 minutes old")
        return story(kind)
    assert bench.run(make=make) == "draft" and len(tries) == 3


def test_an_error_of_our_own_is_no_post_and_a_line(bench):
    assert bench.run(TUE + timedelta(minutes=35), raising(ZeroDivisionError())) == "skipped"
    assert "An error in our own code (ZeroDivisionError)" in bench.chat.texts()[0]


def test_a_repeat_is_told_at_once_and_a_friday_without_a_mark_is_not(bench):
    assert bench.run(make=raising(xf.Repeat("barely moved since last time: CC 1 then, 1 now"))) == "skipped"
    assert "Barely moved" in bench.chat.texts()[0]
    assert bench.run(at("2026-12-18", "10:01:00"), raising(xf.Nothing("no token passed a mark this week"))) == "skipped"
    assert not any("New on Canton" in t for t in bench.chat.texts())


def test_friday_is_a_draft_even_when_live(bench, monkeypatch):
    monkeypatch.setenv("XAUTO", "live")
    assert bench.run(at("2026-12-18", "10:01:00")) == "draft" and bench.x.calls == []
    assert "never posted by itself" in bench.chat.texts()[0]


def test_the_poll_goes_out_as_a_poll_and_the_answer_follows_it(bench, monkeypatch, world):
    monkeypatch.setenv("XAUTO", "live")
    note = {"options": ["Canton Coin", "Gold", "Silver", "Solana"], "weekend": "2026-12-12"}
    assert bench.run(at("2026-12-15", "10:01:00"), lambda *_: story("question", poll=note["options"], note=note)) == "posted"
    assert bench.x.posts == [{"text": "question text", "poll": {"options": note["options"], "duration_minutes": 1380}}] and not bench.x.media
    ledger = xauto.Ledger(bench.state / "xauto.json")
    assert ledger.asked(date(2026, 12, 16), "live") == note and ledger.asked(date(2026, 12, 23), "live") is None
    ledger.put("2026-12-15 10:00", state="draft")
    assert ledger.asked(date(2026, 12, 16), "live") is None and ledger.asked(date(2026, 12, 16), "dry") == note


def test_the_video_goes_up_as_a_video(bench, monkeypatch):
    assert bench.run(at("2026-12-22", "10:01:00")) == "draft"
    method, fields, files = bench.chat.got[0]
    assert method == "sendVideo" and (fields["width"], fields["height"], fields["duration"]) == (1200, 1200, 11) and files["video"][2] == b"mp4"
    monkeypatch.setenv("XAUTO", "live")
    bench.state = bench.state.with_name("state2")
    assert bench.run(at("2026-12-22", "10:01:00")) == "posted" and bench.x.media["1000"]["ask"]["media_category"] == "tweet_video"


def test_what_was_said_before_is_remembered_by_mode(bench, monkeypatch):
    bench.run()
    dry = xauto.Ledger(bench.state / "xauto.json")
    assert dry.last("dry")("depth", "", "k") == 1.0 and dry.last("live")("depth", "", "k") is None  # readers never saw the draft
    assert dry.used("live", "hours")("EXAU") > 0 == dry.used("live", "hours")("EXAG")
    monkeypatch.setenv("XAUTO", "live")
    bench.run(at("2026-12-22", "15:31:00"), lambda *_: story(value=2.0))
    assert xauto.Ledger(bench.state / "xauto.json").last("live")("depth", "", "k") == 2.0


def test_a_skipped_slot_goes_out_once_more_on_the_owners_word(bench, monkeypatch):
    monkeypatch.setenv("XAUTO", "live")
    sid, late = "2026-12-15 15:30", TUE + timedelta(minutes=35)

    def broken(*_):
        raise xcards.Unfit("too small a tile")
    assert bench.run(late, draw=broken) == "skipped" and bench.x.posts == []
    hours = TUE + timedelta(hours=3)
    assert bench.run(hours) == "nothing due" and bench.x.posts == []  # by itself it never comes back
    assert bench.run(hours, draw=broken, again=sid) == "skipped" and "too small a tile" in bench.slots()[sid]["why"]
    assert bench.run(hours, again=sid) == "posted" and len(bench.x.posts) == 1
    assert bench.slots()[sid]["state"] == "posted" and "why" not in bench.slots()[sid]
    assert bench.run(hours, again=sid) == "not a skipped slot" and len(bench.x.posts) == 1


def test_again_is_for_a_slot_of_today_that_surely_gave_no_post(bench, monkeypatch):
    monkeypatch.setenv("XAUTO", "live")
    sid = "2026-12-15 15:30"
    assert bench.run(TUE - timedelta(hours=1), again=sid) == "not a slot of today"  # its time has not come
    assert bench.run(TUE, again=sid) == "not a skipped slot"  # not tried yet: the timer's own
    ledger = xauto.Ledger(bench.state / "xauto.json")
    for state in ("sending", "unknown", "posted", "failed", "refused", "draft"):
        ledger.put(sid, kind="depth", mode="live", state=state)
        assert bench.run(TUE + timedelta(hours=2), again=sid) == "not a skipped slot"
    ledger.put(sid, state="skipped")
    assert bench.run(TUE + timedelta(days=1), again=sid) == "not a slot of today"
    (bench.keys / "STOP").touch()
    assert bench.run(TUE + timedelta(hours=2), again=sid) == "off"
    assert bench.x.posts == [] and bench.built == []


def test_a_slot_nobody_ran_is_told_once(bench):
    bench.run(at("2026-12-15", "10:01:00"))
    assert bench.run(at("2026-12-16", "10:01:00")) == "draft"
    missed = [t for t in bench.chat.texts() if "There was no run at that time" in t]
    assert len(missed) == 1 and "2026-12-15 15:30 (Market depth)" in missed[0]
    bench.run(at("2026-12-16", "10:17:00"))
    assert len([t for t in bench.chat.texts() if "no run at that time" in t]) == 1


def test_switching_on_complains_about_nothing_before_it(bench, monkeypatch):
    monkeypatch.setenv("XAUTO", "off")
    bench.run(at("2026-12-15", "10:01:00"))
    monkeypatch.setenv("XAUTO", "dry")
    bench.run(at("2026-12-16", "10:01:00"))
    assert not any("no run" in t for t in bench.chat.texts())


def test_a_chat_that_fails_costs_the_draft_not_the_next(bench):
    bench.chat.ok = False
    assert bench.run() == "failed"
    bench.chat.ok = True
    assert bench.run(at("2026-12-16", "15:31:00")) == "draft"


def test_no_token_is_ever_logged(bench, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("XAUTO", "live")

    def leaky(token, method, fields, timeout=15, files=None):
        raise OSError(f"/bot{token}/{method} failed")
    bench.chat.__class__ = type("Leaky", (Chat,), {"__call__": lambda self, *a, **k: leaky(*a, **k)})
    bench.run()
    bench.x.on_post = lambda doc: (400, b'{"detail":"at-SECRET-2 is not a token"}')
    bench.run(at("2026-12-16", "15:31:00") + timedelta(minutes=35))
    text = caplog.text + json.dumps(bench.slots())
    assert "SECRET" not in text and "telegram: OSError" in text


def test_the_whole_road_from_the_data_to_x(tmp_path, keys, x, chat, world, monkeypatch):
    """No stand-in but X, the chat and the network: the real story, the real card."""
    monkeypatch.setenv("XAUTO", "live")
    monkeypatch.setattr(xauto.Run, "_icons", lambda self: {})
    real = xf.Data
    monkeypatch.setattr(xf, "Data", lambda now, api, state: real(datetime.fromtimestamp(T + 60, UTC), None, None, get=world.get))
    run = xauto.Run(tmp_path / "state", keys, None, at("2026-12-17", "15:31:00"), xauto.Owner(chat),
                    lambda path: xclient.XClient(path, http=x, now=lambda: 1_000.0, sleep=lambda s: None))
    assert run.go() == "posted"
    assert x.posts[0]["text"].startswith("Bitcoin orders on two Canton venues, within 1% of the price: $")
    assert Image.open(io.BytesIO(x.media["1000"]["blob"])).size == (1200, 1200)


# === the older draft, and the files around it ====================================

def test_the_older_draft_rests_only_while_this_runs(bench, monkeypatch):
    now = at("2026-12-15", "10:01:00")
    assert not xauto.on(bench.state, now)                                # never ran
    bench.run(now)
    assert xauto.on(bench.state, now + timedelta(hours=23)) and not xauto.on(bench.state, now + timedelta(hours=27))
    monkeypatch.setenv("XAUTO", "off")
    bench.run(now + timedelta(hours=1))
    assert not xauto.on(bench.state, now + timedelta(hours=1))
    (bench.state / "xauto.json").write_text("{")
    assert not xauto.on(bench.state, now)


def test_the_collector_asks_before_it_drafts(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTACT_CHAT_ID", "42")
    asked, built = [], []
    monkeypatch.setattr(collect.xpost, "due", lambda *a: asked.append(1) or False)
    c = collect.Collector.__new__(collect.Collector)
    c.state = tmp_path
    asyncio.run(c._x_morning([]))
    assert asked == [1]
    (tmp_path / "xauto.json").write_text(json.dumps({"seen": datetime.now(UTC).timestamp(), "mode": "dry"}))
    asyncio.run(c._x_morning([]))
    assert asked == [1] and built == []


def test_deploy_enables_it_once_and_never_turns_it_live():
    sh = (VENUES / "deploy" / "deploy.sh").read_text()
    unit = (VENUES / "deploy" / "canton-venues-xauto.service").read_text()
    assert "[venues,video]" in sh and "mkdir -p -m 700 /opt/canton-venues/x" in sh
    assert "is-enabled canton-venues-xauto.timer >/dev/null 2>&1 || { systemctl enable --now canton-venues-xauto.timer;" in sh
    code = [line for line in (sh + unit).splitlines() if not line.lstrip().startswith("#")]
    assert not any("XAUTO=live" in line for line in code)
    assert "--keys /opt/canton-venues/x" in unit
