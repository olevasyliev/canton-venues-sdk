"""Ekiden runs two exchanges on MainNet, V1 and V2, each with its own markets and volume. We read V1 alone until
30 Dec 2026 and showed $0 a day, while its docs listed V2 too and all of its trading was there. Figures made up."""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import collect  # noqa: E402
import crosscheck as cx  # noqa: E402
import selfcheck as sc  # noqa: E402
import venue_pages as vp  # noqa: E402
from cantonvenues import BookLevel  # noqa: E402
from cantonvenues.core.models import Ticker  # noqa: E402
from test_accuracy_batch1 import _book, _tick, _Venue  # noqa: E402

D = Decimal


def _t(symbol: str, price: str, turnover: str, oi: str, index: str | None = None) -> Ticker:
    p = D(price)
    return Ticker(symbol, p, p if index is None else D(index), p, D(oi), D(1), D(turnover), D("0.000002"), None,
                  BookLevel(p * D("0.9999"), D(1)), BookLevel(p * D("1.0001"), D(1)))


def _versions(v1, v2) -> collect.EkidenVersions:
    both = collect.EkidenVersions()
    both.versions = {"V2": v2, "V1": v1}
    return both


def _side(*tickers) -> _Venue:
    return _Venue(tickers=list(tickers), order_book=lambda s, *_: _book(s, "56.12", "10", "0.01"))


V1 = (_t("XAG-USDCx", "56.10", "0", "12", index="40"), _t("CC-USDCx", "0.117", "0", "1000"), _t("ETH-USDCx", "3000", "0", "0"))
V2 = (_t("BTC-USDCx", "83700", "1200000", "0.4"), _t("CC-USDCx", "0.1172", "1250000", "500000"),
      _t("XAG-USDCx", "56.3", "0", "0", index="56.12"))


@pytest.fixture(scope="module")
def www(tmp_path_factory):
    return tmp_path_factory.mktemp("ekiden")


@pytest.fixture(scope="module")
def out(www):
    with pytest.MonkeyPatch.context() as mp:
        return _tick(www, mp, optional={"ekiden": _versions(_side(*V1), _side(*V2))})


def _rows(out: dict) -> list[dict]:
    return [x for x in out["perps"]["markets"] if x["venue"] == "ekiden"]


def _row(out: dict) -> dict:
    return next(x for x in out["venues"]["venues"] if x["id"] == "ekiden")


def test_both_versions_are_read_and_each_market_says_which_it_is_on(out):
    assert {(x["version"], x["symbol"]) for x in _rows(out)} == {
        ("V2", "BTC-USDCx"), ("V2", "CC-USDCx"), ("V1", "CC-USDCx"), ("V1", "XAG-USDCx")}  # no trade, no position: no row
    assert _row(out)["volume_24h_usd"] == pytest.approx(2450000) and "volume_scope" not in _row(out)
    assert out["venues"]["perp_volume_24h_usd"] == pytest.approx(2450000)
    assert not any("Ekiden" in n["text"] for n in out["venues"]["not_read"])


def test_the_metals_index_is_taken_once_from_the_version_that_trades(tmp_path, monkeypatch):
    seen = []
    real = collect.Collector._metal
    monkeypatch.setattr(collect.Collector, "_metal", lambda self, b, i, now: (seen.append((b, i)), real(self, b, i, now))[1])
    _tick(tmp_path, monkeypatch, optional={"ekiden": _versions(_side(*V1), _side(*V2))})
    assert seen == [("XAG", D("56.12"))]  # two indexes a tick would pass a frozen one for moving


def _down(*_):
    raise RuntimeError("HTTP 502")


@pytest.mark.parametrize(("v1", "v2", "read", "usd"), [
    (_side(*V1), _Venue(tickers=_down), "V1", 0), (_Venue(tickers=_down), _side(*V2), "V2", 2450000),
    (_side(*V1), _Venue(), "V1", 0)])
def test_one_version_out_leaves_the_other_and_is_said(tmp_path, monkeypatch, v1, v2, read, usd):
    out = _tick(tmp_path, monkeypatch, optional={"ekiden": _versions(v1, v2)})
    assert {x["version"] for x in _rows(out)} == {read}
    assert _row(out)["volume_24h_usd"] == pytest.approx(usd) and _row(out)["volume_scope"] == f"{read} alone"
    said = [n for n in out["venues"]["not_read"] if n["venue"] == "ekiden"]
    assert len(said) == 1 and said[0]["affects"] == ["perps"]
    assert f"covers its {read} alone right now, so it and the perps total read low" in said[0]["text"]


def test_both_out_is_the_venue_out(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch, optional={"ekiden": _versions(_Venue(tickers=_down), _Venue(tickers=_down))})
    assert _row(out)["status"] == "down" and not _rows(out)


def test_the_self_check_finds_nothing(out, www):
    res = sc.run_checks(sc.load(www / "www" / "api" / "v1", www / "www", sleep=lambda s: None))
    found = [f.key for r in res.values() for f in r.findings if not f.key.startswith("coverage:")]
    assert not found


def test_a_name_listed_on_both_versions_is_said_once():
    ms = [{"base": b, "turnover_24h_usd": v} for b, v in (("BTC", 5e6), ("CC", 1e6), ("CC", 0), ("XAG", 0))]
    tile = vp.perp_tile({"perp_markets": ms})
    assert tile["names"] == ["BTC", "CC"] and tile["n"] == "2 trading, 4 listed"


def test_the_cross_check_asks_both_versions_and_takes_a_zero_for_a_figure():
    def get(url, q=None):
        if url in (cx.EKIDEN, cx.EKIDEN_V2):
            return {"list": [{"turnover_24h": "0" if url == cx.EKIDEN else "5200000"}]}
        raise OSError("not asked here")
    got = cx.venue_figures(get, cx.datetime.fromtimestamp(1798070400, cx.UTC))
    assert got["ekiden", "perp_volume"][0] == 5200000
    ours = {"venues": {"ekiden": {"figures": {"perp_volume": 5000.0}}}}
    nil = {("ekiden", "perp_volume"): (0.0, "Ekiden tickers")}
    assert cx.compare(ours, nil, cx.GAP, zeros=True)[0]["over"]  # it reads none and we show some
    assert not cx.compare(ours, nil, cx.LLAMA_GAP)  # an aggregator's zero: it could not read it
    assert not cx.compare({"venues": {"ekiden": {"figures": {"perp_volume": 0.0}}}}, nil, cx.GAP, zeros=True)
