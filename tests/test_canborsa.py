"""Canborsa: the adapter against its public sources (the open API's tickers, the web app's REST and its
socket.io stream, served locally), a collector tick that lists its perps, and its venue page."""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import venue_pages as vp  # noqa: E402
from test_accuracy_batch1 import _tick, _Venue  # noqa: E402
from test_venue_pages import data  # noqa: E402

from cantonvenues.venues.canborsa import (  # noqa: E402
    CanborsaMarket, CanborsaPrice, CanborsaPublicData, CanborsaTicker)

D = Decimal


def _market(base, quote, short, vol):
    return {"id": 1, "baseTicker": base, "quoteTicker": quote, "collateralTickers": [quote, "cc"],
            "isShort": short, "openingFee": "0.00055", "closingFee": "0.00055", "liquidationFee": "0.005",
            "volume30d": vol, "maxLeverage": "5", "minAmountUSD": "10", "maxAmountUSD": "50000",
            "settlementPeriodInHours": 1}


def _rest(markets, funding):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/perpetuals/markets"):
            return httpx.Response(200, json=markets)
        if req.url.path.endswith("/perpetuals/funding-rates"):
            return httpx.Response(200, json=funding)
        return httpx.Response(404)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_each_market_is_kept_once_with_its_volume_counted_once():
    # the venue lists every market twice, long and short, with the same 30-day volume on both rows
    rows = [_market("cc", "usdcx", False, "6313715.6"), _market("cc", "usdcx", True, "6313715.6"),
            _market("BTC", "USDCx", False, "241596.5"), _market("btc", "usdcx", True, "241596.5"),
            {"baseTicker": "bad"}]  # a row that will not parse is left out, not the venue
    funding = {"cc/usdcx": {"rate": "0.0000239", "annualRate": "0.2095"}, "btc/usdcx": {"rate": "NaN"}}
    async with CanborsaPublicData(client=_rest(rows, funding)) as c:
        ms = await c.markets()
        assert [m.symbol for m in ms] == ["cc/usdcx", "btc/usdcx"]
        assert sum(m.volume_30d for m in ms) == D("6555312.1")
        assert ms[0].max_usd == D(50000) and ms[0].funding_hours == 1 and ms[0].collateral == ("usdcx", "cc")
        assert await c.funding_rates() == {"cc/usdcx": D("0.0000239")}  # a NaN rate is no rate


async def test_tickers_come_from_the_open_api_one_row_per_market():
    rows = [{"symbol": "cc/usdcx", "baseTicker": "cc", "quoteTicker": "usdcx", "price": "0.0766", "indexPrice": "0.0765",
             "bid": "0.0765", "ask": "0.0767", "volume24hUsd": "3576.5", "trades24h": 11, "openInterestUsd": "6158.2",
             "fundingRate": "0.0000239", "settlementPeriodInHours": 1, "timestamp": 1797877710692},
            {"symbol": "eur/usdc", "baseTicker": "eur", "quoteTicker": "usdc", "price": None, "volume24hUsd": "0",
             "openInterestUsd": "0"},  # no price: not a market we can read
            {"baseTicker": "bad"}]  # a row that will not parse is left out, not the venue
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, json=rows) if req.url.path == "/api/open/v1/perpetuals/tickers" \
            else httpx.Response(404)
    c = CanborsaPublicData(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    ts = await c.tickers()
    assert seen == ["/api/open/v1/perpetuals/tickers"] and [t.symbol for t in ts] == ["cc/usdcx"]
    t = ts[0]
    assert (t.price, t.index, t.bid, t.ask) == (D("0.0766"), D("0.0765"), D("0.0765"), D("0.0767"))
    assert t.volume_24h_usd == D("3576.5") and t.open_interest_usd == D("6158.2") and t.trades_24h == 11
    assert t.funding_rate == D("0.0000239") and t.funding_hours == 1


async def test_a_venue_with_no_market_listed_is_not_read():
    with pytest.raises(Exception, match="no perp market"):
        async with CanborsaPublicData(client=_rest([], {})):
            pass


@pytest.fixture
async def socket_server():
    """A socket.io server speaking what the venue's does (engine.io v4 over a websocket): open, the
    namespace join, a ping, then each subscription answered. It records what the client sent."""
    sent: list[str] = []
    pushes: list[str] = []

    async def ws_handler(request):
        if request.headers.get("Origin") != "https://app.canborsa.com":
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_str('0{"sid":"a","upgrades":[],"pingInterval":25000,"pingTimeout":20000}')
        async for msg in ws:
            sent.append(msg.data)
            if msg.data == "40":
                await ws.send_str('40{"sid":"b"}')
                await ws.send_str("2")  # ping: the client must answer "3"
            elif msg.data.startswith("42") and '"execution-depth"' in msg.data:
                for p in pushes:
                    await ws.send_str(p)
        return ws

    app = web.Application()
    app.router.add_get("/socket.io/", ws_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    yield f"ws://127.0.0.1:{port}/socket.io/?EIO=4&transport=websocket", sent, pushes
    await runner.cleanup()


async def test_stream_reads_each_price_and_depth_once_and_closes(socket_server):
    url, sent, pushes = socket_server
    rates = ["perpetual", [["cc/usdcx", 0.102595, 0.10254370250000001, 0.1026462975, "2026-10-28T10:37:40.482Z", 0.0065],
                           ["btc/usdcx", 81504.5, 81530.0, 81528.9, "2026-10-28T10:37:40.484Z", 1866],  # bid over ask
                           ["eth/usdcx", "x", 1, 2]]]  # a row that will not parse
    later = ["perpetual", [["btc/usdcx", 81504.5, 81480.0, 81528.9, "2026-10-28T10:37:41.484Z", 1866],
                           ["cc/usdcx", 0.5, 0.4, 0.6, "2026-10-28T10:37:41.482Z", 0]]]  # the first one stands
    depth = {"cc/usdcx": {"symbol": "cc/usdcx", "generatedAt": 1793183858605, "status": "ready",
                          "bids": [["0.1025", "20739"], ["0.1024", "106830"]], "asks": [["0.1026", "27046"]]},
             "btc/usdcx": {"symbol": "btc/usdcx", "status": "unavailable"},
             "eth/usdcx": {"symbol": "eth/usdcx", "status": "ready", "bids": [["2368", "10"]], "asks": []}}
    pushes += ["42" + json.dumps(["rates3", rates]), "42" + json.dumps(["execution-depth", depth]),
               "42" + json.dumps(["rates3", later]),
               "42" + json.dumps(["rates3", ["perpetual", [["eth/usdcx", 2368.25, 2367.5, 2368.9, "2026-10-28T10:37:41Z"]]]])]
    c = CanborsaPublicData(ws_url=url)
    prices, books = await c.stream(["CC/USDCX", "btc/usdcx", "eth/usdcx"], timeout=5)
    assert prices["cc/usdcx"] == CanborsaPrice("cc/usdcx", D("0.102595"), D("0.10254370250000001"),
                                               D("0.1026462975"), prices["cc/usdcx"].at)
    assert prices["cc/usdcx"].at.isoformat() == "2026-10-28T10:37:40.482000+00:00"
    assert prices["btc/usdcx"].bid == D("81480.0") and prices["eth/usdcx"].price == D("2368.25")
    # depth only where the venue has a two-sided book
    assert set(books) == {"cc/usdcx"} and books["cc/usdcx"].best_bid.price == D("0.1025")
    assert "3" in sent  # the ping was answered
    subs = [json.loads(s[2:]) for s in sent if s.startswith("42")]
    assert subs == [["sub", {"name": "rates3", "symbols": ["btc/usdcx", "cc/usdcx", "eth/usdcx"], "product": "perpetual"}],
                    ["sub", {"name": "execution-depth", "symbols": ["btc/usdcx", "cc/usdcx", "eth/usdcx"]}]]


async def test_stream_returns_what_arrived_when_the_time_runs_out(socket_server):
    url, _, pushes = socket_server
    pushes.append("42" + json.dumps(["rates3", ["perpetual", [["cc/usdcx", 0.1, 0.09, 0.11, "2026-10-28T10:00:00Z"]]]]))
    prices, books = await CanborsaPublicData(ws_url=url).stream(["cc/usdcx", "gold/usdcx"], timeout=1)
    assert set(prices) == {"cc/usdcx"} and books == {}


def _ticker(sym, price, vol="0", oi="0", bid=None, ask=None):
    base, quote = sym.split("/")
    p = D(price)
    return CanborsaTicker(sym, base, quote, p, p, D(bid) if bid else p, D(ask) if ask else p, D(vol), 1, D(oi),
                          D("0.0000239"), 1, None)


def _canborsa(tickers):
    def mk(s, b, q, v, cat):
        return CanborsaMarket(s, b, q, (q, "cc"), D("0.00055"), D("0.00055"), D(5), D(10), D(50000), 1, D(v), cat)
    ms = [mk("cc/usdcx", "cc", "usdcx", "6000000", "canton"), mk("btc/usdcx", "btc", "usdcx", "240000", "crypto"),
          mk("gold/usdcx", "gold", "usdcx", "16000", "commodity"), mk("nvda/usdt", "nvda", "usdt", "900000", "stock"),
          mk("aapl/usdcx", "aapl", "usdcx", "0", "stock")]

    async def read():
        if not tickers:
            raise ValueError("no perp ticker with a price")
        return tickers
    return _Venue(markets=ms, tickers=read)


def test_a_tick_lists_its_traded_markets_with_its_24h_volume_and_open_interest(tmp_path, monkeypatch):
    ts = [_ticker("cc/usdcx", "0.1175", vol="3576.5", oi="6158", bid="0.1174", ask="0.1176"),
          _ticker("btc/usdcx", "83800"),  # untraded, no position: a row still, one of the six always shown
          _ticker("gold/usdcx", "3620", vol="0", oi="45"),  # no trade, but open interest: a row
          _ticker("nvda/usdt", "180", vol="5348", oi="0"),  # a stock that traded: a row, with no basis
          _ticker("aapl/usdcx", "250")]  # no trade, no position, not one of the six: no row
    out = _tick(tmp_path, monkeypatch, optional={"canborsa": _canborsa(ts)})
    rows = {x["symbol"]: x for x in out["perps"]["markets"] if x["venue"] == "canborsa"}
    assert set(rows) == {"cc/usdcx", "btc/usdcx", "gold/usdcx", "nvda/usdt"}
    cc, btc, gold, nvda = rows["cc/usdcx"], rows["btc/usdcx"], rows["gold/usdcx"], rows["nvda/usdt"]
    assert (cc["base"], cc["quote"], cc["category"]) == ("CC", "USDCx", "crypto")
    assert cc["last"] == 0.1175 and cc["bid"] == 0.1174 and cc["ask"] == 0.1176 and cc["funding_rate"] == 2.39e-05
    assert cc["turnover_24h_usd"] == 3576.5 and cc["open_interest_usd"] == 6158 and cc["index"] == 0.1175
    assert cc["basis"] == pytest.approx(0.1175 / out["summary"]["cc_usd"] - 1, abs=1e-6)
    assert btc["basis"] == pytest.approx(83800 / 83700 - 1, abs=1e-6) and btc["turnover_24h_usd"] == 0
    assert (gold["base"], gold["category"]) == ("XAU", "commodity")
    assert (nvda["base"], nvda["quote"], nvda["category"], nvda["basis"]) == ("NVDA", "USDT", "stock", None)
    # its book is a hedge venue's depth, not its own: never published as depth
    assert all(x["depth_1pct_usd"] is None for x in rows.values())
    row = next(v for v in out["venues"]["venues"] if v["id"] == "canborsa")
    assert row["status"] == "priced" and row["volume_24h_usd"] == pytest.approx(3576.5 + 5348)
    assert row["volume_30d_usd"] == 7_156_000  # its own 30-day figure, every market
    # the perps total now counts it (Ekiden's XAG here is 5600)
    assert out["venues"]["perp_volume_24h_usd"] == pytest.approx(5600 + 3576.5 + 5348)


def test_a_tick_without_its_tickers_shows_it_down(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch, optional={"canborsa": _canborsa([])})
    assert not [x for x in out["perps"]["markets"] if x["venue"] == "canborsa"]
    row = next(v for v in out["venues"]["venues"] if v["id"] == "canborsa")
    assert row["status"] == "down" and "volume_30d_usd" not in row


def _with_canborsa():
    d = data()
    d["venues"]["venues"].append({"id": "canborsa", "name": "Canborsa", "kind": "Perpetuals", "note": "Canborsa note.",
                                  "status": "priced", "volume_24h_usd": None, "volume_30d_usd": 25_639_717.8})
    for base in ("CC", "BTC", "ETH"):
        d["perps"]["markets"].append({"venue": "canborsa", "symbol": f"{base.lower()}/usdcx", "base": base,
                                      "quote": "USDCx", "last": 1.0, "mark": None, "index": None, "basis": 0.0009,
                                      "funding_rate": 2.4e-05, "open_interest_usd": None, "turnover_24h_usd": None,
                                      "spread_bps": 10.0, "depth_1pct_usd": None})
    return d


def test_its_page_leads_with_its_own_30_days_and_never_says_none_trading():
    f = vp.facts(_with_canborsa())
    cb = f["canborsa"]
    assert cb["perp_volume"] is None and cb["perp_volume_30d"] == 25_639_717.8
    head = vp.headline(cb)
    # a daily average beside the other venues' 24h figures, the 30 days named (1 Dec 2026)
    assert head["sub"] == "$855K of perpetuals a day on average over 30 days ($25.6M in all, its own figure)"
    assert head["big"] == "$855K"
    tiles = {t["k"]: t for t in vp.stats(cb)}
    assert tiles["Perps volume, 30 days"]["v"] == "$25.6M" and tiles["Perps volume, 30 days"]["n"] == "its own figure"
    assert tiles["Perp markets"]["n"] == "3 we read" and "none trading" not in str(tiles)
    # no 24h figure is no $0 in anybody's ranking: the other perps venues rank as before
    assert f["rocky"]["perp_rank"] == 1 and f["rocky"]["perp_n"] == 2
    # but nobody is "the largest perps venue" while one of them publishes only 30 days
    assert all(x["rule"] != "perp_volume" for x in f["rocky"]["leads"])
    assert any(x["rule"] == "perp_volume" for x in vp.facts(data())["rocky"]["leads"])
    assert any("open API" in x for x in cb["method"])


def test_its_page_and_card_build(tmp_path):
    pytest.importorskip("PIL")
    vp.build(tmp_path, _with_canborsa(), 1791380618)
    page = (tmp_path / "venues" / "canborsa" / "index.html").read_text()
    assert "$25.6M" in page and "of perpetuals a day on average over 30 days" in page
    assert (tmp_path / "venues" / "canborsa" / "card.png").exists()
    assert "—" not in page
    # no 24h figure: the markets we read, never "0 of 3 trading"
    assert "Perp markets we read" in page and "Perp markets trading" not in page
    assert "public routes of the venue" not in page  # its open API since 21 Dec 2026
    idx = (tmp_path / "venues" / "index.html").read_text()
    assert 'href="/venues/canborsa/"' in idx and "Canborsa" not in idx.split("<h2>Coming to Canton Venues</h2>", 1)[1]


def _with_canborsa_24h():
    """Canborsa with its open API's figures: 24h volume and open interest, one asset on two dollar tokens."""
    d = data()
    d["venues"]["venues"].append({"id": "canborsa", "name": "Canborsa", "kind": "Perpetuals", "note": "Canborsa note.",
                                  "status": "priced", "volume_24h_usd": 120_000.0, "volume_30d_usd": 16_200_310.98})
    for sym, base, quote, vol in (("btc/usdt", "BTC", "USDT", 90_000.0), ("btc/usdc", "BTC", "USDC", 20_000.0),
                                  ("cc/usdc", "CC", "USDC", 10_000.0)):
        d["perps"]["markets"].append({"venue": "canborsa", "symbol": sym, "base": base, "quote": quote, "last": 1.0,
                                      "mark": None, "index": 1.0, "basis": 0.0009, "funding_rate": 2.4e-05,
                                      "open_interest_usd": 1000.0, "turnover_24h_usd": vol, "spread_bps": 10.0,
                                      "depth_1pct_usd": None, "category": "crypto"})
    return d


def test_its_page_names_each_asset_once_and_its_volume_in_dollars(tmp_path):
    f = vp.facts(_with_canborsa_24h())
    cb = f["canborsa"]
    assert cb["perp_volume"] == 120_000
    assert any(x == "Perps volume: each market's 24h volume in dollars, as Canborsa reports it." for x in cb["method"])
    assert not any("quote token" in x for x in cb["method"] if x.startswith("Perps volume"))
    lead = next((x for x in cb["leads"] if x["rule"] == "perp_markets"), None)
    if lead is not None:  # the most markets trading: each asset once, never "BTC, BTC"
        assert "BTC, BTC" not in str(lead) and "on 2 assets" in str(lead)
    pytest.importorskip("PIL")
    vp.build(tmp_path, _with_canborsa_24h(), 1791380618)
    page = (tmp_path / "venues" / "canborsa" / "index.html").read_text()
    assert "its own figure, in dollars" in page and "BTC, BTC" not in page
