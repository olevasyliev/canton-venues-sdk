"""Cardiv (30 Dec 2026): its 24h volume counts in its row, the total, each token and CC; its order books in nothing,
and its page says so. Figures made up."""

from __future__ import annotations

import asyncio
import sys
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import collect  # noqa: E402
import selfcheck as sc  # noqa: E402
from cantonvenues import CardivPublicData, VenueRequestError  # noqa: E402
from test_accuracy_batch1 import _state, _tick, _Venue  # noqa: E402

D = Decimal


def _read(answer, status=200):
    src = CardivPublicData(client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(status, json=answer))))
    return asyncio.run(src.quote_volumes())


def test_each_markets_volume_is_read_and_a_missing_one_is_unknown_not_zero():
    rows = [{"pair": "CBTC/CC", "quoteVolume24h": "4994.8"}, {"pair": "CC/USDXLR", "quoteVolume24h": "0"},
            {"pair": "cETH/USDXLR", "quoteVolume24h": None}, {"pair": "CBTC/cETH", "quoteVolume24h": "-1"}, {"pair": "CBTC"}, "x"]
    assert _read({"ok": True, "data": rows}) == {"CBTC/CC": D("4994.8"), "CC/USDXLR": 0, "cETH/USDXLR": None, "CBTC/cETH": None}
    for bad in (({"ok": False}, 200), ([], 200), ({"data": []}, 500)):
        with pytest.raises(VenueRequestError):
            _read(*bad)


VOLS = {"CC/cETH": D(2), "cETH/CC": D(30_000), "cETH/NOPE": D(5)}


@pytest.fixture(scope="module")
def www(tmp_path_factory):
    return tmp_path_factory.mktemp("cardiv")


@pytest.fixture(scope="module")
def out(www):
    with pytest.MonkeyPatch.context() as mp:
        return _tick(www, mp, optional={"cardiv": _Venue(quote_volumes=dict(VOLS))}, states=[_state("cETH", "100000", "4")])


def _row(out):
    return next(x for x in out["venues"]["venues"] if x["id"] == "cardiv")


def test_its_volume_is_in_its_row_the_total_the_token_and_cc(out):
    cc = out["summary"]["cc_usd"]
    ceth = next(t for t in out["tokens"]["tokens"] if t["key"] == "CETH")
    want = 2 * ceth["price_usd"] + 30_000 * cc
    row = _row(out)
    assert row["status"] == "volume" and row["volume_24h_usd"] == pytest.approx(want, rel=1e-5)
    assert row["volume_partial"] and row["volume_missing_markets"] == ["cETH/NOPE"]  # no price of its quote: said, not 0
    assert set(row["markets_24h_usd"]) == {"CC/cETH", "cETH/CC"}
    assert out["summary"]["cc_24h"]["venues"]["cardiv"] == pytest.approx(want, rel=1e-5)
    assert ceth["volume_24h_usd"] >= want * 0.999 and "cardiv" not in ceth["venues_trading"]
    assert out["venues"]["spot_volume_24h_usd"] >= want * 0.999
    assert set(collect._market_readings(out["venues"], out["lp"])["cardiv"]) == {"CC/cETH", "cETH/CC"}


def test_read_it_is_not_out_for_the_watchdog(tmp_path, monkeypatch):
    venue, keep = _Venue(quote_volumes=dict(VOLS)), {}
    real = collect.Collector._cardiv

    async def spy(self, prices):
        self.started -= 3600  # an hour after the start, it was read this tick
        await real(self, prices)
        keep.update(self._optional_down(int(collect.time.time())))
    monkeypatch.setattr(collect.Collector, "_cardiv", spy)
    _tick(tmp_path, monkeypatch, optional={"cardiv": venue}, states=[_state("cETH", "100000", "4")])
    assert "cardiv" not in keep


def test_its_books_are_in_no_comparison_and_the_page_says_so(out, www):
    assert not any("cardiv" in p["venues"] for p in out["execution"]["pairs"])
    page = (www / "www" / "venues" / "cardiv" / "index.html").read_text()
    assert "order books are not read" in page and "placing an order costs $1" in page and "read this tick" not in page


def test_the_self_check_finds_nothing(www, out):
    res = sc.run_checks(sc.load(www / "www" / "api" / "v1", www / "www", sleep=lambda s: None))
    found = [f.key for r in res.values() for f in r.findings if not f.key.startswith("coverage:")]
    assert found == ["collector:volume_partial:cardiv"]  # the market above with no price of its quote token


def test_unread_it_is_down_and_named_not_zero(tmp_path, monkeypatch):
    def fail(*_a):
        raise ConnectionError("no answer")
    out = _tick(tmp_path, monkeypatch, optional={"cardiv": _Venue(quote_volumes=fail)}, states=[_state("cETH", "100000", "4")])
    assert _row(out)["status"] == "down" and _row(out)["volume_24h_usd"] is None
    assert any(x["venue"] == "cardiv" for x in out["venues"]["not_read"])
