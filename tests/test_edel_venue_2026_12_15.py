"""Edel Markets joins the site as a priced spot order book (founder, 15 Dec 2026: «edel добавляем»), read by
the same reader as Kora (``collect._clob_spot``): its USDCx books are compared like Temple's, each book takes
the taker fee Edel states for that market, its CC/USDCx book joins the CC price once it quotes (it was empty
on both sides that day), and its own 24h volume counts under ``collect.EDEL_VOLUME_PUBLISHED``.

Its network fee per trade is not seen yet: it takes the assumption (1.5 CC), said so in the fee table."""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import collect  # noqa: E402
from cantonvenues.core.models import Market, OrderBook  # noqa: E402
from test_accuracy_batch1 import TEMPLE_CC_MID, _book, _tick, _Venue  # noqa: E402

D = Decimal


def _market(symbol: str) -> Market:
    base, _, quote = symbol.partition("/")
    return Market(symbol, base, quote, True, D("0.01"), D("0.0001"), D("0.0001"), D("0.01"), D(1), 0)


VOLUMES = {"CBTC/USDCx": {"usd": D("2657"), "unit": "USDCx", "stale": False, "trades": 113},
           "CC/USDCx": {"usd": D("3084"), "unit": "USDCx", "stale": False, "trades": 111},
           "eXAG/USDCx": {"usd": D("2700"), "stale": True, "trades": None}}


def _edel(cc_book: OrderBook | None = None, fees: dict | None = None) -> _Venue:
    empty = OrderBook("CC/USDCx", _book("CC/USDCx", "1", "1", "0.01").timestamp, (), ())
    books = {"CBTC/USDCx": _book("CBTC/USDCx", "83700", "0.5", "1"),
             "CC/USDCx": cc_book or empty,
             "eXAG/USDCx": _book("eXAG/USDCx", "33.1", "10", "0.01")}
    return _Venue(markets=[_market(s) for s in books],
                  taker_fees=fees if fees is not None else {s: D("0.00025") for s in books},
                  order_book=lambda symbol, *_: books[symbol], volumes_usd=VOLUMES)


def _pair(out: dict, key: str) -> dict:
    return next(p for p in out["execution"]["pairs"] if p["key"] == key)


def _row(out: dict, rid: str) -> dict:
    return next(v for v in out["venues"]["venues"] if v["id"] == rid)


def test_edel_books_are_compared_with_the_fee_each_market_states(tmp_path, monkeypatch):
    fees = {"CBTC/USDCx": D("0.0005"), "CC/USDCx": D("0.00025"), "eXAG/USDCx": D("0.00025")}
    out = _tick(tmp_path, monkeypatch, optional={"edel": _edel(fees=fees)})
    cbtc = _pair(out, "CBTC:USD")
    assert "edel" in cbtc["venues"] and cbtc["books"]["edel"]["market"] == "CBTC/USDCx"
    assert cbtc["books"]["edel"]["fee"] == pytest.approx(0.0005)
    tok = next(t for t in out["tokens"]["tokens"] if t["key"] == "CBTC")
    assert tok["venues"]["edel"]["market"] == "CBTC/USDCx" and tok["venues"]["edel"]["depth_1pct_usd"] > 0
    assert _row(out, "edel")["status"] == "priced"


def test_an_empty_cc_book_is_in_no_cc_comparison(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch, optional={"edel": _edel()})
    assert "edel" not in _pair(out, "USDCX")["venues"]
    assert _row(out, "edel")["status"] == "priced"  # its other books were read


def test_a_quoting_cc_book_joins_cc_usdcx_beside_temples_of_the_same_name(tmp_path, monkeypatch):
    cc = _book("CC/USDCx", TEMPLE_CC_MID, "20000", "0.00001")
    out = _tick(tmp_path, monkeypatch, optional={"edel": _edel(cc_book=cc)})
    pair = _pair(out, "USDCX")
    assert {"temple", "edel"} <= set(pair["venues"]) and pair["books"]["edel"]["market"] == "CC/USDCx"
    # both venues call it CC/USDCx: Edel's is listed with its venue in front
    assert set(out["pools"]["books"]["CC"]) == {"CC/USDCx", "edel:CC/USDCx"}
    assert "edel" in next(a for a in out["premium"]["assets"] if a["key"] == "CC")["premium_by_venue"]


def test_edel_volume_is_its_own_figure_and_a_stale_market_makes_the_total_partial(tmp_path, monkeypatch):
    monkeypatch.setattr(collect, "EDEL_VOLUME_PUBLISHED", True)
    out = _tick(tmp_path, monkeypatch, optional={"edel": _edel()})
    row = _row(out, "edel")
    assert row["volume_24h_usd"] == pytest.approx(2657 + 3084)
    assert row["markets_24h_usd"] == {"CBTC/USDCx": pytest.approx(2657), "CC/USDCx": pytest.approx(3084)}
    assert row["volume_partial"] is True and row["volume_missing_markets"] == ["eXAG/USDCx"]


def test_edel_volume_is_counted_nowhere_while_the_switch_is_off(tmp_path, monkeypatch):
    monkeypatch.setattr(collect, "EDEL_VOLUME_PUBLISHED", False)
    base = _tick(tmp_path / "a", monkeypatch)
    out = _tick(tmp_path / "b", monkeypatch, optional={"edel": _edel()})
    row = _row(out, "edel")
    assert row["volume_24h_usd"] is None and "markets_24h_usd" not in row
    assert out["venues"]["spot_volume_24h_usd"] == pytest.approx(base["venues"]["spot_volume_24h_usd"], rel=1e-4)


def test_edel_network_fee_is_an_assumption_said_so(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch, optional={"edel": _edel()})
    fee = out["execution"]["network_fee"]["edel"]
    assert fee["basis"] == "assumed" and fee["point"] == pytest.approx(1.5) and "assumption" in fee["source"]


def test_edel_unreachable_leaves_the_rest_published(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch, optional={"edel": _Venue()})  # connect fails
    assert out["summary"]["status"] == "ok"
    assert _row(out, "edel")["status"] == "down"
    assert "edel" not in _pair(out, "CBTC:USD")["venues"]


def test_kora_and_edel_are_read_apart(tmp_path, monkeypatch):
    """One reader, two venues: each keeps its own volume, and one failing leaves the other read."""
    from test_kora_venue_2026_11_23 import _kora
    monkeypatch.setattr(collect, "KORA_VOLUME_PUBLISHED", True)
    monkeypatch.setattr(collect, "EDEL_VOLUME_PUBLISHED", True)
    out = _tick(tmp_path, monkeypatch, optional={"kora": _kora(), "edel": _edel()})
    assert _row(out, "kora")["markets_24h_usd"]["CBTC-USDCx"] == pytest.approx(1636661)
    assert _row(out, "edel")["markets_24h_usd"]["CBTC/USDCx"] == pytest.approx(2657)
    assert {"kora", "edel"} <= set(_pair(out, "CBTC:USD")["venues"])
    down = _tick(tmp_path / "b", monkeypatch, optional={"kora": _Venue(), "edel": _edel()})
    assert _row(down, "kora")["status"] == "down" and _row(down, "edel")["status"] == "priced"


def test_edel_volume_in_usdcx_is_turned_into_dollars_at_our_usdcx_price(tmp_path, monkeypatch):
    """Edel reports each market's turnover in USDCx; Kora's figure is in dollars already."""
    import time
    monkeypatch.setattr(collect, "EDEL_VOLUME_PUBLISHED", True)
    gecko = {"xreserve-bridged-usdc-canton": {"usd": 0.98, "last_updated_at": int(time.time())}}
    out = _tick(tmp_path, monkeypatch, optional={"edel": _edel()}, gecko=gecko)
    assert _row(out, "edel")["markets_24h_usd"]["CBTC/USDCx"] == pytest.approx(2657 * 0.98, rel=1e-3)
