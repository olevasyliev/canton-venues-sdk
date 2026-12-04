"""2026-12-04: how much of each token exists, from its issuer's registry, published per token with its
value at our price and the 24h volume against it (Luke Farrell, Cashen, on the #778 call: the FAAC's
most wanted figure). Numbers only, the same for every token (F 4 Dec). A registry figure dated more
than two days back gives no turnover: aSOL's registry still said 3.3 "as of 17 Oct" on 4 Dec while
Cantex reported 966 aSOL traded that day."""

from __future__ import annotations

import asyncio
import gzip
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import supply  # noqa: E402
from test_accuracy_batch1 import _tick  # noqa: E402

NOW = 1_796_400_000


def test_parse_asof_reads_the_registrys_own_date():
    raw = {"instruments": [{"id": "CBTC", "totalSupply": "49.17", "totalSupplyAsOf": "2026-12-04T16:22:10.016Z"},
                           {"id": "aSOL", "totalSupply": "3.3"}, {"id": "BAD", "totalSupplyAsOf": "soon"}]}
    assert supply.parse_asof(raw, "CBTC") == 1796401330
    assert supply.parse_asof(raw, "aSOL") is None and supply.parse_asof(raw, "BAD") is None
    assert supply.parse_asof(raw, "nope") is None and supply.parse_asof({}, "x") is None


def test_read_fills_the_dates_beside_the_amounts():
    async def get_json(url):
        return {"instruments": [{"id": "CBTC", "totalSupply": "49.17", "totalSupplyAsOf": "2026-12-04T16:22:10Z"}]}
    asof: dict = {}
    got = asyncio.run(supply.read(get_json, [("CBTC", "cbtc::1", "CBTC")], asof))
    assert got == {"CBTC": 49.17} and asof == {"CBTC": 1796401330}
    # without the dict it answers as before
    assert asyncio.run(supply.read(get_json, [("CBTC", "cbtc::1", "CBTC")])) == {"CBTC": 49.17}


def test_issued_gives_turnover_only_from_a_fresh_supply_and_a_known_volume():
    fresh = supply.issued(49.0, NOW - 3600, NOW - 60, 51_000.0, 7_800_000.0, True, NOW)
    assert fresh["issued_usd"] == 2_499_000.0 and fresh["turnover_24h"] == pytest.approx(7_800_000 / 2_499_000, abs=1e-4)
    assert fresh["supply"] == 49.0 and fresh["supply_as_of"] == NOW - 3600
    # aSOL: the registry's date is weeks old, so the value stands and no turnover is computed
    old = supply.issued(3.3, NOW - 48 * 86400, NOW - 60, 64.0, 63_586.0, True, NOW)
    assert old["issued_usd"] == pytest.approx(211.2) and old["turnover_24h"] is None
    # no date from the registry: our own read dates it
    assert supply.issued(10.0, None, NOW - 60, 2.0, 5.0, True, NOW)["turnover_24h"] == 0.25
    assert supply.issued(10.0, None, NOW - 3 * 86400, 2.0, 5.0, True, NOW)["turnover_24h"] is None
    # an unknown volume (traded None) gives none; a token that traded nowhere turns over 0
    assert supply.issued(10.0, NOW, NOW, 2.0, None, None, NOW)["turnover_24h"] is None
    assert supply.issued(10.0, NOW, NOW, 2.0, 0.0, False, NOW)["turnover_24h"] == 0.0
    # no supply, or no price: nothing is made up
    assert supply.issued(None, None, NOW, 2.0, 5.0, True, NOW) == {
        "supply": None, "supply_as_of": None, "issued_usd": None, "turnover_24h": None}
    assert supply.issued(10.0, NOW, NOW, None, 5.0, True, NOW)["issued_usd"] is None


def test_a_tick_publishes_supply_issued_value_and_turnover_per_token(tmp_path, monkeypatch):
    now = int(time.time())
    state = tmp_path / "www-state"
    state.mkdir()
    # read this hour, so the tick does not ask the registry again
    (state / "supply.json").write_text(json.dumps({
        "t": now, "supply": {"CBTC": 40.0, "EXAG": 12000.0, "USDM1": 50000.0},
        "asof": {"CBTC": now - 600, "EXAG": now - 10 * 86400, "USDM1": None},
        "read": {"CBTC": now, "EXAG": now, "USDM1": now}}))
    out = _tick(tmp_path, monkeypatch)
    rows = {t["key"]: t for t in out["tokens"]["tokens"]}
    cbtc = rows["CBTC"]
    assert cbtc["supply"] == 40.0 and cbtc["supply_as_of"] == now - 600
    assert cbtc["issued_usd"] == pytest.approx(40.0 * cbtc["price_usd"], rel=1e-9)
    assert cbtc["turnover_24h"] == pytest.approx(cbtc["volume_24h_usd"] / cbtc["issued_usd"], abs=1e-4)
    assert cbtc["turnover_24h"] > 0
    # eXAG's registry figure is ten days old: its value is shown, no turnover
    assert rows["EXAG"]["issued_usd"] > 0 and rows["EXAG"]["turnover_24h"] is None
    # USDM1 did not trade: 0, a fact, not a gap
    assert rows["USDM1"]["traded_24h"] is False and rows["USDM1"]["turnover_24h"] == 0.0
    # a token with no supply read says so with nulls
    assert rows["TRKXRWA"]["supply"] is None and rows["TRKXRWA"]["turnover_24h"] is None
    assert "registry" in out["tokens"]["supply_source"]
    # the archive keeps each token's volume and supply for 7- and 30-day turnover later
    day = next((state / "market").glob("*.jsonl.gz"))
    reading = json.loads(gzip.decompress(day.read_bytes()).decode().splitlines()[-1])
    sym, px, vol, sup = reading["tokens"]["CBTC"]
    assert sym == "CBTC" and px == cbtc["price_usd"] and vol == cbtc["volume_24h_usd"] and sup == 40.0


def test_the_mcp_token_tool_and_the_page_carry_them():
    src = Path(__file__).resolve().parents[1] / "examples" / "canton_venues"
    mcp = (src / "mcp_server.py").read_text()
    assert '("supply", "supply_as_of", "issued_usd", "turnover_24h")' in mcp
    page = (src / "site" / "index.html").read_text()
    assert "${supplyRow(t)}" in page and "24h volume / issued" in page and "supply figure too old" in page
    assert "`supply` (the total its issuer's registry publishes" in (src / "site" / "llms.txt").read_text()


def test_a_supply_file_without_dates_is_read_again_on_the_first_tick(tmp_path):
    import collect
    state = tmp_path / "www-state"
    state.mkdir()
    (state / "supply.json").write_text(json.dumps({"t": int(time.time()), "supply": {"ASOL": 3.3}}))
    c = collect.Collector(tmp_path / "www")
    asyncio.run(c.http.aclose())
    assert c.supply["t"] == 0  # without it aSOL's 17 Oct figure would have read as fresh for up to an hour
