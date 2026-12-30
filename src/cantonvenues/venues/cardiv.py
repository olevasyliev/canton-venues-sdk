"""Cardiv public market data: each market's own 24h volume, no key.

Cardiv is a central limit order book on Canton whose markets are quoted in Canton Coin, cETH and USDXLR
(CBTC/CC, CBTC/cETH, CC/USDXLR, CBTC/USDXLR and cETH/USDXLR on 2026-12-30). ``GET /api/v1/tickers`` answers without a
key with every market's last price, best bid and ask, and 24h volume in both its tokens. On 2026-12-30 each market's
``quoteVolume24h`` and trade count equalled the sum of its own trade list (``/api/v1/trades``) over the last 24 hours.

An order costs $1 to place and $0.50 to cancel, whatever its size, and a fill nothing (docs.cardiv.xyz/docs/trading/fees,
read 2026-12-30).
"""

from __future__ import annotations

import logging
from decimal import Decimal

import httpx

from ..core.models import to_decimal
from ..core.venue import VenueRequestError

log = logging.getLogger("cantonvenues")

BASE_URL = "https://api.cardiv.xyz/api"


class CardivPublicData:
    """Read-only Cardiv volume."""

    def __init__(self, *, base_url: str = BASE_URL, client: httpx.AsyncClient | None = None) -> None:
        self._base = base_url.rstrip("/")
        self._client = client

    async def __aenter__(self) -> CardivPublicData:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def connect(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0)
        await self.quote_volumes()

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def quote_volumes(self) -> dict[str, Decimal | None]:
        """Each market's 24h volume in its quote token, by pair ("CBTC/CC"); None where Cardiv gives no figure."""
        if self._client is None:
            raise VenueRequestError("not connected; call connect() first")
        try:
            resp = await self._client.get(f"{self._base}/v1/tickers")
        except httpx.HTTPError as exc:
            raise VenueRequestError(f"GET /v1/tickers: {exc}") from exc
        if resp.status_code >= 400:
            raise VenueRequestError(f"GET /v1/tickers: HTTP {resp.status_code}: {resp.text.strip()[:200]}")
        try:
            raw = resp.json()
        except ValueError as exc:
            raise VenueRequestError(f"GET /v1/tickers: not JSON: {resp.text.strip()[:200]}") from exc
        rows = raw.get("data") if isinstance(raw, dict) else None
        if not isinstance(rows, list):
            raise VenueRequestError(f"unexpected /v1/tickers response: {str(raw)[:200]}")
        out: dict[str, Decimal | None] = {}
        for x in rows:
            pair = x.get("pair") if isinstance(x, dict) else None
            if not isinstance(pair, str) or not all(pair.partition("/")[::2]):
                log.warning("cardiv: market row skipped: %s", str(x)[:120])
                continue
            try:
                vol = to_decimal(x.get("quoteVolume24h"))
            except (ArithmeticError, TypeError, ValueError):
                vol = None
            out[pair] = vol if vol is not None and vol >= 0 else None
        return out
