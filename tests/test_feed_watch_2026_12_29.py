"""Rocky's API went on answering after 28 Dec 2026 07:20 UTC with the same books every time, stamped fresh:
its standing prices won best-execution rows, weighed in token prices and made spreads for 33 hours."""

from __future__ import annotations

import json
import sys
import time
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).parent))

import feed_watch  # noqa: E402
import gaps  # noqa: E402
import watchdog  # noqa: E402
from test_audit_collect_2026_11_30 import _rocky, _row, _tick  # noqa: E402
from test_rocky_adapter import SPOT_INFO  # noqa: E402
from test_rocky_adapter import _adapter as _rocky_adapter  # noqa: E402

T = 1798500000


def _book(*prices):
    lv = [SimpleNamespace(price=D(p), size=D("1.50")) for p in prices]
    return SimpleNamespace(bids=lv[:1], asks=lv[1:])


def _watch(**state):
    w = feed_watch.FeedWatch({"x": {"moved": T, "books": {}}})
    w.state.update(state)
    return w


def test_a_venue_stands_only_when_all_its_books_have_for_over_an_hour():
    w = _watch()
    for t in range(T, T + 3601, 300):
        w.note("kora", "CC", _book("0.1", "0.2"), t)
        w.note("kora", "TRUSD", _book("0.9", "1.1"), t)
    assert w.since("kora", T + 3600) is None and w.since("kora", T + 3601) == T
    w.note("kora", "CC", _book("0.1", "0.21"), T + 3900)  # one level of one book: the venue moves
    assert w.since("kora", T + 3900) is None and w.since("kora", T + 7501) == T + 3900
    w.note("kora", "CC", _book("0.10", "0.210"), T + 7500)  # the same numbers written longer are no change
    assert w.since("kora", T + 7501) == T + 3900


def test_one_book_alone_says_nothing_and_a_restart_keeps_the_hour(tmp_path):
    w = _watch()
    w.note("temple", "USDC", _book("0.99", "1.01"), T)
    assert w.since("temple", T + 9 * 3600) is None and w.since("nobody", T) is None
    w.note("temple", "CC", _book("0.1", "0.2"), T + 60)  # a market first seen is not a price that moved
    assert w.since("temple", T + 9 * 3600) is None  # and nothing has been read twice yet
    w.note("temple", "CC", _book("0.1", "0.2"), T + 9 * 3600)
    again = feed_watch.FeedWatch(json.loads(json.dumps(w.state)))
    assert again.since("temple", T + 9 * 3600) == T
    assert feed_watch.FeedWatch({}).state == {"rocky": {"moved": 1798442400, "books": {}}}


def _two_books(cc="0.158"):
    cbtc = SimpleNamespace(symbol="CBTC-USDCX", turnover_24h=D("0"), last_price=D("83690"))
    return _rocky([cbtc], {})


def test_a_standing_venue_is_out_of_every_figure_and_named(tmp_path, monkeypatch):
    moved = int(time.time()) - 33 * 3600
    monkeypatch.setattr(feed_watch.FeedWatch, "since", lambda self, v, now: moved if v == "rocky" else None)
    out = _tick(tmp_path, monkeypatch, optional={"rocky": _two_books()})
    row = _row(out, "rocky")
    assert row["status"] == "down" and row["volume_24h_usd"] is None  # was "priced" with $0.00
    d = out["summary"]
    assert d["stale_feeds"]["rocky"] == moved
    said = next(x for x in d["not_read"] if x["venue"] == "rocky")
    assert said["missing"] == "all" and said["since"] == moved
    assert "its public feed has not changed since" in said["text"] and "until it moves again" in said["text"]
    for t in out["tokens"]["tokens"]:
        assert "rocky" not in t["venues"]


def test_temples_standing_books_are_named_apart_from_its_volume():
    rows = [{"id": "temple", "name": "Temple", "kind": "Spot order book", "status": "volume", "volume_24h_usd": 5.0}]
    (x,) = gaps.build(rows, T, since={"temple": T - 60}, stale={"temple": T - 7200}, temple_books=False)
    assert x["since"] == T - 7200 and "its order books have not changed since" in x["text"]
    assert "volume is read and counted" in x["text"] and x["affects"] == ["prices"]


async def test_a_blank_volume_is_no_figure_and_no_missing_candle():
    # CC-USDCX, 27 Dec 2026 on: the prices stand, the volume is an empty string
    blank = [1798549200000, "0.08843", "0.08843", "0.08843", "0.08843", "", 1798552799999, "", 0, "", "", "0"]
    async with _rocky_adapter({"/api/v3/exchangeInfo": SPOT_INFO, "/api/v3/klines": [blank]}) as rocky:
        (c,) = await rocky.volume_candles("CC-USDCX")
    assert c["quote_volume"] is None and c["close"] == D("0.08843")


def test_a_day_of_blank_volumes_is_unknown_not_zero(tmp_path, monkeypatch):
    c = {"t": int(time.time()) // 3600 * 3600, "quote_volume": None, "trades": 0, "high": D(83690), "low": D(83690),
         "close": D(83690)}
    cbtc = SimpleNamespace(symbol="CBTC-USDCX", turnover_24h=D("0"), last_price=D("83690"))
    out = _tick(tmp_path, monkeypatch, optional={"rocky": _rocky([cbtc], {"CBTC-USDCX": [c], "CC-USDCX": [c]})})
    row = _row(out, "rocky")
    assert row["status"] == "priced" and row["volume_24h_usd"] is None
    assert any(x["venue"] == "rocky" and x["missing"] == "volume" for x in out["summary"]["not_read"])


def test_an_empty_list_of_perps_is_a_gap(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch, optional={"rocky_perp": _rocky([], {})})
    assert _row(out, "rocky_perp")["status"] == "down"
    # its spot books are out in this tick too: one venue, one gap, and it names the perps
    assert "rocky" in {x["venue"] for x in gaps.of(out["summary"]["not_read"], "perps")}


def test_the_owner_hears_that_a_feed_stands_not_that_it_does_not_answer():
    s = {"optional_down": {"rocky": T}, "stale_feeds": {"rocky": T - 33 * 3600}, "sources": {}}
    line = watchdog._troubles(s, T + 7 * 3600, False)["venue:rocky"][1]
    assert "Rocky's public feed has not changed since" in line and "says so" in line
    s.pop("stale_feeds")
    assert "Rocky has not been read since" in watchdog._troubles(s, T + 7 * 3600, False)["venue:rocky"][1]
