"""Each venue's 24h volume is read a second time by another route of its own (crosscheck.second_figures), and a weekly
post waits while the two disagree."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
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
    assert selfcheck.held(tmp_path, "weekly", {"t": 1}) == state["disagree"]["figures"][0]
    state["disagree"]["t"] -= 27 * 3600  # no date ends it (31 Dec 2026), only the same route agreeing
    (tmp_path / "crosscheck.json").write_text(json.dumps(state))
    why = selfcheck.held(tmp_path, "weekly", {"t": 1})  # and with the daily run itself stopped, the skipped post's line says that
    assert why.startswith("kora spot_volume: $245.0K") and "The daily cross-check, which alone can end this, has not run since " in why
    assert "On hold while this stands: the Monday post in the channel" in text and "agree" in text


def _day_two(state, pub, tmp_path, **kw):
    for v in pub["venues"].values():
        v["t"] += 86400
    text, _ = cc.run(pub, get=kw.pop("get", _get), now=NOW + timedelta(days=1), state=state, **kw)
    (tmp_path / "crosscheck.json").write_text(json.dumps(state))
    return text, selfcheck.held(tmp_path, "weekly", {"t": 1})


def _deaf(url, params=None):
    if "candlesticks" in url:
        raise OSError(url)
    return _get(url, params)


def _tomorrow(url, params=None):  # the same candles, a day on
    got = _get(url, params)
    for c in got.get("candles", []) if isinstance(got, dict) else []:
        c["openTime"] = c["openTime"].replace("2026-12-30", "2026-12-31").replace("2026-12-29", "2026-12-30")
    return got


def test_a_silent_route_settles_nothing_and_its_agreeing_does(tmp_path):
    """Case j1b: the hold was gone the next day because the route did not answer."""
    state: dict = {}
    cc.run(_pub(kora=245_000), get=_get, now=NOW, state=state)
    text, held = _day_two(state, _pub(kora=245_000), tmp_path, get=_deaf)
    assert held.startswith("kora spot_volume: $245.0K")
    assert "that was 30 Dec, and no comparison since has found the two to agree" in text and "On hold while this stands" in text
    assert "Nothing for you to do" not in text and "What to do: open a Canton session" in text
    # its venue out, or our figure not shown (in doubt): nothing settled either
    assert _day_two(state, _pub(), tmp_path, down=frozenset({"kora"}))[1]
    text, held = _day_two(state, _pub(kora=2450), tmp_path, get=_tomorrow)
    assert held is None and state["disagree"]["open"] == []
    assert "Settled: kora spot_volume" in text and "It was open since 30 Dec" in text and text.endswith("Nothing for you to do.")
    assert _day_two(state, _pub(kora=2450), tmp_path, get=_tomorrow) == (None, None)  # told once


def test_a_hold_kept_as_a_sentence_alone_stands_until_it_agrees(tmp_path):
    state = {"disagree": {"t": int(T) - 86400, "figures": ["kora spot_volume: $245.0K, Kora's own hourly candles $2.5K"]}}  # as kept until now
    assert _day_two(state, _pub(kora=245_000), tmp_path, get=_deaf)[1]
    assert _day_two(state, _pub(kora=2450), tmp_path, get=_tomorrow)[1] is None


def test_a_gap_in_a_perps_volume_is_told_and_holds_no_post(monkeypatch, tmp_path):
    monkeypatch.setattr(cc, "venue_figures", lambda *a: {("ekiden", "perp_volume"): (1e6, "Ekiden tickers, V1 and V2")})
    state: dict = {}
    pub = {"venues": {"ekiden": {"t": int(T) - 60, "figures": {"perp_volume": 3e6}}}}
    text, _ = cc.run(pub, get=_get, now=NOW, state=state)
    assert "ekiden perp_volume: card $3.00M" in text and "On hold" not in text and state["disagree"]["figures"] == []


def test_the_posts_said_to_wait_are_the_ones_that_ask(tmp_path):
    import inspect

    import xauto
    import xfigures
    asks = {k for k, f in xfigures.BUILD.items() if "_held(data)" in inspect.getsource(f)}
    assert asks == {"week", "question", "answer", "mix", "new"} and all(xauto.NAME[k] in cc.HOLDS for k in asks - {"answer"})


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
