"""Offline tests for the Edel Markets market-data adapter.

HTTP is mocked with ``httpx.MockTransport``. Fixtures are trimmed excerpts of live MainNet responses from
`https://mainnet.edel-api.xyz/v2/spot` captured on 2026-12-15, including CC/USDCx's empty book (both sides
empty that day) and trades that come oldest first.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from cantonvenues import EdelAdapter, Side, VenueRequestError

MARKETS = [
    {"id": "NVDAe-USDCx-SPOT", "symbol": "NVDAe/USDCx", "base": "NVDAe", "quote": "USDCx", "type": "spot",
     "spot": True, "active": True, "maker": 0, "taker": 0.00025, "percentage": True,
     "precision": {"amount": 0.0001, "price": 0.01},
     "limits": {"amount": {"min": 0.0001, "max": 10000}, "price": {"min": 0.01, "max": 100000},
                "cost": {"min": 0.01, "max": None}},
     "info": {"marketId": "NVDAe-USDCx-SPOT", "status": "open"}},
    {"id": "EDELx-USDCx-SPOT", "symbol": "EDELx/USDCx", "base": "EDELx", "quote": "USDCx", "spot": True,
     "active": True, "maker": 0.00025, "taker": 0.0005, "percentage": True,
     "precision": {"amount": 0.01, "price": 0.000001}, "limits": {"amount": {"min": 1}, "cost": {"min": 0.01}},
     "info": {"status": "open"}},
    {"id": "CC-USDCx-SPOT", "symbol": "CC/USDCx", "base": "CC", "quote": "USDCx", "spot": True,
     "active": True, "taker": "NaN", "info": {"status": "halted"}},
]
TICKERS = {
    "NVDAe/USDCx": {"symbol": "NVDAe/USDCx", "timestamp": 1797339539783, "last": 124.66, "bid": 124.09,
                    "ask": 124.68, "baseVolume": 21.1789, "quoteVolume": 2657.211818,
                    "info": {"readState": "complete", "tradeCount24h": 113}},
    "CC/USDCx": {"symbol": "CC/USDCx", "timestamp": 1797339539783, "last": 0.0727, "bid": None, "ask": None,
                 "baseVolume": 42726.88, "quoteVolume": 3084.871525, "info": {"readState": "partial"}},
}
BOOK = {"symbol": "NVDAe/USDCx", "bids": [[124.09, 0.002], [123.78, 0.2008]],
        "asks": [[124.68, 0.0899], [124.9, 0.05], [125.5, 0.01]], "nonce": 23347255, "timestamp": None,
        "datetime": None,
        "info": {"version": "external-book-snapshot/v1", "marketId": "NVDAe-USDCx-SPOT",
                 "bids": [{"price": "124.0900000000", "size": "0.0020000000"},
                          {"price": "123.7800000000", "size": "0.2008000000"}],
                 "asks": [{"price": "124.6800000000", "size": "0.0899000000"},
                          {"price": "124.9000000000", "size": "0.0500000000"},
                          {"price": "125.5000000000", "size": "0.0100000000"}]}}
EMPTY_BOOK = {"symbol": "CC/USDCx", "bids": [], "asks": [], "nonce": 1, "info": {"bids": [], "asks": []}}
TRADES = [  # oldest first, as Edel sends them
    {"id": "edjc:aa", "symbol": "NVDAe/USDCx", "timestamp": 1797334844000, "side": "sell", "price": 124.3,
     "amount": 0.0014, "cost": 0.17402},
    {"id": "edjc:bb", "symbol": "NVDAe/USDCx", "timestamp": 1797334908000, "side": "buy", "price": 124.6,
     "amount": 0.1256, "cost": 15.64976},
]
CANDLES = [[1797333540000, 0.0727, 0.073, 0.0727, 0.073, 567.5], [1797333600000, 0.0728, 0.073, 0.0728, 0.073, 905.17]]


def _adapter(routes: dict, seen: list | None = None) -> EdelAdapter:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode().split("?")[0]  # the slash in a symbol stays encoded
        if seen is not None:
            seen.append((path, dict(request.url.params)))
        body = routes.get(path)
        if body is None:
            return httpx.Response(404, json={"error": "not_found"})
        return httpx.Response(200, json=body)

    return EdelAdapter(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_markets_map_status_and_limits() -> None:
    async with _adapter({"/v2/spot/markets": MARKETS}) as edel:
        mks = {mk.symbol: mk for mk in await edel.markets()}
    nv = mks["NVDAe/USDCx"]
    assert (nv.base, nv.quote, nv.is_trading) == ("NVDAe", "USDCx", True)
    assert nv.tick_size == Decimal("0.01") and nv.min_order_size == Decimal("0.0001")
    assert nv.min_notional == Decimal("0.01")
    assert mks["CC/USDCx"].is_trading is False  # its own status "halted" is not "open"


async def test_taker_fee_read_per_market_and_bad_one_left_out() -> None:
    async with _adapter({"/v2/spot/markets": MARKETS}) as edel:
        fees = await edel.taker_fees()
    assert fees == {"NVDAe/USDCx": Decimal("0.00025"), "EDELx/USDCx": Decimal("0.0005")}


async def test_tickers_and_volumes_keep_edel_figure_and_its_read_state() -> None:
    async with _adapter({"/v2/spot/markets": MARKETS, "/v2/spot/tickers": TICKERS}) as edel:
        all_ = await edel.tickers()
        (one,) = await edel.tickers("CC/USDCx")
        vol = await edel.volumes_usd()
    assert [t.symbol for t in all_] == ["NVDAe/USDCx", "CC/USDCx"]
    assert all_[0].turnover_24h == Decimal("2657.211818") and all_[0].best_bid is None
    assert one.last_price == Decimal("0.0727")
    assert vol["NVDAe/USDCx"] == {"usd": Decimal("2657.211818"), "unit": "USDCx", "stale": False, "trades": 113}
    assert vol["CC/USDCx"]["stale"] is True  # readState "partial"


async def test_order_book_reads_the_exact_levels_and_encodes_the_symbol() -> None:
    seen: list = []
    async with _adapter({"/v2/spot/markets": MARKETS, "/v2/spot/markets/NVDAe%2FUSDCx/book": BOOK,
                         "/v2/spot/markets/CC%2FUSDCx/book": EMPTY_BOOK}, seen) as edel:
        book = await edel.order_book("NVDAe/USDCx")
        empty = await edel.order_book("CC/USDCx")
    assert seen[1][0] == "/v2/spot/markets/NVDAe%2FUSDCx/book"
    assert book.best_bid.price == Decimal("124.0900000000") and book.best_ask.size == Decimal("0.0899000000")
    assert len(book.bids) == 2 and len(book.asks) == 3
    assert book.timestamp.tzinfo is not None  # it sends no time: stamped when read
    assert empty.mid_price is None and not empty.bids and not empty.asks


async def test_order_book_falls_back_to_the_float_pairs() -> None:
    plain = {k: v for k, v in BOOK.items() if k != "info"}
    async with _adapter({"/v2/spot/markets": MARKETS, "/v2/spot/markets/NVDAe%2FUSDCx/book": plain}) as edel:
        book = await edel.order_book("NVDAe/USDCx")
    assert book.best_bid.price == Decimal("124.09") and len(book.asks) == 3


async def test_recent_trades_newest_first_and_newest_trade_at_from_the_end() -> None:
    seen: list = []
    async with _adapter({"/v2/spot/markets": MARKETS, "/v2/spot/markets/NVDAe%2FUSDCx/trades": TRADES,
                         "/v2/spot/markets/CC%2FUSDCx/trades": []}, seen) as edel:
        trades = await edel.recent_trades("NVDAe/USDCx", 500)
        newest = await edel.newest_trade_at("NVDAe/USDCx")
        never = await edel.newest_trade_at("CC/USDCx")
    assert seen[1][1]["limit"] == "100"  # capped: the route refuses 200
    assert [t.trade_id for t in trades] == ["edjc:bb", "edjc:aa"]
    assert trades[0].side is Side.BUY and trades[0].size == Decimal("0.1256")
    assert newest == datetime.fromtimestamp(1797334908, UTC)
    assert never is None


async def test_newest_trade_at_refuses_a_time_it_cannot_read() -> None:
    async with _adapter({"/v2/spot/markets": MARKETS,
                         "/v2/spot/markets/NVDAe%2FUSDCx/trades": [{"id": "x", "timestamp": None}]}) as edel:
        with pytest.raises(VenueRequestError, match="unreadable"):
            await edel.newest_trade_at("NVDAe/USDCx")


async def test_candles_oldest_first() -> None:
    async with _adapter({"/v2/spot/markets": MARKETS, "/v2/spot/markets/CC%2FUSDCx/candles": CANDLES}) as edel:
        c = await edel.volume_candles("CC/USDCx", "1h")
    assert [x["t"] for x in c] == [1797333540, 1797333600] and c[1]["volume"] == Decimal("905.17")


async def test_an_error_answer_raises() -> None:
    async with _adapter({"/v2/spot/markets": MARKETS}) as edel:
        with pytest.raises(VenueRequestError, match="404"):
            await edel.order_book("SPYe/USDCx")
