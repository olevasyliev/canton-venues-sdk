"""Each venue's 24h volume is read a second time by another route of its own (crosscheck.second_figures), and a weekly
post waits while the two disagree."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import crosscheck as cc  # noqa: E402
import selfcheck  # noqa: E402

NOW = datetime(2026, 12, 30, 12, 30, tzinfo=UTC)
T = NOW.timestamp()


def _pub(**vol) -> dict:
    return {"venues": {s: {"t": int(T) - 60, "figures": {"spot_volume": v}} for s, v in vol.items()}}


def _get(url: str, params=None):
    """Kora: $100 an hour on one dollar market, and one quoted in gold. Edel: $50 an hour."""
    hours = [int(T) // 3600 * 3600 - 3600 * k for k in range(26)]
    if url == f"{cc.KORA}/markets":
        return {"markets": [{"symbol": "CC-USDCx", "quote": "USDCx"}, {"symbol": "CBTC-eXAU", "quote": "eXAU"}]}
    if url == f"{cc.KORA}/exchange/candlesticks/CC-USDCx":
        return {"candles": [{"openTime": datetime.fromtimestamp(h, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "v": "1000", "c": "0.1"} for h in hours]}
    if url == f"{cc.EDEL}/markets":
        return [{"symbol": "SPYe/USDCx"}]
    if url == f"{cc.EDEL}/markets/SPYe%2FUSDCx/candles":
        return [[h * 1000, 0, 0, 0, 500.0, 0.1] for h in hours]
    raise OSError(url)


def test_the_window_is_the_last_24_hours_to_the_minute():
    got = cc.second_figures(_get, NOW, _pub(kora=2400, edel=1200))
    # 12:30: 23 whole hours, the one under way and half of the one the window starts in
    assert got[("kora", "spot_volume")][0] == pytest.approx(2450) and got[("edel", "spot_volume")][0] == pytest.approx(1225)
    assert set(got) == {("kora", "spot_volume"), ("edel", "spot_volume")}  # only venues whose volume we show


def test_one_venue_or_one_market_is_asked_alone():
    """What the collector asks at the reading that raises a doubt (31 Dec 2026): the same routes, by market."""
    asked = []

    def get(url, params=None):
        asked.append(url)
        return _get(url, params)
    by, source = cc.second_volume("kora", get, NOW)
    assert by == {"CC-USDCx": pytest.approx(2450)} and source == "Kora's own hourly candles"
    assert asked == [f"{cc.KORA}/markets", f"{cc.KORA}/exchange/candlesticks/CC-USDCx"]
    asked.clear()
    assert cc.second_volume("kora", get, NOW, only={"trUSD-USDCx"})[0] == {} and asked == [f"{cc.KORA}/markets"]
    tick = [{"base_currency": "CBTC", "target_currency": "CC", "base_volume": "1", "target_volume": "1000"},
            {"base_currency": "CC", "target_currency": "USDCx", "base_volume": "500", "target_volume": "50"}]
    by, _ = cc.second_volume("cantex", lambda url, params=None: tick, NOW, cc_usd=0.1)
    assert by == {"CBTC/CC": pytest.approx(100), "CC/USDCx": pytest.approx(50)}


def test_a_volume_that_disagrees_is_told_and_holds_the_weekly_post(tmp_path):
    state: dict = {}
    text, rows = cc.run(_pub(kora=245_000), get=_get, now=NOW, state=state)
    assert "kora spot_volume: card $245.0K, Kora&#x27;s own hourly candles" in text
    assert state["disagree"]["figures"][0].startswith("kora spot_volume: $245.0K")
    state["disagree"]["t"] = int(__import__("time").time())
    (tmp_path / "crosscheck.json").write_text(json.dumps(state))
    assert "kora" in selfcheck.held(tmp_path, "weekly", {"t": 1})
    state["disagree"]["t"] -= 27 * 3600
    (tmp_path / "crosscheck.json").write_text(json.dumps(state))
    assert selfcheck.held(tmp_path, "weekly", {"t": 1}) is None


def test_volumes_that_agree_hold_nothing(tmp_path):
    state: dict = {}
    cc.run(_pub(kora=2440), get=_get, now=NOW, state=state)
    assert state["disagree"]["figures"] == []


def test_a_second_route_that_does_not_answer_is_told_once_and_is_no_disagreement():
    state: dict = {}
    text, _ = cc.run(_pub(cantex=1e6), get=_get, now=NOW, state=state)
    assert "cantex (its second volume route)" in text and state["disagree"]["figures"] == []
    again, _ = cc.run(_pub(cantex=1e6), get=_get, now=NOW, state=state)
    assert again is None


def test_a_venue_not_read_is_not_told_as_a_card_that_disagrees():
    get = lambda url, params=None: _get(url, params)  # noqa: E731
    assert "kora spot_volume" in cc.run(_pub(kora=245_000), get=get, now=NOW)[0]
    assert "kora spot_volume" not in (cc.run(_pub(kora=245_000), get=get, now=NOW, down=frozenset({"kora"}))[0] or "")
    state: dict = {}  # nor does its old card hold the weekly post, which adds up days already kept
    cc.run(_pub(kora=245_000), get=get, now=NOW, down=frozenset({"kora"}), state=state)
    assert state["disagree"]["figures"] == []
