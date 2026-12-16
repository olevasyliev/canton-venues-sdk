"""A Rocky market listed before its first trade (CHYPE-MOD, 16 Dec 2026) answers no candles and a ticker of
0: it read unknown, and Rocky's whole 24h total said partial on its venue page and in the self-check. Its own
trade list says it never traded, so its 24h volume is $0. A market whose trade list shows a trade in the last
day, or does not answer, stays unknown: an empty candle answer alone is still no figure (30 Nov 2026)."""

from __future__ import annotations

import sys
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_audit_collect_2026_11_30 import _candle, _rocky, _row  # noqa: E402
from test_accuracy_batch1 import _tick  # noqa: E402
from test_rocky_adapter import SPOT_INFO  # noqa: E402
from test_rocky_adapter import _adapter as _rocky_adapter  # noqa: E402

from cantonvenues import VenueRequestError  # noqa: E402

D = Decimal
TICKER = [SimpleNamespace(symbol="CBTC-USDCX", turnover_24h=D(0), last_price=D("83690"))]


def _trade(age_s: int) -> SimpleNamespace:
    return SimpleNamespace(timestamp=datetime.fromtimestamp(time.time() - age_s, UTC))


def _rocky_row(tmp_path, monkeypatch, trades) -> dict:
    """CBTC-USDCX with a candle; CC-USDCX with none, and ``trades`` as its trade list (a callable may raise)."""
    rocky = _rocky(TICKER, {"CBTC-USDCX": [_candle("1000", "83690")]})
    rocky.reads["recent_trades"] = trades
    return _row(_tick(tmp_path, monkeypatch, optional={"rocky": rocky}), "rocky")


def test_a_market_that_never_traded_counts_as_zero_not_partial(tmp_path, monkeypatch):
    row = _rocky_row(tmp_path, monkeypatch, lambda s, *_: [])
    assert row["volume_24h_usd"] == pytest.approx(1000)
    assert row["markets_24h_usd"]["CC-USDCX"] == 0
    assert "volume_partial" not in row and "volume_missing_markets" not in row


def test_a_market_last_traded_over_a_day_ago_counts_as_zero(tmp_path, monkeypatch):
    row = _rocky_row(tmp_path, monkeypatch, lambda s, *_: [_trade(30 * 3600)])
    assert row["markets_24h_usd"]["CC-USDCX"] == 0 and "volume_partial" not in row


def test_a_market_that_traded_today_with_no_candles_stays_unknown(tmp_path, monkeypatch):
    row = _rocky_row(tmp_path, monkeypatch, lambda s, *_: [_trade(600)])
    assert row["volume_partial"] is True and row["volume_missing_markets"] == ["CC-USDCX"]


def test_a_trade_list_that_does_not_answer_proves_nothing(tmp_path, monkeypatch):
    def down(*_):
        raise VenueRequestError("GET /trades: HTTP 502")
    row = _rocky_row(tmp_path, monkeypatch, down)
    assert row["volume_partial"] is True and row["volume_missing_markets"] == ["CC-USDCX"]


async def test_the_adapter_refuses_a_trade_answer_that_is_not_a_list():
    # an error object read as "no trades" would have counted the market at $0
    body = {"code": -1121, "msg": "Invalid symbol."}
    async with _rocky_adapter({"/api/v3/exchangeInfo": SPOT_INFO, "/api/v3/trades": body}) as rocky:
        with pytest.raises(VenueRequestError, match="unexpected /trades"):
            await rocky.recent_trades("CHYPE-MOD", 1)
    async with _rocky_adapter({"/api/v3/exchangeInfo": SPOT_INFO, "/api/v3/trades": []}) as rocky:
        assert await rocky.recent_trades("CHYPE-MOD", 1) == []
