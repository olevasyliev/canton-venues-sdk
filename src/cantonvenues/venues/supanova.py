"""Supanova public market data: its CC pools and their reserves, and what its launched coins trade, no key.

Supanova is a launchpad on Canton (coins on a bonding curve, then a pool of their own) that since 28 Dec 2026
also runs pools of tokens issued elsewhere against Canton Coin. ``GET /api/v1/pools`` answers without a key with
every one of those pools. Its launch coins and their curves are not read as markets, only their 24h volume (``coins_volume``).
Shapes were checked against ``https://launch-api.supanova.app`` on 2026-12-30 and 31; the contract is docs.supanova.app/openapi/openapi.json.

Venue-shape notes:

- Each pool names its token's instrument admin and id, so it matches other venues' tokens by issuer. The other
  side is always Canton Coin, which the route calls ``CC`` and names no issuer for: the caller says what CC is.
- ``feeBps`` is the trading fee, 100 on every pool on 2026-12-30. "On a buy it comes out of the CC you pay, before
  it reaches the curve or pool. On a sell it comes out of the CC you receive" (docs.supanova.app/launchpad/fees).
- ``volume24hCc`` is the pool's own 24h volume in Canton Coin.
- ``paused`` and ``halted`` pools do not trade and are left out.
- A launched coin's ``volume24h`` is not in dollars: it is in Canton Coin, or, for a coin that names a ``baseAsset``, in
  units of that asset ("every amount of such a coin named '...Cc' or described as CC (...) is in this asset's units",
  openapi.json). On 2026-12-31 the 1,049,822 CC of the coins without one was the ``volume24hCc`` of ``/tokens/summary``.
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
COIN_PAGES = 10  # of 100 coins, the largest volume first: one page held all 44 that traded on 2026-12-31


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

    async def coins_volume(self) -> dict[tuple[str, str], Decimal]:
        """What the coins launched on Supanova traded in 24 hours, added up by the asset their volume is in: its issuer and
        id, ``(cc_admin, "Amulet")`` for Canton Coin. None of it is in ``pools``, whose tokens are issued elsewhere. A row
        that does not parse raises: a sum without it would read as whole."""
        if self._client is None:
            raise VenueRequestError("not connected; call connect() first")
        out: dict[tuple[str, str], Decimal] = {}
        seen: set[str] = set()
        cursor = None
        for _ in range(COIN_PAGES):
            params = {"limit": "100", "sort": "volume_24h", **({"cursor": cursor} if cursor else {})}
            try:
                resp = await self._client.get(f"{self._base}/tokens", params=params)
            except httpx.HTTPError as exc:
                raise VenueRequestError(f"GET /tokens: {exc}") from exc
            if resp.status_code >= 400:
                raise VenueRequestError(f"GET /tokens: HTTP {resp.status_code}: {resp.text.strip()[:200]}")
            try:
                raw = resp.json()
                rows, page = raw["items"], raw["page"]
                volumes = [to_decimal(x["volume24h"]) for x in rows]
                for x, v in zip(rows, volumes, strict=True):
                    if x["id"] in seen:  # it moved down a page while we read
                        continue
                    seen.add(x["id"])
                    base = x.get("baseAsset")
                    key = (base["admin"], base["id"]) if base else (self.cc_admin, CC_ID)
                    out[key] = out.get(key, Decimal(0)) + v
                if not page["hasMore"] or not volumes or volumes[-1] <= 0:  # past the last coin that traded
                    return {k: v for k, v in out.items() if v > 0}
                cursor = page["nextCursor"]
            except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                raise VenueRequestError(f"unexpected /tokens response: {exc!r}") from exc
        raise VenueRequestError(f"more than {COIN_PAGES * 100} coins with volume")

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
