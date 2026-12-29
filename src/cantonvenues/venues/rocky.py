"""Rocky Exchange venue adapter — read-only market data (Canton spot and perps).

Rocky runs off-chain order books for spot and perpetuals with settlement on
Canton. Its public REST surface is Binance-compatible and needs no key:
``/api/v3/*`` for spot and ``/fapi/v1/*`` for perpetuals. Trading is signed and
not implemented here.

Endpoint and payload shapes were verified against the live MainNet API on
2026-10-03; see SOURCES.md.

Venue quirks this adapter absorbs:

- The 24h ticker reports ``bidPrice``/``askPrice`` as ``"0"`` on every symbol
  even while the book is full (observed on all four spot symbols, 2026-10-03),
  so top of book is taken from a depth snapshot, never from the ticker.
- Numbers arrive as decimal strings with 18 fractional digits; they are parsed
  exactly.
- Spot symbols are dashed (``CBTC-USDCX``), perp symbols are not
  (``BTCUSDT``). Symbols are passed through exactly as the venue lists them.
- ``/fapi/v1/premiumIndex`` and ``/fapi/v1/fundingRate`` answered with empty
  bodies on 2026-10-03, so mark, index and funding are left at zero and
  ``funding_history`` returns what the venue returns, which may be nothing.
- On 2026-11-30 the spot ``/ticker/24hr`` answered ``quoteVolume "0"`` (and
  ``count 0``) on every market while the hourly klines held real volume, and
  left CC-USDCX and CBTC-USDM1 out. A spot route that answers 200 with an empty
  body is an error here, not "no data" (only the perp routes are allowed that),
  and a figure the venue does not send is None, never 0.
- ``/depth`` carries only ``lastUpdateId`` on spot; on 2026-11-30 it was the
  answer's own time in milliseconds on a busy book (CC-USDCX) and an idle one
  (EXAU-CBTC, no trade in 24h), so it is read as the book's time.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal

import httpx

from ..core.models import FundingRate, Market, OrderBook, Side, Ticker, Trade, book_levels, to_decimal
from ..core.venue import MarketDataAdapter, VenueRequestError

log = logging.getLogger("cantonvenues")

BASE_URL = "https://api.rocky.exchange"
SPOT, PERP = "spot", "perp"
_PREFIX = {SPOT: "/api/v3", PERP: "/fapi/v1"}


def _dec(value: object) -> Decimal:
    return to_decimal(value, Decimal(0))


def _maybe(value: object) -> Decimal | None:
    """A figure the venue may leave out: None when missing, so it is never read as a real 0."""
    return None if value is None or value == "" else to_decimal(value)


def _ts(millis: object) -> datetime:
    return datetime.fromtimestamp(int(millis) / 1000, tz=UTC)


class RockyAdapter(MarketDataAdapter):
    """Read-only market data from Rocky, for its spot or its perp books."""

    def __init__(
        self,
        market_type: str = SPOT,
        *,
        base_url: str = BASE_URL,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if market_type not in _PREFIX:
            raise ValueError(f"market_type must be {SPOT!r} or {PERP!r}, got {market_type!r}")
        self.market_type = market_type
        self._root = base_url.rstrip("/") + _PREFIX[market_type]
        self._client = client

    # === plumbing ========================================================

    async def _get(self, path: str, params: dict | None = None) -> object:
        if self._client is None:
            raise VenueRequestError("adapter is not connected; call connect() first")
        try:
            resp = await self._client.get(f"{self._root}{path}", params=params)
        except httpx.HTTPError as exc:
            raise VenueRequestError(f"GET {path}: {exc}") from exc
        if resp.status_code >= 400:
            raise VenueRequestError(f"GET {path}: HTTP {resp.status_code}: {resp.text.strip()[:200]}")
        if not resp.content.strip():
            if self.market_type == SPOT:  # an empty spot answer read as "no tickers" published Rocky at $0
                raise VenueRequestError(f"GET {path}: empty body")
            return None  # some perp routes answer 200 with an empty body
        try:
            return resp.json()
        except ValueError as exc:
            raise VenueRequestError(f"GET {path}: not JSON: {resp.text.strip()[:200]}") from exc

    # === MarketDataAdapter ===============================================

    async def connect(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0)
        info = await self._get("/exchangeInfo")
        if not isinstance(info, dict) or not isinstance(info.get("symbols"), list):
            raise VenueRequestError(f"unexpected /exchangeInfo response: {info!r}")

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def markets(self) -> list[Market]:
        info = await self._get("/exchangeInfo")
        out = []
        for s in info["symbols"]:  # type: ignore[index]
            filters = {f["filterType"]: f for f in s.get("filters", [])}
            lot = filters.get("LOT_SIZE", {})
            out.append(
                Market(
                    symbol=s["symbol"],
                    base=s["baseAsset"],
                    quote=s["quoteAsset"],
                    is_trading=s["status"] == "TRADING",
                    tick_size=_dec(filters.get("PRICE_FILTER", {}).get("tickSize")),
                    min_order_size=_dec(lot.get("minQty")),
                    size_step=_dec(lot.get("stepSize")),
                    min_notional=_dec(filters.get("NOTIONAL", {}).get("minNotional")),
                    max_leverage=Decimal(1) if self.market_type == SPOT else Decimal(0),
                    funding_interval_minutes=0,
                )
            )
        return out

    async def tickers(self, symbol: str | None = None) -> list[Ticker]:
        raw = await self._get("/ticker/24hr", {"symbol": symbol} if symbol else None)
        if raw is not None and not isinstance(raw, dict | list):
            raise VenueRequestError(f"unexpected /ticker/24hr response: {raw!r}"[:300])
        rows = [raw] if isinstance(raw, dict) else (raw or [])
        out = []
        for t in rows:
            try:  # one row that will not parse (a "NaN" volume) is left out, not every ticker
                out.append(Ticker(
                    symbol=t["symbol"],
                    # a row without its last price is refused, not priced at 0
                    last_price=to_decimal(t.get("lastPrice")),
                    index_price=Decimal(0),
                    mark_price=Decimal(0),
                    open_interest=Decimal(0),
                    volume_24h=_maybe(t.get("volume")),
                    turnover_24h=_maybe(t.get("quoteVolume")),
                    funding_rate=Decimal(0),
                    next_funding_time=None,
                    # the ticker's bid/ask are always "0": read the book instead
                    best_bid=None,
                    best_ask=None,
                ))
            except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                log.warning("rocky: ticker row skipped: %r", exc)
        return out

    async def order_book(self, symbol: str, depth: int = 20) -> OrderBook:
        raw = await self._get("/depth", {"symbol": symbol, "limit": depth})
        if not isinstance(raw, dict):
            raise VenueRequestError(f"unexpected /depth response: {raw!r}")
        stamp = raw.get("T") or raw.get("E") or raw.get("lastUpdateId")
        return OrderBook(
            symbol=symbol,
            timestamp=_ts(stamp) if stamp else datetime.now(UTC),
            bids=book_levels(raw.get("bids") or [], strict=True),
            asks=book_levels(raw.get("asks") or [], strict=True),
        )

    async def recent_trades(self, symbol: str, limit: int = 50) -> list[Trade]:
        raw = await self._get("/trades", {"symbol": symbol, "limit": limit})
        if raw is None and self.market_type == PERP:  # some perp routes answer 200 with an empty body
            raw = []
        if not isinstance(raw, list):  # a spot "null" read as no trades would count a market at $0
            raise VenueRequestError(f"unexpected /trades response: {raw!r}"[:300])
        trades = [
            Trade(
                trade_id=str(t["id"]),
                symbol=symbol,
                # the maker was the buyer, so the aggressor sold
                side=Side.SELL if t.get("isBuyerMaker") else Side.BUY,
                price=_dec(t["price"]),
                size=_dec(t["qty"]),
                timestamp=_ts(t["time"]),
            )
            for t in raw  # type: ignore[union-attr]
        ]
        return sorted(trades, key=lambda t: t.timestamp, reverse=True)

    async def volume_candles(self, symbol: str, interval: str = "1h", limit: int = 24) -> list[dict]:
        """Oldest first, one per ``interval``: its open time (unix seconds), quote volume, trade count, high,
        low and close price. An empty list is no data, not a zero: the caller decides (an empty answer read as $0
        published Rocky's market at $0 traded; adapters audit, 30 Nov 2026).

        On 2026-10-28 the 24h ticker fell to $327 on CBTC-USDCX while its 1h and 1d klines still matched
        ``/trades`` exactly (23-28 Oct), so volume is read here, not from the ticker. From 2026-12-25 17:00
        UTC new candles stopped counting too (``uncounted``), and from 2026-12-27 every candle, old ones
        included, leaves its volume blank: ``quote_volume`` is None there, never 0 and never a missing candle.
        """
        raw = await self._get("/klines", {"symbol": symbol, "interval": interval, "limit": limit})
        if not isinstance(raw, list):  # None too: a perp route's empty body is no candle series
            raise VenueRequestError(f"unexpected /klines response: {raw!r}"[:300])
        out = []
        for k in raw:
            try:  # one candle that will not parse is left out, not the whole series
                out.append({"t": int(k[0]) // 1000, "quote_volume": _maybe(k[7]), "trades": int(k[8]),
                            "high": _maybe(k[2]), "low": _maybe(k[3]), "close": to_decimal(k[4])})
            except (IndexError, TypeError, ValueError, ArithmeticError) as exc:
                log.warning("rocky: candle skipped: %r", exc)
        return sorted(out, key=lambda c: c["t"])

    @staticmethod
    def uncounted(candle: dict) -> bool:
        """Whether a candle's price moved while it counts no trade: Rocky's counter was not counting, and
        its 0 is no figure. On 2026-12-25 every candle opened after 16:00 UTC kept its prices and read 0
        volume and 0 trades while ``/trades`` went on (CBTC-USDCX: 1,000 trades in 40 minutes). Before
        that, no hour without a trade had moved on its 12 dollar, CBTC and CHYPE books (up to 1,000 hours each)."""
        high, low = candle.get("high"), candle.get("low")
        return candle["trades"] == 0 and high is not None and low is not None and high != low

    async def funding_history(self, symbol: str, limit: int = 50) -> list[FundingRate]:
        if self.market_type == SPOT:
            return []
        raw = await self._get("/fundingRate", {"symbol": symbol, "limit": limit}) or []
        rates = [
            FundingRate(symbol=f["symbol"], rate=_dec(f["fundingRate"]), timestamp=_ts(f["fundingTime"]))
            for f in raw  # type: ignore[union-attr]
        ]
        return sorted(rates, key=lambda f: f.timestamp, reverse=True)
