"""Edel venue adapter: read-only market data for Edel Markets' Canton spot order books.

Edel (edel.finance; it also issues the tokenised stocks it lists, as NVDAe, SPYe) runs central limit order
books against USDCx with settlement on Canton. Its market data is public and needs no key, under
``https://mainnet.edel-api.xyz/v2/spot``, in CCXT's shapes: the markets with their fees, every market's
24h ticker in one call, a book, recent trades and candles per market. Trading is signed and not
implemented here.

Endpoint and payload shapes were verified against the live MainNet API on 2026-12-15; see SOURCES.md.

Venue quirks this adapter absorbs:

- A market is addressed by its CCXT symbol with the slash encoded (``/markets/NVDAe%2FUSDCx/book``); its
  ``id`` (``NVDAe-USDCx-SPOT``) is refused there ("BadSymbol").
- Every market states its own taker fee as a fraction (``taker`` 0.00025 on seven markets, 0.0005 on
  EDELx/USDCx on 2026-12-15), read per market (``taker_fees``), never assumed.
- The book carries no time of its own (``timestamp`` null): it is stamped when read. Its top-level levels
  are floats; the same levels as decimal strings sit under ``info``, and those are read.
- The ticker's ``quoteVolume`` is the market's 24h volume in its quote token, USDCx, as Edel reports it;
  ``info.readState`` other than "complete" marks it unreliable (``volumes_usd`` calls it stale).
- Recent trades come oldest first and are the newest ``limit`` of them (``limit`` 10 and 100 answered,
  200 was refused, 2026-12-15).
- Its prints on 12-15 Dec 2026 were small ($0.1 to $50) and came in bursts; the 24h figure is Edel's own,
  and a reader decides whether to count it.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import quote

import httpx

from ..core.models import FundingRate, Market, OrderBook, Side, Ticker, Trade, book_levels, to_decimal
from ..core.venue import MarketDataAdapter, VenueRequestError

log = logging.getLogger("cantonvenues")

BASE_URL = "https://mainnet.edel-api.xyz"
_PREFIX = "/v2/spot"
# the most recent trades one call may ask for (100 answered, 200 refused on 2026-12-15)
MAX_TRADES = 100


def _dec(value: object) -> Decimal:
    return to_decimal(value, Decimal(0))


def _maybe(value: object) -> Decimal | None:
    """A number, or None when it is missing, not a number, NaN or infinite."""
    try:
        return to_decimal(value)
    except (ArithmeticError, TypeError, ValueError):
        return None


def _ms(stamp: object) -> datetime:
    """A time in unix milliseconds, as Edel writes it, in UTC."""
    return datetime.fromtimestamp(int(stamp) / 1000, UTC)


def _path(symbol: str) -> str:
    return quote(symbol, safe="")


def _levels(raw: dict, side: str) -> list:
    """One side as (price, size) pairs: the decimal strings under ``info`` where Edel sends them, else its
    top-level float pairs."""
    exact = (raw.get("info") or {}).get(side) if isinstance(raw.get("info"), dict) else None
    if isinstance(exact, list) and all(isinstance(x, dict) for x in exact):
        return [(x.get("price"), x.get("size")) for x in exact]
    return [(x[0], x[1]) if isinstance(x, list | tuple) and len(x) >= 2 else (None, None)
            for x in raw.get(side) or []]


class EdelAdapter(MarketDataAdapter):
    """Read-only market data from Edel Markets' spot order books."""

    def __init__(self, *, base_url: str = BASE_URL, client: httpx.AsyncClient | None = None) -> None:
        self._root = base_url.rstrip("/") + _PREFIX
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
        try:
            return resp.json()
        except ValueError as exc:
            raise VenueRequestError(f"GET {path}: not JSON: {resp.text.strip()[:200]}") from exc

    async def _markets_raw(self) -> list[dict]:
        raw = await self._get("/markets")
        if not isinstance(raw, list):
            raise VenueRequestError(f"unexpected /markets response: {raw!r}"[:300])
        return [x for x in raw if isinstance(x, dict)]

    # === MarketDataAdapter ===============================================

    async def connect(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0)
        await self._markets_raw()

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def markets(self) -> list[Market]:
        out = []
        for s in await self._markets_raw():
            try:  # one market that will not parse is left out, not every market
                if s.get("spot") is False:
                    continue
                info = s.get("info") if isinstance(s.get("info"), dict) else {}
                limits = s.get("limits") or {}
                precision = s.get("precision") or {}
                out.append(Market(
                    symbol=s["symbol"],
                    base=s["base"],
                    quote=s["quote"],
                    # "active" and, where sent, its own status "open"
                    is_trading=bool(s.get("active")) and info.get("status", "open") == "open",
                    tick_size=_dec(precision.get("price")),
                    min_order_size=_dec((limits.get("amount") or {}).get("min")),
                    size_step=_dec(precision.get("amount")),
                    min_notional=_dec((limits.get("cost") or {}).get("min")),
                    max_leverage=Decimal(1),
                    funding_interval_minutes=0,
                ))
            except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                log.warning("edel: market row skipped: %r", exc)
        return out

    async def taker_fees(self) -> dict[str, Decimal]:
        """Each market's taker fee as a fraction (``taker`` 0.00025), as Edel states it; a market without
        a readable fee is left out, never given one."""
        out = {}
        for s in await self._markets_raw():
            fee = _maybe(s.get("taker"))
            if s.get("symbol") and fee is not None and fee >= 0 and s.get("percentage", True) is not False:
                out[s["symbol"]] = fee
        return out

    async def _tickers_raw(self) -> dict[str, dict]:
        raw = await self._get("/tickers")
        if not isinstance(raw, dict):
            raise VenueRequestError(f"unexpected /tickers response: {raw!r}"[:300])
        return {k: v for k, v in raw.items() if isinstance(v, dict)}

    async def tickers(self, symbol: str | None = None) -> list[Ticker]:
        out = []
        for sym, t in (await self._tickers_raw()).items():
            sym = t.get("symbol") or sym
            if symbol is not None and sym != symbol:
                continue
            try:  # one row that will not parse is left out, not every ticker
                out.append(Ticker(
                    symbol=sym,
                    # a row without its last price is refused; a missing volume is None, not a real 0
                    last_price=to_decimal(t.get("last")),
                    index_price=Decimal(0),
                    mark_price=Decimal(0),
                    open_interest=Decimal(0),
                    volume_24h=_maybe(t.get("baseVolume")),
                    turnover_24h=_maybe(t.get("quoteVolume")),
                    funding_rate=Decimal(0),
                    next_funding_time=None,
                    best_bid=None,  # read the book: the ticker's sizes are its top level only
                    best_ask=None,
                ))
            except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                log.warning("edel: ticker row skipped: %r", exc)
        return out

    async def volumes_usd(self) -> dict[str, dict]:
        """Edel's own 24h volume per market in its quote token: {symbol: {"usd", "unit", "stale", "trades"}}.
        ``usd`` is the figure in ``unit`` (the market's quote token, USDCx on every market so far), for the
        caller to turn into dollars at its price; None when the field is missing or not a number. ``stale``
        when the ticker's ``readState`` is not "complete"; ``trades`` its 24h trade count, where sent."""
        out = {}
        for sym, t in (await self._tickers_raw()).items():
            sym = t.get("symbol") or sym
            info = t.get("info") if isinstance(t.get("info"), dict) else {}
            n = _maybe(info.get("tradeCount24h"))
            out[sym] = {"usd": _maybe(t.get("quoteVolume")), "unit": sym.partition("/")[2] or None,
                        "stale": info.get("readState", "complete") != "complete",
                        "trades": int(n) if n is not None else None}
        return out

    async def order_book(self, symbol: str, depth: int = 0) -> OrderBook:
        raw = await self._get(f"/markets/{_path(symbol)}/book")
        if not isinstance(raw, dict) or "bids" not in raw or "asks" not in raw:
            raise VenueRequestError(f"unexpected /book response: {raw!r}"[:300])
        try:  # it sends none so far (2026-12-15): the time it was read
            stamp = _ms(raw["timestamp"]) if raw.get("timestamp") else datetime.now(UTC)
        except (TypeError, ValueError, OverflowError):
            stamp = datetime.now(UTC)
        return OrderBook(symbol=symbol, timestamp=stamp, bids=book_levels(_levels(raw, "bids"), strict=True),
                         asks=book_levels(_levels(raw, "asks"), strict=True))

    async def _trades_raw(self, symbol: str, limit: int) -> list:
        raw = await self._get(f"/markets/{_path(symbol)}/trades", {"limit": max(1, min(limit, MAX_TRADES))})
        if not isinstance(raw, list):
            raise VenueRequestError(f"unexpected /trades response: {raw!r}"[:300])
        return raw

    async def recent_trades(self, symbol: str, limit: int = 50) -> list[Trade]:
        trades = []
        for t in await self._trades_raw(symbol, limit):
            try:  # one print that will not parse is left out, not every print
                trades.append(Trade(
                    trade_id=str(t["id"]),
                    symbol=symbol,
                    # the taker's side, as Edel labels it (not checked against a trade of our own)
                    side=Side.BUY if str(t.get("side")).lower() == "buy" else Side.SELL,
                    price=to_decimal(t["price"]),  # a null is no print, not one at 0
                    size=to_decimal(t["amount"]),
                    timestamp=_ms(t["timestamp"]),
                ))
            except (KeyError, TypeError, ValueError, ArithmeticError, OverflowError) as exc:
                log.warning("edel: trade skipped: %r", exc)
        return sorted(trades, key=lambda t: t.timestamp, reverse=True)

    async def newest_trade_at(self, symbol: str) -> datetime | None:
        """When the market last traded; None when its trade list is empty. The list comes oldest first
        (2026-12-15), so the newest is read from the end; a time that will not parse raises, never reads
        as "no trade"."""
        raw = await self._trades_raw(symbol, 2)
        if not raw:
            return None
        try:
            times = [_ms(t["timestamp"]) for t in raw[-2:]]
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise VenueRequestError(f"unreadable trade time: {raw[-2:]!r}"[:300]) from exc
        return max(times)

    async def volume_candles(self, symbol: str, interval: str = "1h") -> list[dict]:
        """Oldest first: each candle's open time (unix seconds), base volume and close price. Edel answers
        the latest 100 candles of the timeframe (1m by default)."""
        raw = await self._get(f"/markets/{_path(symbol)}/candles", {"timeframe": interval})
        if not isinstance(raw, list):
            raise VenueRequestError(f"unexpected /candles response: {raw!r}"[:300])
        out = []
        for c in raw:
            try:  # one candle that will not parse is left out, not the whole series
                out.append({"t": int(c[0]) // 1000, "volume": to_decimal(c[5]), "close": to_decimal(c[4])})
            except (IndexError, TypeError, ValueError, ArithmeticError) as exc:
                log.warning("edel: candle skipped: %r", exc)
        return sorted(out, key=lambda c: c["t"])

    async def funding_history(self, symbol: str, limit: int = 50) -> list[FundingRate]:
        return []  # spot only
