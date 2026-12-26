"""Rocky's candles stopped counting trades on 25 Dec 2026 at 17:00 UTC while its trades went on: the prices
kept moving, volume and trade count read 0, and the site went from $334K down to $0.00 by 26 Dec 19:42."""

from __future__ import annotations

import sys
import time
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).parent))

import venue_history  # noqa: E402
import volume_ledger  # noqa: E402
import weekly as wk  # noqa: E402
from test_audit_collect_2026_11_30 import _rocky, _row, _tick  # noqa: E402
from test_rocky_adapter import SPOT_INFO  # noqa: E402
from test_rocky_adapter import _adapter as _rocky_adapter  # noqa: E402

from cantonvenues import RockyAdapter  # noqa: E402

DAY = 86400
D26 = 1798243200  # 26 Dec 2026 00:00 UTC
# CBTC-USDCX, the hour from 26 Dec 19:00 UTC, as Rocky answered it at 19:57 with 1,000 trades in its list
DEAD = [1798311600000, "49567.11", "49630.48", "49335.10", "49514.99", "0", 1798315199999, "0", 0, "0", "0", "0"]
COUNTED = [1798214400000, "49400", "49500", "49300", "49450", "0.374", 1798217999999, "18508", 644, "0", "0", "0"]


def _hour(ago: int, usd: str, trades: int, high: str = "83700", low: str = "83600") -> dict:
    return {"t": int(time.time()) // 3600 * 3600 - ago * 3600, "quote_volume": D(usd), "trades": trades,
            "high": D(high), "low": D(low), "close": D("83690")}


def _cbtc(candles: list[dict], ticker: str = "0"):
    return _rocky([SimpleNamespace(symbol="CBTC-USDCX", turnover_24h=D(ticker), last_price=D("83690"))],
                  {"CBTC-USDCX": candles, "CC-USDCX": candles})


async def test_a_candle_that_moved_without_a_trade_was_not_counted():
    async with _rocky_adapter({"/api/v3/exchangeInfo": SPOT_INFO, "/api/v3/klines": [COUNTED, DEAD]}) as rocky:
        counted, dead = await rocky.volume_candles("CBTC-USDCX")
    assert not RockyAdapter.uncounted(counted) and RockyAdapter.uncounted(dead)
    assert not RockyAdapter.uncounted({**dead, "high": dead["low"]})  # an hour nobody traded in stands still
    assert not RockyAdapter.uncounted({**dead, "high": None})  # no price given proves nothing


def test_a_day_rocky_did_not_count_is_unknown_not_zero(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch, optional={"rocky": _cbtc([_hour(1, "0", 0), _hour(0, "0", 0)])})
    row = _row(out, "rocky")
    assert row["status"] == "priced" and row["volume_24h_usd"] is None  # was 0.0


def test_one_uncounted_hour_makes_the_day_unknown_and_the_ticker_does_not_stand_in(tmp_path, monkeypatch):
    # the hours before the break and after a repair are right, their sum is not the day's volume
    day = [_hour(3, "18508", 644), _hour(2, "0", 0), _hour(1, "900", 30)]
    out = _tick(tmp_path, monkeypatch, optional={"rocky": _cbtc(day, ticker="250.9")})
    assert _row(out, "rocky")["volume_24h_usd"] is None


def test_hours_without_a_trade_still_count_as_zero(tmp_path, monkeypatch):
    day = [_hour(2, "1000", 3), _hour(1, "0", 0, "83690", "83690")]
    out = _tick(tmp_path, monkeypatch, optional={"rocky": _cbtc(day)})
    row = _row(out, "rocky")
    assert row["volume_24h_usd"] == pytest.approx(2000) and "volume_partial" not in row


def test_rockys_day_record_refuses_a_day_it_did_not_count():
    def get(url, params):
        if url.endswith("exchangeInfo"):
            return {"symbols": [{"symbol": "CBTC-USDCX"}, {"symbol": "MOD-USDM1"}]}
        c = {"CBTC-USDCX": [D26 * 1000, *DEAD[1:]],
             "MOD-USDM1": [D26 * 1000, "1.02", "1.03", "1.00", "1.02", "245", 0, "250.9", 4, "0", "0", "0"]}
        return [c[params["symbol"]]] if params["symbol"] in c else []
    with pytest.raises(ValueError, match="CBTC-USDCX: its price moved and no trade was counted"):
        wk.rocky_day(get, D26)  # was $250.90 for the day


def test_the_samples_of_the_break_are_a_gap_and_no_day_comes_from_them():
    at = [D26 - 8 * 3600, D26 - 7 * 3600 + 240, D26 + 1440, D26 + DAY + 60]
    hist = {"hourly": {"t": at, "venues": {"rocky": {"spot_volume": [333004.06, 178070.32, 170354.44, 5.0],
                                                     "perp_volume": [1.0, 2.0, 3.0, 4.0]},
                                           "kora": {"spot_volume": [7.0, 7.0, 7.0, 7.0]}}}}
    assert venue_history.drop_misread(hist) == 2 and venue_history.drop_misread(hist) == 0
    v = hist["hourly"]["venues"]
    assert v["rocky"]["spot_volume"] == [333004.06, None, None, 5.0]
    assert v["rocky"]["perp_volume"] == [1.0, 2.0, 3.0, 4.0] and v["kora"]["spot_volume"] == [7.0] * 4
    assert venue_history.drop_misread({}) == 0


def test_the_outside_record_is_no_figure_for_rocky_since_its_ticker_broke():
    points = [[t, 23.0 + n] for n, t in enumerate(range(D26 - 6 * DAY, D26 + DAY, DAY))]
    old = [1793145600 - DAY, 869477.0]  # 27 Oct 2026, the last day it could read
    hist = {"daily": {"rocky": {"source": "defillama", "t": D26 + 2 * DAY, "points": [old, *points]},
                      "cantex": {"source": "defillama", "t": D26 + 2 * DAY, "points": points}}}
    row = volume_ledger.venue_days(hist, {}, "rocky", [D26 - DAY])[0]
    assert row["usd"] is None and row["check"] == "none"  # was $28.00
    assert volume_ledger.venue_days(hist, {}, "rocky", [old[0]])[0]["usd"] == 869477.0
    assert volume_ledger.venue_days(hist, {}, "cantex", [D26 - DAY])[0]["source"] == "outside"
    assert set(wk.day_figures(hist, {}, "rocky")[0]) == {old[0]}
    assert len(wk.day_figures(hist, {}, "cantex")[0]) == 7
