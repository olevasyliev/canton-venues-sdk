"""Supanova's Canton Coin pools (30 Dec 2026): read without a key, priced with the 1% fee on the CC side, its tokens
matched by issuer. ANTe and TTWOe traded on Edel alone here before. Figures made up."""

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
import model as m  # noqa: E402
import selfcheck as sc  # noqa: E402
import venue_pages as vp  # noqa: E402
from cantonvenues import SupanovaPublicData  # noqa: E402
from cantonvenues.venues.reserves import ReservePool  # noqa: E402
from test_accuracy_batch1 import CC_I, INST, _state, _tick, _Venue  # noqa: E402

D = Decimal
KEY = INST["cETH"].admin.partition("::")[2] or "1220aa"


def _row(token="NVDAe", admin="edel-issuer-nvda::1220aa", **x) -> dict:
    return {"poolId": f"PAIR:{token}", "asset": {"admin": admin, "id": token, "symbol": token.upper()}, "reserveX": "125.5",
            "reserveCc": "190000.25", "price": "1513.9", "feeBps": 100, "platformShareBps": 5000,
            "volume24hCc": "329000.5", "paused": False, "halted": False, **x}


def _read(*rows, status=200) -> tuple:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/pools"
        return httpx.Response(status, json={"pools": list(rows)})
    src = SupanovaPublicData(cc_admin="DSO::1220cc", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return asyncio.run(src.pools()), src.volume_cc


def test_a_pool_is_read_with_its_issuer_its_fee_and_its_volume_in_cc():
    (p,), vol = _read(_row())
    assert (p.token_a.admin, p.token_a.id, p.symbol_a) == ("DSO::1220cc", "Amulet", "CC")
    assert (p.token_b.admin, p.token_b.id, p.symbol_b) == ("edel-issuer-nvda::1220aa", "NVDAe", "NVDAe")  # not NVDAE
    assert (p.reserve_a, p.reserve_b, p.fee) == (D("190000.25"), D("125.5"), D("0.01"))
    assert vol == {"PAIR:NVDAe": D("329000.5")}


def test_pools_that_do_not_trade_and_broken_rows_are_left_out_and_a_missing_volume_is_unknown():
    pools, vol = _read(_row("A", paused=True), _row("B", halted=True), _row("C", reserveCc="0"), _row("D", reserveX=None),
                       "nonsense", _row("E", volume24hCc=None), _row("F", volume24hCc="0"))
    assert [p.symbol_b for p in pools] == ["E", "F"] and vol == {"PAIR:F": 0}


def test_a_changed_answer_is_an_error_not_an_empty_venue():
    from cantonvenues import VenueRequestError
    with pytest.raises(VenueRequestError):
        _read(status=503)
    src = SupanovaPublicData(client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[]))))
    with pytest.raises(VenueRequestError):
        asyncio.run(src.pools())


def test_the_fee_is_on_the_cc_side_both_ways():
    out = m.FORMULAS["cp_cc"](D(100_000), D(100), D("0.01"))
    assert out(True, D(1000)) == D(100) * 990 / (D(100_000) + 990)  # off the CC paid in
    assert out(False, D(1)) == D(100_000) / 101 * D("0.99")  # off the CC paid out
    # the self-check's own arithmetic, and its inverse
    mk = {"kind": "pool", "a": "CC", "b": "T", "ra": "100000", "rb": "100", "formula": "cp_cc", "fee": "0.01"}
    for frm, amount in (("CC", D(1000)), ("T", D(1))):
        got = sc.swap(mk, frm, amount)
        assert float(got) == pytest.approx(float(out(frm == "CC", amount)), rel=1e-15)
        assert float(sc.needs(mk, frm, got)) == pytest.approx(float(amount), rel=1e-15)


POOLS = (("cETH", INST["cETH"], "250000", "10"),
         ("ANTe", collect.Instrument(admin=f"edel-issuer-ant::{KEY}", id="ANTe"), "100000", "80"),
         ("SCAM", collect.Instrument(admin="edel-issuer-x::1220ff", id="SCAM"), "100000", "80"))


def _supanova() -> _Venue:
    v = _Venue(pools=[ReservePool(venue="supanova", pool_id=s, symbol_a="CC", symbol_b=s, token_a=CC_I, token_b=i,
                                  reserve_a=D(cc), reserve_b=D(tok), fee=D("0.01"), fee_source="test")
                      for s, i, cc, tok in POOLS])
    v.volume_cc = {"cETH": D(5000), "ANTe": D(70000), "SCAM": D(1000)}
    return v


@pytest.fixture(scope="module")
def www(tmp_path_factory):
    return tmp_path_factory.mktemp("supanova")


@pytest.fixture(scope="module")
def out(www):
    with pytest.MonkeyPatch.context() as mp:
        return _tick(www, mp, optional={"supanova": _supanova()}, states=[_state("cETH", "100000", "4")])


def test_its_pools_are_markets_of_their_tokens_and_its_volume_is_in_the_total(out):
    cc = out["summary"]["cc_usd"]
    row = next(x for x in out["venues"]["venues"] if x["id"] == "supanova")
    assert row["status"] == "priced" and row["volume_24h_usd"] == pytest.approx(76000 * cc, rel=1e-6)
    assert out["summary"]["cc_24h"]["venues"]["supanova"] == pytest.approx(76000 * cc, rel=1e-6)
    ceth = next(t for t in out["tokens"]["tokens"] if t["key"] == "CETH")
    assert ceth["venues_trading"] == ["cantex", "supanova"] and ceth["volume_24h_usd"] >= 5000 * cc * 0.999
    lp = {x["pair"]: x for x in out["lp"]["pools"] if x["venue"] == "supanova"}
    assert lp["CC/cETH"]["volume_24h_usd"] == pytest.approx(5000 * cc, rel=1e-6)
    assert lp["CC/cETH"]["fee"] == 0.01 and lp["CC/cETH"]["fee_apr"] is None


def test_a_token_of_a_known_issuers_key_goes_by_its_own_id_and_a_strangers_is_not_quoted(out):
    pairs = {x["pair"] for x in out["lp"]["pools"] if x["venue"] == "supanova"}
    assert pairs == {"CC/cETH", "CC/ANTe"}  # a party hint is anyone's to choose, the key after it is not
    assert any(x["pair"] == "CC/SCAM" for x in out["lp"]["unpriced_pools"])


def test_the_self_check_finds_nothing(out, www):
    res = sc.run_checks(sc.load(www / "www" / "api" / "v1", www / "www", sleep=lambda s: None))
    assert not [f.key for r in res.values() for f in r.findings if not f.key.startswith("coverage:")]


def test_each_pools_day_is_kept_and_the_page_says_what_is_not_read(out):
    got = collect._market_readings(out["venues"], out["lp"])["supanova"]
    assert set(got) == {"CC/cETH", "CC/ANTe"}
    assert "are not read" in vp.CAVEATS["supanova"][0]
    assert {"supanova"} <= set(vp.VOLUME_BASIS) and any(v["slug"] == "supanova" for v in vp.VENUES)
