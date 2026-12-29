"""Fixes from the 30 Nov 2026 audit of the collector and the venue adapters. One test (or a few) per fix,
each failing on the code before it: the tick-level ones run a whole collector tick on fake venues
(``test_accuracy_batch1._tick``), so each fix is checked where the collector wires it."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import sys
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import collect  # noqa: E402
import exec_history  # noqa: E402
import model as m  # noqa: E402
from test_accuracy_batch1 import INST, TEMPLE_CC_MID, _book, _tick, _Venue  # noqa: E402
from test_kora_venue_2026_11_23 import VOLUMES, _kora  # noqa: E402
from test_rocky_adapter import SPOT_INFO, TICKERS  # noqa: E402
from test_rocky_adapter import _adapter as _rocky_adapter  # noqa: E402
from test_temple_adapter import BOOK as TEMPLE_BOOK  # noqa: E402

from cantonvenues import PoolPartyPublicData, TempleAdapter, VenueRequestError  # noqa: E402
from cantonvenues.core.models import BookLevel, Instrument, Market, OrderBook, Ticker  # noqa: E402
from cantonvenues.venues import temple as temple_mod  # noqa: E402
from cantonvenues.venues.canborsa import CanborsaMarket, CanborsaTicker  # noqa: E402
from cantonvenues.venues.cantex_public import CantexPublicData  # noqa: E402
from cantonvenues.venues.kora import KoraAdapter, _when  # noqa: E402
from cantonvenues.venues.reserves import ReservePool  # noqa: E402

D = Decimal
SITE = Path(__file__).resolve().parents[1] / "examples" / "canton_venues" / "site"


def _row(out: dict, venue: str) -> dict:
    return next(v for v in out["venues"]["venues"] if v["id"] == venue)


def _keys(out: dict) -> list[str]:
    return [p["key"] for p in out["execution"]["pairs"]]


def _mock(routes: dict) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        for suffix, body in routes.items():
            if request.url.path.endswith(suffix):
                return httpx.Response(200, content=b"") if body == "" else httpx.Response(200, json=body)
        return httpx.Response(404, text="not found")
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# --- 1a. one pair that raises is left out, not the tick ------------------------------------------

def test_a_cc_pair_that_raises_is_left_out_and_named(tmp_path, monkeypatch):
    # 29 Nov 2026: one CC pair no venue could fill at $500K raised in the ladder and 14 ticks failed
    ladder = m.ladder

    def bad(pools, cc_usd, mid):
        if any(getattr(p, "to", None) == "CBTC" for p in pools.values()):
            raise ArithmeticError("no venue fills $500K")
        return ladder(pools, cc_usd, mid)
    monkeypatch.setattr(m, "ladder", bad)
    out = _tick(tmp_path, monkeypatch)
    assert "USDCX" in _keys(out) and "CBTC" not in _keys(out) and "CBTC:USD" in _keys(out)
    assert out["execution"]["pairs_failed"] == [{"key": "CBTC", "error": "ArithmeticError: no venue fills $500K"}]
    # each new field last (off_reference_limit from 4 Dec 2026), the bot notice after
    assert list(out["execution"])[-4:] == ["pairs_failed", "off_reference_limit", "not_read", "notice"]
    # and said in words wherever the list goes (29 Dec 2026)
    assert any(x["missing"] == "pairs" and "CBTC" in x["text"] for x in out["execution"]["not_read"])
    assert out["summary"]["status"] == "ok" and out["summary"]["pairs_failed"] == ["CBTC"]


def test_a_dollar_pair_that_raises_is_left_out_and_named(tmp_path, monkeypatch):
    usd_ladder = m.usd_ladder

    def bad(routes, price, cc_usd):
        if any(r.to == "CBTC" for rs in routes.routes.values() for r in rs):
            raise ValueError("bad book")
        return usd_ladder(routes, price, cc_usd)
    monkeypatch.setattr(m, "usd_ladder", bad)
    out = _tick(tmp_path, monkeypatch)
    assert "CBTC:USD" not in _keys(out) and "CBTC" in _keys(out)
    assert [p["key"] for p in out["execution"]["pairs_failed"]] == ["CBTC:USD"]
    assert out["summary"]["pairs_failed"] == ["CBTC:USD"]


def test_a_clean_tick_lists_no_failed_pair_and_no_failed_section(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch)
    assert out["execution"]["pairs_failed"] == []
    assert not {"pairs_failed", "sections_failed", "stale_feeds"} & set(out["summary"])


# --- 1b. one token or section that raises is left out, not the tick ------------------------------

def test_a_token_or_a_section_that_raises_is_left_out_and_named(tmp_path, monkeypatch):
    label = collect._label

    def bad_label(sym, books, ob):
        if sym == "CBTC":
            raise KeyError("CBTC")
        return label(sym, books, ob)
    scan = m.scan

    def bad_scan(books, cc_usd):
        if "USDCX" in books:
            raise ZeroDivisionError("a pool drained")
        return scan(books, cc_usd)

    def boom(*_a, **_k):
        raise RuntimeError("boom")

    async def aboom(*_a, **_k):
        raise RuntimeError("boom")
    monkeypatch.setattr(collect, "_label", bad_label)
    monkeypatch.setattr(m, "scan", bad_scan)
    monkeypatch.setattr(m, "route_order", boom)
    monkeypatch.setattr(collect.Collector, "_lp", boom)
    monkeypatch.setattr(collect.Collector, "_perps", aboom)
    out = _tick(tmp_path, monkeypatch)
    s = out["summary"]
    assert s["status"] == "ok"
    assert set(s["sections_failed"]) == {"tokens:CBTC", "premium:CBTC", "scan:USDCX", "paper", "lp", "perps"}
    keys = {t["key"] for t in out["tokens"]["tokens"]}
    assert "CBTC" not in keys and {"EXAG", "USDCX"} <= keys
    assert "CBTC" not in {a["key"] for a in out["premium"]["assets"]}
    # a section that failed keeps its file as it was (none yet here); the others are written
    assert "lp" not in out and "perps" not in out and {"venues", "pools", "scan", "exit"} <= set(out)
    assert out["desk"]["router"]["n"] == 0  # the desk that failed is put back as it was


# --- 1c. alerts and posts after the data files never keep the heartbeat back ---------------------

def test_alerts_and_posts_that_raise_still_write_the_heartbeat(tmp_path, monkeypatch):
    async def aboom(*_a, **_k):
        raise RuntimeError("telegram down")
    monkeypatch.setattr(collect.Collector, "_alerts", aboom)
    monkeypatch.setattr(collect.Collector, "_morning", aboom)
    out = _tick(tmp_path, monkeypatch)
    assert out["summary"]["status"] == "ok" and out["summary"]["sections_failed"] == ["alerts", "channel_post"]


# --- 1d. crossover_usd with a venue that cannot fill ---------------------------------------------

def test_crossover_skips_a_row_where_a_venue_has_no_figure():
    rows = [{"side": "sell", "size_usd": 100, "out": {"cantex": 0.5, "tradecraft": None}, "out_net": {}},
            {"side": "sell", "size_usd": 1000, "out": {"cantex": 0.5, "tradecraft": 1.0}, "out_net": {}}]
    assert m.crossover_usd(rows, "sell", "cantex", "tradecraft") == []  # raised InvalidOperation
    rows += [{"side": "sell", "size_usd": 10_000, "out": {"cantex": 2.0, "tradecraft": 1.0}, "out_net": {}}]
    assert len(m.crossover_usd(rows, "sell", "cantex", "tradecraft")) == 1


# --- 1e. the paper router compares only venues that fill ------------------------------------------

def _pool(venue: str, cc: str, tok: str) -> m.VenuePool:
    cc, tok, fee = D(cc), D(tok), D("0.003")
    return m.VenuePool(venue, "USDCx", cc, tok, fee, D("0.9"), m.FORMULAS["cantex"](cc, tok, fee), "cantex", fee)


def test_route_order_books_no_fill_when_the_runner_up_cannot_fill():
    thin = m.CCBook("temple", "USDCx", m.BookVenue("temple", "CC/USDCx", ((D("0.1219"), D(10)),),
                                                   ((D("0.1221"), D(10)),), D(1), D("0.00025")))
    pools = {"cantex": _pool("cantex", "1600000", "196000"), "temple": thin}
    # $1K of CC against 10 CC of bids: the book returns 0, and the "extra" was nearly the whole order
    assert m.route_order(pools, "sell", 1000, D("0.1225"), D("0.1225")) is None
    pools["tradecraft"] = _pool("tradecraft", "6000000", "735000")
    fill = m.route_order(pools, "sell", 1000, D("0.1225"), D("0.1225"))
    assert {fill["venue"], fill["other"]} == {"cantex", "tradecraft"} and fill["extra_usd"] < 10


# --- 1f. a failed tick whose error cannot be written does not end the process --------------------

def test_the_failure_handler_survives_a_full_disk(tmp_path, monkeypatch):
    class Failing:
        def __init__(self, out, state=None):
            self.api, self.fail_times, self.last_error = out / "api" / "v1", [], None

        async def start(self):
            pass

        async def stop(self):
            pass

        async def tick(self):
            raise RuntimeError("bad tick")

    def full(*_a, **_k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(collect, "Collector", Failing)
    monkeypatch.setattr(collect, "write_json", full)
    monkeypatch.setattr(sys, "argv", ["collect.py", "--out", str(tmp_path), "--once"])
    asyncio.run(collect.main())  # the OSError left the loop and the process exited


# --- 2. a time limit per venue read, and a warning on a long tick --------------------------------

async def _hang(*_a, **_k):
    await asyncio.sleep(3)
    return []


def test_a_venue_that_hangs_is_left_out_within_its_limit(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(collect, "READ_S", 0.3, raising=False)
    monkeypatch.setattr(collect, "TICK_WARN_S", 0, raising=False)
    kora = _kora()
    kora.reads["markets"] = _hang
    began = time.monotonic()
    out = _tick(tmp_path, monkeypatch, optional={"kora": kora})
    assert time.monotonic() - began < 2.5
    assert _row(out, "kora")["status"] == "down" and out["summary"]["status"] == "ok"
    assert "kora: no answer within 0.3 s" in caplog.text
    assert "took" in caplog.text and "the next one starts late" in caplog.text


def test_temple_books_that_hang_leave_temple_out_and_say_why(tmp_path, monkeypatch):
    monkeypatch.setattr(collect, "TEMPLE_READ_S", 0.3, raising=False)
    temple = _Venue(tickers=[SimpleNamespace(symbol="CC/USDCx")], order_book=_hang,
                    settled_volume={"markets": [], "total_volume_usd": "0"})
    out = _tick(tmp_path, monkeypatch, optional={"temple": temple})
    s = out["summary"]
    assert s["status"] == "ok" and s["temple_cc_book"] is False
    assert "no answer within 0.3 s" in s["temple_error"]


def test_a_core_venue_that_hangs_is_left_out(tmp_path, monkeypatch):
    monkeypatch.setattr(collect, "CORE_READ_S", 0.3, raising=False)
    slow = _Venue(pool_states=_hang, pools=[])
    # the harness sets ``tradecraft`` after building the collector: this keeps the slow one in its place
    monkeypatch.setattr(collect.Collector, "tradecraft", property(lambda self: slow, lambda self, v: None),
                        raising=False)
    began = time.monotonic()
    out = _tick(tmp_path, monkeypatch)
    assert time.monotonic() - began < 2.5
    assert out["summary"]["status"] == "ok" and "tradecraft" in out["summary"]["down_since"]
    assert _row(out, "tradecraft")["status"] == "down"


def test_a_venue_that_will_not_connect_is_tried_once_a_tick(tmp_path, monkeypatch):
    tries = []

    class Down(_Venue):
        async def connect(self):
            tries.append(1)
            raise ConnectionError("refused")
    _tick(tmp_path, monkeypatch, optional={"rocky": Down(markets=[])})
    assert len(tries) == 1  # each try may take its whole limit: Rocky was asked for twice, now three times


# --- 3. Rocky: unknown, not $0; a market with candles and no ticker row counts -------------------

ROCKY_MARKETS = [SimpleNamespace(symbol="CBTC-USDCX", base="CBTC", quote="USDCx"),
                 SimpleNamespace(symbol="CC-USDCX", base="CC", quote="USDCx")]


def _rocky(tickers, candles=None, cc_book=None, cbtc_book=None) -> _Venue:
    books = {"CBTC-USDCX": cbtc_book or _book("CBTC-USDCX", "83690", "0.5", "1"),
             "CC-USDCX": cc_book or _book("CC-USDCX", TEMPLE_CC_MID, "1000", "0.00001")}
    reads = {"markets": ROCKY_MARKETS, "tickers": tickers, "order_book": lambda s, *_: books[s]}
    if candles is not None:
        reads["volume_candles"] = lambda s, *_: candles.get(s, [])
    return _Venue(**reads)


def _candle(quote_volume: str, close: str) -> dict:
    return {"t": int(time.time()) - 3600, "quote_volume": D(quote_volume), "trades": 3, "close": D(close)}


def test_rocky_with_no_candle_and_a_zero_ticker_is_unknown_not_zero(tmp_path, monkeypatch):
    # 30 Nov 2026: the ticker read "0" on every market and left CC-USDCX out; candles an hour stale
    rocky = _rocky([SimpleNamespace(symbol="CBTC-USDCX", turnover_24h=D(0), last_price=D("83690"))])
    out = _tick(tmp_path, monkeypatch, optional={"rocky": rocky})
    row = _row(out, "rocky")
    assert row["status"] == "priced" and row["volume_24h_usd"] is None  # was 0.0


def test_rocky_counts_a_market_with_candles_and_no_ticker_row(tmp_path, monkeypatch):
    candles = {"CBTC-USDCX": [_candle("1000", "83690")], "CC-USDCX": [_candle("50", "0.1172")]}
    rocky = _rocky([SimpleNamespace(symbol="CBTC-USDCX", turnover_24h=D(0), last_price=D("83690"))], candles)
    out = _tick(tmp_path, monkeypatch, optional={"rocky": rocky})
    row = _row(out, "rocky")
    assert row["volume_24h_usd"] == pytest.approx(1050) and row["markets_24h_usd"]["CC-USDCX"] == pytest.approx(50)
    assert "volume_partial" not in row
    assert out["summary"]["cc_24h"]["venues"]["rocky"] == pytest.approx(50)


def test_rocky_total_without_a_markets_figure_says_it_is_partial(tmp_path, monkeypatch):
    candles = {"CBTC-USDCX": [_candle("1000", "83690")]}  # CC-USDCX: no candle, no ticker row
    rocky = _rocky([SimpleNamespace(symbol="CBTC-USDCX", turnover_24h=D(0), last_price=D("83690"))], candles)
    out = _tick(tmp_path, monkeypatch, optional={"rocky": rocky})
    row = _row(out, "rocky")
    assert row["volume_24h_usd"] == pytest.approx(1000)
    assert row["volume_partial"] is True and row["volume_missing_markets"] == ["CC-USDCX"]
    assert list(row)[-2:] == ["volume_partial", "volume_missing_markets"]


async def test_rocky_adapter_refuses_an_empty_spot_body_and_a_missing_figure_is_none():
    async with _rocky_adapter({"/api/v3/exchangeInfo": SPOT_INFO, "/api/v3/ticker/24hr": ""}) as rocky:
        with pytest.raises(VenueRequestError, match="empty body"):  # read as [], Rocky published $0
            await rocky.tickers()
    row = {k: v for k, v in TICKERS[0].items() if k != "quoteVolume"}
    async with _rocky_adapter({"/api/v3/exchangeInfo": SPOT_INFO, "/api/v3/ticker/24hr": [row]}) as rocky:
        (t,) = await rocky.tickers()
    assert t.turnover_24h is None and t.last_price == D("84544.4")
    klines = [[1793163600000, "80966.8", "80966.8", "80873.91", "80873.91", "0.0352", 1793167199999,
               "2847.875733", 48, "0", "0", "0"]]
    async with _rocky_adapter({"/api/v3/exchangeInfo": SPOT_INFO, "/api/v3/klines": klines}) as rocky:
        (c,) = await rocky.volume_candles("CBTC-USDCX")
    assert c["close"] == D("80873.91") and c["quote_volume"] == D("2847.875733")


# --- 4. books sorted, merged and cleaned where they are built; crossed books refused -------------

def test_an_order_book_is_sorted_best_first_and_cleaned():
    lv = lambda p, q: BookLevel(D(p), D(q))  # noqa: E731
    book = OrderBook("X", datetime.now(UTC), (lv("99", "1"), lv("100", "2"), lv("99", "3"), lv("98", "0")),
                     (lv("102", "1"), lv("101", "1"), lv("0", "5"), lv("101", "4")))
    assert [(b.price, b.size) for b in book.bids] == [(D(100), D(2)), (D(99), D(4))]
    assert [(a.price, a.size) for a in book.asks] == [(D(101), D(5)), (D(102), D(1))]
    assert book.best_bid.price == D(100) and book.mid_price == D("100.5")


def _crossed(symbol: str, mid: str, size: str, tick: str) -> OrderBook:
    ok = _book(symbol, mid, size, tick)
    shift = D(tick) * 5  # every bid 5 ticks up: the best bid stands above the best ask
    return OrderBook(symbol, ok.timestamp, tuple(BookLevel(b.price + shift, b.size) for b in ok.bids), ok.asks)


def test_a_crossed_rocky_book_is_no_market(tmp_path, monkeypatch):
    rocky = _rocky([SimpleNamespace(symbol="CBTC-USDCX", turnover_24h=D(1), last_price=D("83690"))],
                   cbtc_book=_crossed("CBTC-USDCX", "83690", "0.5", "1"))
    out = _tick(tmp_path, monkeypatch, optional={"rocky": rocky})
    cbtc = next(t for t in out["tokens"]["tokens"] if t["key"] == "CBTC")
    assert "rocky" not in cbtc["venues"]
    assert "CBTC-USDCX" not in (out["pools"]["books"].get("CBTC") or {})


def test_a_crossed_ekiden_book_measures_no_depth(tmp_path, monkeypatch):
    xag = Ticker("XAG-USDCx", D("56.11"), D("56.10"), D("56.12"), D(10), D(100), D(5600), D(0), None,
                 BookLevel(D("56.11"), D(1)), BookLevel(D("56.13"), D(1)))
    ekiden = _Venue(tickers=[xag], order_book=lambda *_: _crossed("XAG-USDCx", "56.12", "10", "0.01"))
    out = _tick(tmp_path, monkeypatch, optional={"ekiden": ekiden})
    row = next(p for p in out["perps"]["markets"] if p["venue"] == "ekiden")
    assert row["depth_1pct_usd"] is None


async def test_a_temple_book_whose_levels_lost_a_field_raises():
    book = copy.deepcopy(TEMPLE_BOOK)
    for side in ("bids", "asks"):
        for lv in book["orderbook"][side]:
            lv["qty"] = lv.pop("quantity")  # a renamed field read as 0 on every level: an empty book
    t = TempleAdapter(api_key="k", client=_mock({"/api/v1/market/orderbook": book}))
    with pytest.raises(ValueError, match="lacks a price or a size"):
        await t.order_book("CC/USDCx")


# --- 5. Rocky's CC-USDCX book joins the CC comparisons ------------------------------------------

def test_rocky_cc_book_joins_cc_usdcx_and_the_cc_price(tmp_path, monkeypatch):
    rocky = _rocky([SimpleNamespace(symbol="CBTC-USDCX", turnover_24h=D(1), last_price=D("83690"))],
                   cc_book=_book("CC-USDCX", TEMPLE_CC_MID, "20000", "0.00001"))
    out = _tick(tmp_path, monkeypatch, optional={"rocky": rocky})
    assert out["pools"]["books"]["CC"]["CC-USDCX"]["venue"] == "rocky"
    cc = next(p for p in out["execution"]["pairs"] if p["key"] == "USDCX")
    assert "rocky" in cc["venues"] and cc["books"]["rocky"]["market"] == "CC-USDCX"
    assert "rocky" in next(a for a in out["premium"]["assets"] if a["key"] == "CC")["premium_by_venue"]
    # deep enough within 1% for a two-swap route: CC to USDCx on it, then its CBTC-USDCX book
    assert "rocky" in next(p for p in out["execution"]["pairs"] if p["key"] == "CBTC")["venues"]
    assert "rocky-cc-book" in {s["id"] for s in out["history"]["steps"]}
    assert abs(out["summary"]["cc_usd"] / float(TEMPLE_CC_MID) - 1) < 3e-4


def test_a_thin_rocky_cc_book_is_asked_directly_but_carries_no_two_swap_route(tmp_path, monkeypatch):
    rocky = _rocky([SimpleNamespace(symbol="CBTC-USDCX", turnover_24h=D(1), last_price=D("83690"))],
                   cc_book=_book("CC-USDCX", TEMPLE_CC_MID, "1", "0.00001"))  # about $14 within 1%
    out = _tick(tmp_path, monkeypatch, optional={"rocky": rocky})
    cc = next(p for p in out["execution"]["pairs"] if p["key"] == "USDCX")
    assert "rocky" in cc["venues"]
    big = next(r for r in cc["rows"] if r["side"] == "sell" and r["size_usd"] == 1000)
    assert big["out"]["rocky"] is None  # cannot fill, never a number
    assert "rocky" not in next(p for p in out["execution"]["pairs"] if p["key"] == "CBTC")["venues"]


# --- 6. perp funding with its period, and per hour ------------------------------------------------

def test_perp_funding_carries_its_period_and_an_hourly_figure(tmp_path, monkeypatch):
    xag = Ticker("XAG-USDCx", D("56.11"), D("56.10"), D("56.12"), D(10), D(100), D(5600), D("0.0000020833"), None,
                 BookLevel(D("56.11"), D(1)), BookLevel(D("56.13"), D(1)))
    mk = Market("XAG-USDCx", "XAG", "USDCx", True, D("0.01"), D("0.01"), D("0.01"), D(1), D(20), 10)
    ekiden = _Venue(tickers=[xag], markets=[mk], order_book=lambda *_: _book("XAG-USDCx", "56.12", "10", "0.01"))

    canborsa = _Venue(markets=[CanborsaMarket("cc/usdcx", "cc", "usdcx", ("usdcx",), D("0.00055"), D("0.00055"),
                                              D(5), D(10), D(50000), 1, D(100))],
                      tickers=[CanborsaTicker("cc/usdcx", "cc", "usdcx", D("0.1175"), D("0.1175"), D("0.1174"),
                                              D("0.1176"), D(0), 0, D(0), D("0.0000239"), 1, None)])
    out = _tick(tmp_path, monkeypatch, optional={"ekiden": ekiden, "canborsa": canborsa})
    rows = {p["venue"]: p for p in out["perps"]["markets"]}
    ek, cb = rows["ekiden"], rows["canborsa"]
    assert ek["funding_rate"] == pytest.approx(2.08e-06, abs=1e-8)  # unchanged: per its own 10 minutes
    assert ek["funding_interval_s"] == 600 and ek["funding_rate_1h"] == pytest.approx(0.0000125, rel=1e-3)
    assert cb["funding_interval_s"] == 3600 and cb["funding_rate_1h"] == pytest.approx(cb["funding_rate"])
    # new fields go at the end, after the ones bots already read
    assert list(ek)[-3:] == ["funding_interval_s", "funding_rate_1h", "category"]


def test_an_unknown_funding_period_is_null(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch)  # the harness's Ekiden has no markets read: its period is unknown
    ek = next(p for p in out["perps"]["markets"] if p["venue"] == "ekiden")
    assert ek["funding_interval_s"] is None and ek["funding_rate_1h"] is None


def test_the_perps_table_shows_funding_per_hour():
    html = (SITE / "index.html").read_text()
    assert "Funding / 1h</th>" in html and "pct(x.funding_rate_1h, 4)" in html
    assert "pct(x.funding_rate, 4)" not in html


# --- 7. a frozen feed or book is a failed read ----------------------------------------------------

def _pp(sym_a, sym_b, ra, rb) -> ReservePool:
    ida = "Amulet" if sym_a == "CC" else INST[sym_a].id
    return ReservePool("poolparty", f"pp-{sym_a}-{sym_b}", sym_a, sym_b, Instrument("", ida),
                       Instrument("", INST[sym_b].id), D(ra), D(rb), D("0.003"), "test")


def _poolparty(as_of: datetime | None, volume: dict) -> _Venue:
    pp = _Venue(pools=[_pp("CC", "USDC.B", "400000", "46880"), _pp("CBTC", "USDC.B", "0.5", "41850")],
                volume=volume)
    pp.as_of = {"tvl": as_of, "volume": as_of}
    return pp


def test_a_frozen_pool_party_feed_reads_down_not_priced_at_zero(tmp_path, monkeypatch):
    frozen = datetime(2026, 11, 2, 6, 26, 5, tzinfo=UTC)  # both routes' asOf on 30 Nov 2026
    out = _tick(tmp_path, monkeypatch, optional={"poolparty": _poolparty(frozen, {})})
    row = _row(out, "poolparty")
    assert row["status"] == "down" and row["volume_24h_usd"] is None  # was priced, $0.00
    assert out["summary"]["stale_feeds"] == {"poolparty": int(frozen.timestamp())}
    assert not [p for p in out["lp"]["pools"] if p["venue"] == "poolparty"]  # its reserves are no live liquidity
    assert not [p for p in out["lp"]["other_pools"] if p["venue"] == "poolparty"]
    assert all("poolparty" not in t["venues"] for t in out["tokens"]["tokens"])


def test_a_live_pool_party_feed_with_no_volume_figure_is_unknown_not_zero(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch, optional={"poolparty": _poolparty(datetime.now(UTC), {})})
    row = _row(out, "poolparty")
    assert row["status"] == "priced" and row["volume_24h_usd"] is None  # was 0.0
    lp = next(p for p in out["lp"]["pools"] if p["venue"] == "poolparty")
    assert lp["volume_24h_usd"] is None and lp["fee_apr"] is None


async def test_pool_party_adapter_keeps_the_feeds_time_and_skips_an_empty_volume():
    tvl = {"asOf": "2026-11-02T06:26:05.327Z", "pools": {"Amulet-USDCx": {"Amulet": "100", "USDCx": "12"}}}
    vol = {"asOf": "2026-11-02T06:26:05.327Z", "period": "24h",
           "perPool": {"Amulet-USDCx": {"volume": {}, "fees": {}}, "Amulet-CBTC": {"volume": {"Amulet": "5"}}}}
    async with PoolPartyPublicData(client=_mock({"/tvl": tvl, "/volume": vol})) as pp:
        await pp.pools()
        got = await pp.volume()
        assert pp.as_of["tvl"] == pp.as_of["volume"] == datetime(2026, 11, 2, 6, 26, 5, 327000, tzinfo=UTC)
    assert got == {"Amulet-CBTC": {"Amulet": D(5)}}  # the empty one is no figure, not 0
    async with PoolPartyPublicData(client=_mock({"/tvl": tvl, "/volume": {"asOf": "x", "data": {}}})) as pp:
        with pytest.raises(VenueRequestError, match="no perPool map"):  # read as {}: a venue with no volume
            await pp.volume()


async def test_pool_party_adapter_refuses_a_changed_envelope():
    with pytest.raises(VenueRequestError, match="no pools map"):
        async with PoolPartyPublicData(client=_mock({"/tvl": {"data": {"pools": {}}}})):
            pass


def test_a_book_stamped_long_ago_is_left_out_and_named(tmp_path, monkeypatch):
    kora = _kora()
    old = _book("CC-USDCx", TEMPLE_CC_MID, "20000", "0.00001")
    kora.reads["order_book"] = lambda s, *_: (OrderBook(s, datetime.now(UTC) - timedelta(minutes=20), old.bids, old.asks)
                                              if s == "CC-USDCx" else _kora().reads["order_book"](s))
    out = _tick(tmp_path, monkeypatch, optional={"kora": kora})
    assert "CC-USDCx" not in out["pools"]["books"]["CC"]  # the frozen CC book is in no comparison
    assert "kora" not in next(p for p in out["execution"]["pairs"] if p["key"] == "USDCX")["venues"]
    assert set(out["summary"]["stale_feeds"]) == {"kora:CC-USDCx"}
    assert _row(out, "kora")["status"] == "priced"  # its other books still read


# --- 8. a venue total that leaves markets out says so --------------------------------------------

def test_kora_total_without_a_stale_market_says_it_is_partial(tmp_path, monkeypatch):
    kora = _kora()
    kora.reads["volumes_usd"] = {**VOLUMES, "CC-USDCx": {"usd": None, "stale": True, "as_of": None}}
    out = _tick(tmp_path, monkeypatch, optional={"kora": kora})
    row = _row(out, "kora")
    assert row["volume_24h_usd"] == pytest.approx(1636661 + 1956540)  # the fresh ones, as before
    assert row["volume_partial"] is True and row["volume_missing_markets"] == ["CC-USDCx"]
    assert list(row)[-2:] == ["volume_partial", "volume_missing_markets"]
    assert "volume_partial" not in _row(_tick(tmp_path / "b", monkeypatch, optional={"kora": _kora()}), "kora")


def test_kora_market_with_no_figure_and_no_trade_counts_zero_not_missing(tmp_path, monkeypatch):
    """eXAU-trUSD (3 Dec 2026): listed ~12:09 UTC, its ticker carries no volume, its trade list is empty.
    The total was whole and read as partial for it."""
    kora = _kora()
    kora.reads["volumes_usd"] = {**VOLUMES, "eXAU-trUSD": {"usd": None, "stale": False, "as_of": None}}
    asked: list = []
    kora.reads["newest_trade_at"] = lambda s: asked.append(s)  # an empty trade list: never traded
    row = _row(_tick(tmp_path, monkeypatch, optional={"kora": kora}), "kora")
    assert asked == ["eXAU-trUSD"]  # only the market with no figure is asked
    assert row["volume_24h_usd"] == pytest.approx(1636661 + 32474 + 1956540)
    assert row["markets_24h_usd"]["eXAU-trUSD"] == 0.0
    assert "volume_partial" not in row and "volume_missing_markets" not in row


def test_kora_market_with_no_figure_stays_missing_unless_its_trades_say_none_in_a_day(tmp_path, monkeypatch):
    def run(name, last, stale=False):
        kora = _kora()
        kora.reads["volumes_usd"] = {**VOLUMES, "eXAU-trUSD": {"usd": None, "stale": stale, "as_of": None}}
        kora.reads["newest_trade_at"] = last
        return _row(_tick(tmp_path / name, monkeypatch, optional={"kora": kora}), "kora")

    def fails(_s):
        raise ValueError("trades unreadable")
    hours_ago = lambda h: lambda _s: datetime.now(UTC) - timedelta(hours=h)  # noqa: E731
    assert run("old", hours_ago(30))["markets_24h_usd"]["eXAU-trUSD"] == 0.0  # last traded 30 h ago
    for name, last, stale in (("recent", hours_ago(2), False),  # traded today: its volume is unknown
                              ("unread", fails, False),  # the trade list did not read
                              ("stale", lambda _s: None, True)):  # Kora calls its own figure stale
        row = run(name, last, stale)
        assert row["volume_partial"] is True and row["volume_missing_markets"] == ["eXAU-trUSD"], name
        assert "eXAU-trUSD" not in row["markets_24h_usd"], name


def test_tradecraft_total_without_a_pools_figure_says_it_is_partial(tmp_path):
    c = collect.Collector(tmp_path)
    asyncio.run(c.http.aclose())
    now = int(time.time())
    c.slow.update(tc_volume={"pool-a": 1000.0}, tc_missing=["pool-b"])
    c.sources["tc_volume"] = now - 600  # the last read where every pool had a figure, 10 min ago
    row = next(v for v in c._venues(None, None, [], now)["venues"] if v["id"] == "tradecraft")
    assert row["volume_24h_usd"] == 1000.0 and row["volume_partial"] is True
    assert row["volume_missing_markets"] == ["pool-b"]


# --- 9. best-execution history says which venues were read --------------------------------------

def test_execution_history_records_the_venues_read():
    line = exec_history.sample(1_796_000_000, [], {}, read=["tradecraft", "cantex"])
    assert list(line)[-1] == "read" and line["read"] == ["cantex", "tradecraft"]
    assert "read" not in exec_history.sample(1_796_000_000, [], {})


def _exec_line(tmp_path) -> dict:
    (path,) = (tmp_path / "www-state" / "exec").glob("*.jsonl")
    return json.loads(path.read_text().splitlines()[-1])


def test_a_tick_records_temple_as_read_only_when_its_books_were(tmp_path, monkeypatch):
    _tick(tmp_path / "a", monkeypatch)
    assert _exec_line(tmp_path / "a")["read"] == ["cantex", "ekiden", "temple", "tradecraft"]
    temple = _Venue(tickers=[], settled_volume={"markets": [], "total_volume_usd": "0"})
    temple.has_key = False  # connected for its settled volume, no book read
    _tick(tmp_path / "b", monkeypatch, optional={"temple": temple})
    assert _exec_line(tmp_path / "b")["read"] == ["cantex", "ekiden", "tradecraft"]


# --- 10. Temple: available_quantity against quantity, logged once --------------------------------

async def test_temple_logs_once_how_far_available_quantity_is_from_quantity(monkeypatch, caplog):
    monkeypatch.setattr(temple_mod, "_QTY_LOGGED", False, raising=False)
    caplog.set_level(logging.INFO, logger="cantonvenues")
    book = copy.deepcopy(TEMPLE_BOOK)
    book["orderbook"]["asks"][0]["available_quantity"] = 3000  # quantity 4000
    t = TempleAdapter(api_key="k", client=_mock({"/api/v1/market/orderbook": book}))
    got = await t.order_book("CC/USDCx")
    await t.order_book("CC/USDCx")
    assert got.asks[0].size == D(4000)  # which field is read is not changed blind
    lines = [r.getMessage() for r in caplog.records if "available_quantity" in r.getMessage()]
    assert len(lines) == 1 and "1 of 2 levels" in lines[0] and "summed 1000" in lines[0]


# --- 11. small ones -------------------------------------------------------------------------------

def test_kora_time_keeps_a_non_utc_offset():
    assert _when("2026-11-30T15:21:47.123456789+01:00") == datetime(2026, 11, 30, 14, 21, 47, 123456, tzinfo=UTC)
    assert _when("2026-11-30T15:21:47.275783487Z") == datetime(2026, 11, 30, 15, 21, 47, 275783, tzinfo=UTC)


async def test_kora_ticker_without_its_volume_has_none_not_zero():
    raw = {"tickers": [{"market": "CC-USDCx", "last": "0.0739", "volume": None}]}
    kora = KoraAdapter(client=_mock({"/exchange/tickers": raw}))
    (t,) = await kora.tickers()
    assert t.turnover_24h is None and t.volume_24h is None and t.last_price == D("0.0739")


async def test_temple_ticker_without_a_figure_has_none_not_zero():
    raw = {"count": 1, "tickers": [{"symbol": "CC/USDCx", "last_price": 0.12301}]}
    t = TempleAdapter(api_key="k", client=_mock({"/api/v1/market/ticker": raw}))
    (tk,) = await t.tickers()
    assert tk.turnover_24h is None and tk.volume_24h is None and tk.last_price == D("0.12301")


async def test_cantex_token_list_refuses_a_changed_envelope():
    cx = CantexPublicData(client=_mock({"/tokens/info": {"data": {"tokens": []}}}))
    with pytest.raises(VenueRequestError, match="no tokens list"):  # read as [], every pool lost its name
        await cx.tokens()


def test_an_empty_token_list_does_not_replace_the_last_good_one(tmp_path):
    c = collect.Collector(tmp_path)
    asyncio.run(c.http.aclose())
    good = [{"instrument_admin": "a::1", "instrument_id": "X", "instrument_symbol": "X"}]
    c.slow["tokens_info"] = good
    c.supply = {"t": int(time.time()), "supply": {}}
    c.cantex = _Venue(tokens=[])
    c.optional = {}

    async def nothing(*_a, **_k):
        raise ConnectionError("not in this test")
    c._json = nothing
    asyncio.run(c._refresh_slow([], []))
    assert c.slow["tokens_info"] == good


def test_sources_names_temples_fee_as_the_site_uses_it():
    text = (Path(__file__).resolve().parents[1] / "SOURCES.md").read_text()
    assert "**Fees:** taker 2.5 bps, maker 1.25 bps" in text and "**Fees:** taker 1 bp" not in text
