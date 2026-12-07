"""7 Dec 2026: a token's 24h change and chart come from Cantex's candles only where Cantex is a real part
of its market, and CHYPE is measured against HYPE. Each test fails on the code before the change."""

from __future__ import annotations

import sys
import time
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import collect  # noqa: E402
import model as m  # noqa: E402
from cantonvenues.venues.cantex_public import Candle  # noqa: E402
from test_accuracy_batch1 import _premium_rows, _tick  # noqa: E402

D = Decimal


def _bars(close: str, hours: int = 220) -> list:
    hour = (int(time.time()) // 3600) * 3600 * 1000
    return [Candle(hour - k * 3_600_000, D(close), D(close), D(close), D(close), D(1)) for k in range(hours)]


def _tokens(tmp_path, monkeypatch) -> dict:
    """The usual tick, plus fresh Cantex candles for CBTC (whose depth is Temple's book: the Cantex pool
    holds under 1% of it) at a price 26% over the pool's, and for eXAG (on Cantex alone)."""
    got = _tick(tmp_path, monkeypatch, cantex={
        "markets": [{"symbol": s, "source": "cantex"} for s in ("CC-USDCX", "CBTC-CC", "EXAG-CC")],
        "candles": {"CC-USDCX": _bars("0.118"), "CBTC-CC": _bars("900000"), "EXAG-CC": _bars("478")}})
    return {t["key"]: t for t in got["tokens"]["tokens"]}


def test_a_token_that_trades_elsewhere_is_not_drawn_from_cantex_candles(tmp_path, monkeypatch):
    cbtc = _tokens(tmp_path, monkeypatch)["CBTC"]
    cantex, depth = cbtc["venues"]["cantex"]["depth_1pct_usd"], cbtc["depth_1pct_usd"]
    assert cantex < collect.CANDLES_MIN_SHARE * depth  # the fixture is what the test says it is
    assert cbtc["history_source"] == "own samples"
    # the candles' price (900,000 CC a CBTC, $106K) is nowhere in its series: only our own Canton price
    assert cbtc["spark_7d"] and max(cbtc["spark_7d"]) < 100_000
    assert all(abs(v / cbtc["price_usd"] - 1) < 0.01 for v in cbtc["spark_7d"])


def test_a_token_on_cantex_alone_keeps_cantex_candles(tmp_path, monkeypatch):
    exag = _tokens(tmp_path, monkeypatch)["EXAG"]
    assert list(exag["venues"]) == ["cantex"]
    assert exag["history_source"] == "cantex candles" and len(exag["spark_7d"]) == 168
    assert exag["change_24h"] == 0  # flat candles: a change is computed, and it is theirs


def test_chype_is_measured_against_hype(tmp_path):
    now = int(time.time())
    assert m.REFERENCES["CHYPE"] == ("hyperliquid", "HYPE")
    assert "hyperliquid" in collect.PERP_SPOT.values()  # the id is already in every CoinGecko read
    pool = m.VenuePool("cantex", "CHYPE", D(100000), D("200"), D("0.003"), D("0.9"), lambda s, a: a, "cp", D("0.003"))
    gecko = {"hyperliquid": {"usd": 58.22, "last_updated_at": now},
             "canton-network": {"usd": 0.12, "last_updated_at": now}}
    row = _premium_rows(tmp_path, {"CHYPE": {"cantex": pool}}, {"CHYPE": D("58.33")}, gecko, now)["CHYPE"]
    assert row["status"] == "ok" and row["reference"] == "HYPE" and row["reference_id"] == "hyperliquid"
    assert abs(row["premium"] - (58.33 / 58.22 - 1)) < 1e-6


def test_chype_without_a_fresh_hype_price_shows_no_premium(tmp_path):
    now = int(time.time())
    pool = m.VenuePool("cantex", "CHYPE", D(100000), D("200"), D("0.003"), D("0.9"), lambda s, a: a, "cp", D("0.003"))
    gecko = {"hyperliquid": {"usd": 58.22, "last_updated_at": now - 3600},
             "canton-network": {"usd": 0.12, "last_updated_at": now}}
    row = _premium_rows(tmp_path, {"CHYPE": {"cantex": pool}}, {"CHYPE": D("58.33")}, gecko, now)["CHYPE"]
    assert row["status"] == "no reference price" and "premium" not in row


def test_the_summary_carries_what_a_token_row_carries_for_cc(tmp_path, monkeypatch):
    s = _tick(tmp_path, monkeypatch)["summary"]
    by_venue = s["cc_depth_by_venue"]
    # the fixture's CC markets: Cantex's thin CC/USDCx pool and Temple's deep book, which is nearly all of it
    assert set(by_venue) == {"cantex", "temple"} and by_venue["temple"] > 100 * by_venue["cantex"] > 0
    assert s["cc_depth_1pct_usd"] == pytest.approx(sum(by_venue.values()), abs=0.02)
    assert list(by_venue) == sorted(by_venue, key=by_venue.get, reverse=True)
    assert s["cc_change_7d"] == 0 and len(s["cc_spark_7d"]) == 168  # 220 flat hourly candles
    assert all(v == pytest.approx(0.118, rel=0.01) for v in s["cc_spark_7d"])
