"""OneSwap's 24h volume, from its pools' own tickers. They read null when we first looked (3 Oct 2026), so the
site said that OneSwap publishes no volume; on 30 Dec 2026 they gave $722K a day over 18 pools. Figures made up."""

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
import venue_history  # noqa: E402
import venue_pages as vp  # noqa: E402
import volume_ledger  # noqa: E402
from cantonvenues import OneSwapPublicData  # noqa: E402
from cantonvenues.venues.reserves import ReservePool  # noqa: E402
from test_accuracy_batch1 import CC_I, INST, _state, _tick, _Venue  # noqa: E402

D = Decimal
POOLS = (("CC", "100000", "cETH", "4"), ("USDM1", "30000", "cETH", "10"), ("USDM1", "20000", "eXAG", "350"))


def _oneswap(volumes) -> _Venue:
    inst = {**INST, "CC": CC_I}
    return _Venue(volumes_usd=volumes, pools=[
        ReservePool(venue="oneswap", pool_id=f"{a}-{b}", symbol_a=a, symbol_b=b, token_a=inst[a], token_b=inst[b],
                    reserve_a=D(ra), reserve_b=D(rb), fee=D("0.003"), fee_source="test") for a, ra, b, rb in POOLS])


VOLS = {"CC-cETH": D(400), "USDM1-cETH": D(150000), "USDM1-eXAG": D(116000)}


@pytest.fixture(scope="module")
def www(tmp_path_factory):
    return tmp_path_factory.mktemp("oneswap")


@pytest.fixture(scope="module")
def out(www):
    with pytest.MonkeyPatch.context() as mp:
        return _tick(www, mp, optional={"oneswap": _oneswap(lambda *_: VOLS)}, states=[_state("cETH", "100", "0.004")])


def _row(out: dict) -> dict:
    return next(x for x in out["venues"]["venues"] if x["id"] == "oneswap")


def test_its_volume_is_in_the_venue_the_total_the_tokens_and_the_pools(out):
    assert _row(out)["volume_24h_usd"] == pytest.approx(266400) and not _row(out).get("volume_partial")
    rest = sum(x["volume_24h_usd"] or 0 for x in out["venues"]["venues"] if x["kind"] != "Perpetuals" and x["id"] != "oneswap")
    assert out["venues"]["spot_volume_24h_usd"] == pytest.approx(rest + 266400, abs=0.05)
    ceth = next(t for t in out["tokens"]["tokens"] if t["key"] == "CETH")
    assert ceth["volume_24h_usd"] >= 150400 and ceth["traded_24h"] is True
    assert {x["pair"]: x["volume_24h_usd"] for x in ceth["other_pools"]} == {"USDM1/cETH": 150000}
    cc = next(x for x in out["lp"]["pools"] if x["venue"] == "oneswap")
    assert (cc["pair"], cc["volume_24h_usd"], cc["fee_apr"]) == ("CC/cETH", 400, None)  # its fee's way is not confirmed
    assert {x["pair"]: x["volume_24h_usd"] for x in out["lp"]["other_pools"] if x["venue"] == "oneswap"} == {
        "USDM1/cETH": 150000, "USDM1/eXAG": 116000}
    assert out["summary"]["cc_24h"]["venues"]["oneswap"] == 400  # its CC pools alone
    assert not any(x["venue"] == "oneswap" for x in out["venues"]["not_read"])


def test_each_pools_day_is_kept_at_midnight_and_adds_up_to_the_venues(out):
    got = collect._market_readings(out["venues"], out["lp"])["oneswap"]
    assert got == {"CC/cETH": 400, "USDM1/cETH": 150000, "USDM1/eXAG": 116000}
    assert sum(got.values()) == pytest.approx(_row(out)["volume_24h_usd"])
    state: dict = {}
    assert venue_history.record_market_readings(state, 86400 * 20000 + 120, {"oneswap": got}) == ["oneswap"]
    hist = state | {"hourly": {"t": [86400 * 20000 + 120], "venues": {"oneswap": {"spot_volume": [266400.0]}}}}
    (row,) = volume_ledger.venue_days(hist, {}, "oneswap", [86400 * 19999])
    assert (row["usd"], row["source"], row["markets_usd"]["USDM1/eXAG"]) == (266400, "venue_24h", 116000)


def test_the_self_check_finds_nothing(out, www):
    res = sc.run_checks(sc.load(www / "www" / "api" / "v1", www / "www", sleep=lambda s: None))
    assert not [f.key for r in res.values() for f in r.findings if not f.key.startswith("coverage:")]


def test_a_pool_without_a_figure_is_named_and_the_total_says_it_reads_low(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch, optional={"oneswap": _oneswap(lambda *_: {"USDM1-cETH": D(150000)})})
    assert _row(out)["volume_24h_usd"] == 150000 and _row(out)["volume_partial"]
    assert _row(out)["volume_missing_markets"] == ["CC/cETH", "USDM1/eXAG"]
    assert any("leaves out 2 markets with no figure" in x["text"] for x in out["venues"]["not_read"] if x["venue"] == "oneswap")


def test_its_volume_failing_leaves_its_pools_read_and_the_volume_unknown(tmp_path, monkeypatch):
    def down(*_):
        raise RuntimeError("HTTP 502")
    out = _tick(tmp_path, monkeypatch, optional={"oneswap": _oneswap(down)}, states=[_state("cETH", "100", "0.004")])
    assert _row(out)["status"] == "priced" and _row(out)["volume_24h_usd"] is None
    assert [x["missing"] for x in out["venues"]["not_read"] if x["venue"] == "oneswap"] == ["volume"]
    assert "oneswap" in next(t for t in out["tokens"]["tokens"] if t["key"] == "CETH")["venues_trading"]


def test_the_adapter_leaves_out_a_ticker_with_no_figure_or_no_answer():
    def handler(request: httpx.Request) -> httpx.Response:
        body = {"/swapv2/api/rt/pool/a/ticker": {"volume24h": {"usd": "116162.89", "swaps": None}},
                "/swapv2/api/rt/pool/b/ticker": {"volume24h": {"usd": None}},
                "/swapv2/api/rt/pool/c/ticker": {"volume24h": {"usd": 0}}}.get(request.url.path)
        return httpx.Response(200, json=body) if body else httpx.Response(502, text="bad gateway")
    src = OneSwapPublicData(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert asyncio.run(src.volumes_usd(["a", "b", "c", "d"])) == {"a": D("116162.89"), "c": D(0)}


def test_its_page_says_whose_figure_it_is():
    assert vp.volume_method("oneswap", "OneSwap", 0.1) == "24h volume as OneSwap reports it, in dollars."
    assert "OneSwap reports for each pool" in vp.CAVEATS["oneswap"][0]
