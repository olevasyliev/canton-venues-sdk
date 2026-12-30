"""Supanova public market data: its CC pools and their reserves, no key.

Supanova is a launchpad on Canton (coins on a bonding curve, then a pool of their own) that since 28 Dec 2026
also runs pools of tokens issued elsewhere against Canton Coin. ``GET /api/v1/pools`` answers without a key with
every one of those pools; its launch coins, their curves and its market API are not read here. Shapes were checked
against ``https://launch-api.supanova.app`` on 2026-12-30; the contract is docs.supanova.app/openapi/openapi.json.

Venue-shape notes:

- Each pool names its token's instrument admin and id, so it matches other venues' tokens by issuer. The other
  side is always Canton Coin, which the route calls ``CC`` and names no issuer for: the caller says what CC is.
- ``feeBps`` is the trading fee, 100 on every pool on 2026-12-30. "On a buy it comes out of the CC you pay, before
  it reaches the curve or pool. On a sell it comes out of the CC you receive" (docs.supanova.app/launchpad/fees).
- ``volume24hCc`` is the pool's own 24h volume in Canton Coin.
- ``paused`` and ``halted`` pools do not trade and are left out.
"""

from __future__ import annotations

import logging
from decimal import Decimal

import httpx

from ..core.models import Instrument, to_decimal
from ..core.venue import VenueRequestError
from .reserves import ReservePool

log = logging.getLogger("cantonvenues")

BASE_URL = "https://launch-api.supanova.app/api/v1"
DOCS_FEE = "pool feeBps; docs.supanova.app/launchpad/fees"
CC_ID = "Amulet"


class SupanovaPublicData:
    """Read-only Supanova pools. ``cc_admin`` is Canton Coin's issuer, given to each pool's CC side."""

    def __init__(self, *, base_url: str = BASE_URL, cc_admin: str = "", client: httpx.AsyncClient | None = None) -> None:
        self._base = base_url.rstrip("/")
        self._client = client
        self.cc_admin = cc_admin
        # each pool's own 24h volume in Canton Coin, from the last ``pools`` read; a pool that gives none is left out
        self.volume_cc: dict[str, Decimal] = {}

    async def __aenter__(self) -> SupanovaPublicData:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def connect(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0)
        await self.pools()

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def pools(self) -> list[ReservePool]:
        if self._client is None:
            raise VenueRequestError("not connected; call connect() first")
        try:
            resp = await self._client.get(f"{self._base}/pools")
        except httpx.HTTPError as exc:
            raise VenueRequestError(f"GET /pools: {exc}") from exc
        if resp.status_code >= 400:
            raise VenueRequestError(f"GET /pools: HTTP {resp.status_code}: {resp.text.strip()[:200]}")
        raw = resp.json()
        rows = raw.get("pools") if isinstance(raw, dict) else None
        if not isinstance(rows, list):
            raise VenueRequestError(f"unexpected /pools response: {str(raw)[:200]}")
        out, volume = [], {}
        for p in rows:
            try:  # one malformed row is skipped, not the whole venue
                if p.get("paused") or p.get("halted"):
                    continue
                pool = self._pool(p)
            except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
                log.warning("supanova: pool row skipped: %r", exc)
                continue
            if pool.reserve_a <= 0 or pool.reserve_b <= 0:
                continue
            out.append(pool)
            try:
                traded = to_decimal(p["volume24hCc"])
            except (KeyError, TypeError, ValueError, ArithmeticError):
                continue  # its volume is unknown, its reserves are not
            if traded >= 0:
                volume[pool.pool_id] = traded
        self.volume_cc = volume
        return out

    def _pool(self, p: dict) -> ReservePool:
        x = p["asset"]
        return ReservePool(
            venue="supanova",
            pool_id=p["poolId"],
            symbol_a="CC",
            symbol_b=x["id"],  # ``symbol`` comes in capitals (NVDAE for NVDAe)
            token_a=Instrument(admin=self.cc_admin, id=CC_ID),
            token_b=Instrument(admin=x["admin"], id=x["id"]),
            reserve_a=to_decimal(p["reserveCc"]),
            reserve_b=to_decimal(p["reserveX"]),
            fee=Decimal(p["feeBps"]) / 10_000,
            fee_source=DOCS_FEE,
        )
