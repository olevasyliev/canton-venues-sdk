"""Temple venue adapter — read-only market data (Canton spot order books).

Temple runs off-chain central limit order books with settlement on Canton and
is the largest venue on the network by volume. Three surfaces:

- **Settled volume, no key.** ``GET /api/exchange/settled_volume`` returns USD
  volume and trade counts per market for any RFC 3339 window. Verified live on
  MainNet on 2026-10-03.
- **Market data, key required.** Ticker, order book and recent trades under
  ``/api/v1/market/*`` need an ``X-API-Key`` header, issued per account in the
  Temple app (Settings > API Keys). Routes and parameters come from Temple's SDK
  ``@temple-digital-group/temple-canton-js`` 2.1.10; the payloads were verified
  live on MainNet on 2026-10-04 and **differ from the SDK's TypeScript types**:
  each response is wrapped (``{"tickers": [...]}``, ``{"orderbook": {...}}``,
  ``{"trades": [...]}``), numbers arrive as JSON numbers, the ticker carries no
  bid/ask, and trades are stamped ``created_at``. Without a key these methods
  raise ``VenueAuthError`` instead of calling out.
- **Public books, tickers and trades, no key**, under ``/api/exchange/`` in the shape price aggregators ask for.
  ``GET /api/exchange/orderbook?ticker_id=CC_USDC&depth=N`` (``public_order_book``), measured from outside on
  31 Dec 2026, about 100 requests:

  - ``{"ticker_id": "CC_USDC", "timestamp": "1798717997000", "bids": [["price", "size"], ...], "asks": [...]}``: best level
    first on both sides, prices and sizes as strings, the size in the base token. The keyed book sends JSON numbers
    under names, and two sizes a level (see ``_QTY_LOGGED``).
  - ``depth`` counts both sides together: 10 gives 5 a side. Left out, 0, negative or not a number, it is 200. No upper
    limit was met: 5,000 and 100,000 gave the same whole book, the largest 116 levels a side.
  - ``CC/USDC``, ``Amulet_USDC`` and small letters are taken too. **A market it does not have, or has closed, is HTTP 200
    with both sides empty**, not an error.
  - The book is read at the moment of asking: ten reads in seven seconds gave ten different books, each stamped about
    50 ms before it arrived (the stamp is the time of the answer, never of the last change), though the answer's own
    header allows a cache 30 seconds. Its best bid and ask were the public tickers' in 12 of 12 pairs read together.
  - It states a limit of 20 requests (``x-ratelimit-limit``), whose count starts again every second; the 11 live books
    took 2.7 s one after another. A recording on 31 Dec that asked without a pause was refused (HTTP 429) after about 18.
- **Fees**: taker 2.5 bps, maker 1.25 bps, prepaid in USDCx (the rate Temple
  gave us on 2026-11-28; an account's fee tab showed it on 2026-11-05). The
  help center's "Temple Lightspeed v2" (2026-09-21) says 3 and 1.5 bps, the
  older "Fees & Rebates" article 1 bp and 0.5 bp. No network fee per trade, settlement
  included (Temple's support, 2026-11-05); deposits and withdrawals cost
  5-12 CC through the partner wallets.

Venue-shape notes:

- The SDK rewrites ``CC`` to ``Amulet`` in request symbols; the live API accepts
  both and answers with ``CC/USDCx`` either way. ``wire_symbol`` keeps the SDK's
  rewrite for requests.
- There are no perpetuals and no funding: ``funding_history`` returns nothing.

Trading (``OrderTradingAdapter``), off unless the adapter is built with
``trading=True``:

- Routes from the SDK: ``POST /api/trading/orders`` (limit, optional
  ``post_only``, ``expires_at``), ``POST /api/trading/orders/{id}/cancel``,
  ``POST /api/trading/orders/cancel-all``, ``GET /api/trading/orders/active``,
  ``GET /api/trading/balances``, ``GET /api/trading/delegation``.
- The read routes were verified live on 2026-10-04; empty lists come back as
  ``null``, which is read as empty. **The order, cancel and cancel-all
  responses are not yet verified** (no order has been placed through this
  adapter); they are parsed defensively and the venue's record is kept in
  ``Order.raw``.
- Before any order fills, the account needs a linked wallet with a trading
  delegation, funds deposited, and a prepaid fee balance in USDCx;
  ``trading_status`` reports all three.
- Mainnet REST is ``https://api.templedigitalgroup.com``; testnet is
  ``https://api-testnet.templedigitalgroup.com`` (SDK config).
"""

from __future__ import annotations

import logging
import os
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx

from ..core.models import Balance, FundingRate, Instrument, Market, Order, OrderBook, Side, Ticker, Trade, book_levels, to_decimal
from ..core.venue import OrderTradingAdapter, TradingDisabledError, VenueAuthError, VenueError, VenueRequestError

log = logging.getLogger("cantonvenues")

MAINNET_BASE_URL = "https://api.templedigitalgroup.com"
TESTNET_BASE_URL = "https://api-testnet.templedigitalgroup.com"
API_KEY_ENV = "TEMPLE_API_KEY"
PUBLIC_DEPTH = 10_000  # both sides together: every level of any book seen (see the module note)
TAKER_FEE = Decimal("0.00025")  # 2.5 bps, the rate Temple gave us on 2026-11-28 (see the module note)
# Each book level carries ``quantity`` and ``available_quantity``; depth is read from ``quantity``. A
# venue sends both only if they can differ (part-filled orders, size held for settlement), and if the
# available one is smaller, Temple's depth, fills and weight in the CC price are overstated. Nothing
# shows which one fills (the test fixture has them equal) and the keyed book cannot be read from here,
# so the first book a process parses says in one log line how far apart they are (adapters audit, 30
# Nov 2026); which field to read is decided from that line, not changed blind.
_QTY_LOGGED = False


def _dec(value: object) -> Decimal:
    return to_decimal(value, Decimal(0))


def _maybe(value: object) -> Decimal | None:
    """A figure the venue may leave out: None when missing or not a number, never a real 0."""
    try:
        return to_decimal(value)
    except (ArithmeticError, TypeError, ValueError):
        return None


def _log_available(book: dict, stamp: datetime | None) -> None:
    """Once per process: how many levels of this book have ``available_quantity`` != ``quantity``, the
    summed difference (quantity minus available), and the age of the book's own timestamp."""
    global _QTY_LOGGED
    if _QTY_LOGGED:
        return
    _QTY_LOGGED = True
    n = differ = absent = 0
    diff = Decimal(0)
    for lv in [*book.get("bids", []), *book.get("asks", [])]:
        if not isinstance(lv, dict):
            continue
        n += 1
        qty, avail = _maybe(lv.get("quantity")), _maybe(lv.get("available_quantity"))
        if avail is None:
            absent += 1
        elif qty is not None and avail != qty:
            differ += 1
            diff += qty - avail
    age = f"{(datetime.now(UTC) - stamp).total_seconds():.0f} s" if stamp is not None else "none sent"
    log.info("temple: first book read (%s): %d of %d levels have available_quantity != quantity, "
             "quantity - available summed %s; %d levels without available_quantity; book timestamp age %s",
             book.get("symbol"), differ, n, diff, absent, age)


def _ts(value: object) -> datetime:
    """Timestamps are RFC 3339 strings in the SDK types; epoch milliseconds are accepted too."""
    if isinstance(value, int | float) or (isinstance(value, str) and value.isdigit()):
        return datetime.fromtimestamp(int(value) / 1000, tz=UTC)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def wire_symbol(symbol: str) -> str:
    """``CC/USDCx`` -> ``Amulet/USDCx``, as Temple's market routes expect."""
    return re.sub(r"\bCC\b", "Amulet", symbol)


def _rfc3339(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class TempleAdapter(OrderTradingAdapter):
    """Temple: settled volume without a key; books, tickers and (opt-in) trading with one."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str = MAINNET_BASE_URL,
        client: httpx.AsyncClient | None = None,
        trading: bool = False,
    ) -> None:
        self._key = api_key if api_key is not None else os.getenv(API_KEY_ENV)
        self._base = base_url.rstrip("/")
        self._client = client
        self._trading = trading

    @property
    def has_key(self) -> bool:
        return bool(self._key)

    # === plumbing ========================================================

    async def _get(self, path: str, params: dict | None = None, *, keyed: bool = True) -> object:
        if self._client is None:
            raise VenueRequestError("adapter is not connected; call connect() first")
        if keyed and not self._key:
            raise VenueAuthError(f"GET {path}: Temple market data needs an API key ({API_KEY_ENV})")
        headers = {"X-API-Key": self._key} if keyed else None
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            resp = await self._client.get(f"{self._base}{path}", params=clean or None, headers=headers)
        except httpx.HTTPError as exc:
            raise VenueRequestError(f"GET {path}: {exc}") from exc
        if resp.status_code in (401, 403):
            raise VenueAuthError(f"GET {path}: HTTP {resp.status_code}: {resp.text.strip()[:200]}")
        if resp.status_code >= 400:
            raise VenueRequestError(f"GET {path}: HTTP {resp.status_code}: {resp.text.strip()[:200]}")
        return resp.json()

    async def _post(self, path: str, body: dict | None = None) -> object:
        if not self._trading:
            raise TradingDisabledError(f"POST {path}: build TempleAdapter(trading=True) to trade")
        if self._client is None:
            raise VenueRequestError("adapter is not connected; call connect() first")
        if not self._key:
            raise VenueAuthError(f"POST {path}: Temple trading needs an API key ({API_KEY_ENV})")
        try:
            resp = await self._client.post(f"{self._base}{path}", json=body or {}, headers={"X-API-Key": self._key})
        except httpx.HTTPError as exc:
            raise VenueRequestError(f"POST {path}: {exc}") from exc
        if resp.status_code in (401, 403):
            raise VenueAuthError(f"POST {path}: HTTP {resp.status_code}: {resp.text.strip()[:200]}")
        if resp.status_code >= 400:
            raise VenueRequestError(f"POST {path}: HTTP {resp.status_code}: {resp.text.strip()[:300]}")
        return resp.json() if resp.content.strip() else {}

    # === settled volume (no key) =========================================

    async def settled_volume(self, hours: int = 24, end: datetime | None = None) -> dict:
        """USD volume and trade count per market over the last ``hours``."""
        end = end or datetime.now(UTC)
        raw = await self._get("/api/exchange/settled_volume",
                              {"start_time": _rfc3339(end - timedelta(hours=hours)), "end_time": _rfc3339(end)},
                              keyed=False)
        if not isinstance(raw, dict) or not isinstance(raw.get("markets"), list):
            raise VenueRequestError(f"unexpected settled_volume response: {raw!r}")
        return raw

    async def listed_volumes(self) -> dict[str, tuple[Decimal | None, Decimal | None]]:
        """Every market Temple lists on its public tickers (no key): ``{"cSOL/SBC": (24h volume in the quote
        token, last price)}``. The settled-volume report leaves out the markets quoted in anything but a
        dollar of its own (cSOL/SBC, CBTC/eXAU, 30 Dec 2026); on every market both hold, the two figures
        were equal to the dollar that day, so this one counts settled trades too."""
        raw = await self._get("/api/exchange/tickers", keyed=False)
        if not isinstance(raw, list) or not raw:
            raise VenueRequestError(f"unexpected tickers response: {raw!r}"[:300])
        out = {}
        for t in raw:
            base, quote = t.get("base_currency"), t.get("target_currency")
            if base and quote:
                out[f"{base}/{quote}"] = (_maybe(t.get("target_volume")), _maybe(t.get("last_price")))
        return out

    # === MarketDataAdapter ===============================================

    async def connect(self) -> None:
        """Open the client and check Temple answers: its keyless settled volume, or, with a key, its
        keyed ticker when the keyless route fails (its books then still read; 2026-10-15 replay)."""
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0)
        try:
            await self.settled_volume(1)
        except VenueError:
            if not self._key:
                raise
            await self._get("/api/v1/market/ticker")

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def markets(self) -> list[Market]:
        """Every listed market with a key (from the ticker); without one, those that settled in 24 h."""
        if self._key:
            raw = await self._get("/api/v1/market/ticker")
            symbols = [t["symbol"] for t in self._list(raw, "tickers")]
        else:
            symbols = [mk["symbol"] for mk in (await self.settled_volume(24))["markets"]]
        out = []
        for symbol in symbols:
            mk = {"symbol": symbol}
            base, _, quote = mk["symbol"].partition("/")
            out.append(Market(symbol=mk["symbol"], base=base, quote=quote, is_trading=True,
                              tick_size=Decimal(0), min_order_size=Decimal(0), size_step=Decimal(0),
                              min_notional=Decimal(0), max_leverage=Decimal(1), funding_interval_minutes=0))
        return out

    @staticmethod
    def _list(raw: object, field: str) -> list[dict]:
        if not isinstance(raw, dict) or not isinstance(raw.get(field), list):
            raise VenueRequestError(f"unexpected response, no {field!r} list: {raw!r}"[:300])
        return raw[field]

    async def tickers(self, symbol: str | None = None) -> list[Ticker]:
        """24h stats per market. Temple's ticker has no bid/ask; read ``order_book`` for those.
        ``turnover_24h`` is Temple's own ``quote_volume_24h_usd``."""
        raw = await self._get("/api/v1/market/ticker", {"symbol": wire_symbol(symbol) if symbol else None})
        # a figure Temple leaves out is None, not a real 0 (the row is kept: its symbol is what the
        # collector reads books by)
        return [
            Ticker(
                symbol=t["symbol"], last_price=_maybe(t.get("last_price")), index_price=Decimal(0),
                mark_price=Decimal(0), open_interest=Decimal(0), volume_24h=_maybe(t.get("volume_24h")),
                turnover_24h=_maybe(t.get("quote_volume_24h_usd")), funding_rate=Decimal(0),
                next_funding_time=None, best_bid=None, best_ask=None,
            )
            for t in self._list(raw, "tickers")
        ]

    async def order_book(self, symbol: str, depth: int = 50) -> OrderBook:
        """``depth`` price levels a side; 0 asks for every level (Temple's API reference, getOrderbook:
        "0 or omitted for all levels")."""
        return self.keyed_book(await self.keyed_answer(symbol, depth), symbol)

    async def keyed_answer(self, symbol: str, depth: int = 50) -> object:
        """The keyed order book as Temple sends it, for ``keyed_book``."""
        return await self._get("/api/v1/market/orderbook", {"symbol": wire_symbol(symbol), "levels": depth})

    @staticmethod
    def keyed_book(raw: object, symbol: str) -> OrderBook:
        """The book in ``keyed_answer``."""
        book = raw.get("orderbook") if isinstance(raw, dict) else None
        if not isinstance(book, dict) or "bids" not in book:
            raise VenueRequestError(f"unexpected orderbook response: {raw!r}")
        stamp = _ts(book["timestamp"]) if book.get("timestamp") else None
        # strict: a renamed ``quantity`` or ``price`` raises here instead of every level reading 0 and the
        # book going one-sided with no error recorded (adapters audit, 30 Nov 2026)
        out = OrderBook(
            symbol=book.get("symbol", symbol),
            timestamp=stamp or datetime.now(UTC),
            bids=book_levels(((lv.get("price"), lv.get("quantity")) for lv in book["bids"] or [] if isinstance(lv, dict)),
                             strict=True),
            asks=book_levels(((lv.get("price"), lv.get("quantity")) for lv in book.get("asks") or []
                              if isinstance(lv, dict)), strict=True),
        )
        _log_available(book, stamp)
        return out

    async def public_order_book(self, symbol: str) -> OrderBook:
        """The whole book of ``CC/USDC`` from Temple's public route, no key. Both sides are empty for a market that is
        closed or that Temple does not have: the route does not tell the two apart (see the module note)."""
        raw = await self._get("/api/exchange/orderbook", {"ticker_id": symbol.replace("/", "_"), "depth": PUBLIC_DEPTH}, keyed=False)
        if not isinstance(raw, dict) or not isinstance(raw.get("bids"), list) or not isinstance(raw.get("asks"), list):
            raise VenueRequestError(f"unexpected public orderbook response: {raw!r}"[:300])
        pair = lambda lv: tuple(lv[:2]) if isinstance(lv, list) and len(lv) >= 2 else (None, None)  # noqa: E731
        return OrderBook(symbol=symbol, timestamp=_ts(raw["timestamp"]) if raw.get("timestamp") else datetime.now(UTC),
                         bids=book_levels(map(pair, raw["bids"]), strict=True),
                         asks=book_levels(map(pair, raw["asks"]), strict=True))

    async def recent_trades(self, symbol: str, limit: int = 50) -> list[Trade]:
        raw = await self._get("/api/v1/market/trades", {"symbol": wire_symbol(symbol), "limit": min(limit, 500)})
        trades = [
            Trade(trade_id=str(t["trade_id"]), symbol=t.get("symbol", symbol),
                  side=Side.SELL if str(t.get("side", "")).lower() == "sell" else Side.BUY,
                  price=_dec(t["price"]), size=_dec(t["quantity"]), timestamp=_ts(t["created_at"]))
            for t in self._list(raw, "trades")
        ]
        return sorted(trades, key=lambda t: t.timestamp, reverse=True)

    async def funding_history(self, symbol: str, limit: int = 50) -> list[FundingRate]:
        return []

    # === trading =========================================================

    async def trading_status(self) -> dict:
        """What stands between this account and a fill: linked wallet, delegation, fee balance."""
        deleg = await self._get("/api/trading/delegation")
        bal = await self._get("/api/trading/balances")
        fees = (bal or {}).get("fee_balances") or []
        fee_available = sum((_dec(f.get("available")) for f in fees), Decimal(0))
        linked = (deleg or {}).get("linked_parties") or []
        delegations = (deleg or {}).get("delegations") or []
        return {
            "linked_parties": len(linked),
            "delegations": len(delegations),
            "fee_available_usdcx": fee_available,
            "ready": bool(linked) and bool(delegations) and fee_available > 0,
        }

    async def balances(self) -> list[Balance]:
        raw = await self._get("/api/trading/balances")
        return [
            Balance(instrument=Instrument(admin="", id=b["asset"]), symbol=b["asset"], name=b["asset"],
                    unlocked=_dec(b.get("unlocked")), locked=_dec(b.get("locked")) + _dec(b.get("in_flight")))
            for b in ((raw or {}).get("balances") or [])
        ]

    async def open_orders(self, symbol: str | None = None) -> list[Order]:
        raw = await self._get("/api/trading/orders/active", {"symbol": wire_symbol(symbol) if symbol else None})
        return [self._order(o) for o in ((raw or {}).get("orders") or [])]

    @staticmethod
    def _order(o: dict, fallback: dict | None = None) -> Order:
        """One order record; ``fallback`` fills what an unverified response may leave out."""
        f = fallback or {}
        side = str(o.get("side", f.get("side", ""))).lower()
        stamp = o.get("created_at")
        return Order(
            order_id=str(o.get("order_id") or o.get("id") or o.get("request_id") or ""),
            symbol=o.get("symbol", f.get("symbol", "")),
            side=Side.SELL if side == "sell" else Side.BUY,
            price=_dec(o.get("price", f.get("price"))),
            quantity=_dec(o.get("quantity", f.get("quantity"))),
            status=str(o.get("status", "submitted")),
            created_at=_ts(stamp) if stamp else None,
            raw=o,
        )

    async def place_limit_order(
        self,
        symbol: str,
        side: Side,
        quantity: Decimal,
        price: Decimal,
        *,
        post_only: bool = False,
        expires_at: datetime | None = None,
    ) -> Order:
        if quantity <= 0 or price <= 0:
            raise VenueRequestError("quantity and price must be positive")
        body: dict = {"symbol": wire_symbol(symbol), "side": side.value, "quantity": float(quantity),
                      "price": float(price), "order_type": "limit"}
        if post_only:
            body["order_subtype"] = "post_only"
        if expires_at:
            body["expires_at"] = _rfc3339(expires_at)
        raw = await self._post("/api/trading/orders", body)
        record = raw.get("order", raw) if isinstance(raw, dict) else {}
        return self._order(record if isinstance(record, dict) else {}, fallback=body | {"symbol": symbol})

    async def cancel_order(self, order_id: str) -> bool:
        if not order_id:
            raise VenueRequestError("order_id is required")
        raw = await self._post(f"/api/trading/orders/{order_id}/cancel")
        return bool(isinstance(raw, dict) and raw.get("success", True))

    async def cancel_all(self, symbol: str | None = None) -> int:
        raw = await self._post("/api/trading/orders/cancel-all", {"symbol": wire_symbol(symbol)} if symbol else None)
        if not isinstance(raw, dict):
            return 0
        for k in ("cancelled_count", "canceled_count", "count", "cancelled", "canceled"):
            v = raw.get(k)
            if isinstance(v, int):
                return v
            if isinstance(v, list):
                return len(v)
        return 0
