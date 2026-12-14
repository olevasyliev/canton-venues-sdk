"""13 Dec 2026, 19:13 UTC: Tradecraft stopped answering and every venue's alerts, the channel's posts, the
paper desk and the execution record stopped with it for 16 hours; cBNB, its one real pool gone, read +36.7%
on $7 of depth. An outage over an hour no longer holds back the venues that answer."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import channel  # noqa: E402
import collect  # noqa: E402
from test_accuracy_batch1 import _state, _tick, _Venue  # noqa: E402

from cantonvenues.core.venue import VenueRequestError  # noqa: E402

HOUR = collect.OUTAGE_S
T = 1_797_189_222


def _collector(tmp_path, **summary):
    api = tmp_path / "www" / "api" / "v1"
    api.mkdir(parents=True, exist_ok=True)
    (api / "summary.json").write_text(json.dumps(summary))
    c = collect.Collector(tmp_path / "www")
    asyncio.run(c.http.aclose())
    return c


async def _refused(*_a, **_k):
    raise ConnectionError("HTTP 503: no available server")


def _outage_tick(tmp_path, monkeypatch, since: int | None, states=()):
    """A tick with Tradecraft refusing, out since ``since`` (None: this tick is the first); the steps run."""
    ran = []
    for name in ("_alerts", "_morning", "_x_morning", "_new_pools"):
        async def step(self, *_a, _name=name, **_k):
            ran.append(_name)
        monkeypatch.setattr(collect.Collector, name, step)
    monkeypatch.setattr(collect.Collector, "tradecraft",
                        property(lambda self: _Venue(pool_states=_refused, pools=[]), lambda self, v: None),
                        raising=False)
    if since is not None:
        api = tmp_path / "www" / "api" / "v1"
        api.mkdir(parents=True)
        (api / "summary.json").write_text(json.dumps({"down_since": {"tradecraft": since}}))
    return _tick(tmp_path, monkeypatch, states=states), ran


# --- the wait -----------------------------------------------------------------------------------

def test_the_first_hour_of_an_outage_waits(tmp_path, monkeypatch):
    out, ran = _outage_tick(tmp_path, monkeypatch, None)
    assert "tradecraft" in out["summary"]["down_since"] and ran == []
    assert out["desk"]["router"].get("n", 0) == 0
    assert not list((tmp_path / "www-state" / "exec").glob("*.jsonl"))


def test_past_an_hour_the_rest_runs_without_the_venue(tmp_path, monkeypatch):
    since = int(time.time()) - 16 * 3600
    out, ran = _outage_tick(tmp_path, monkeypatch, since)
    assert ran == ["_alerts", "_morning", "_x_morning", "_new_pools"]
    assert out["summary"]["down_since"] == {"tradecraft": since}  # a restart does not start the outage again
    assert out["desk"]["router"]["n"] == 1
    line = json.loads(next((tmp_path / "www-state" / "exec").glob("*.jsonl")).read_text().splitlines()[-1])
    assert "cantex" in line["read"] and "tradecraft" not in line["read"]  # the reader drops or keeps the hour


def test_back_from_an_outage_only_the_alerts_wait_an_hour(tmp_path):
    c = _collector(tmp_path, down_since={"tradecraft": T})
    now = T + 16 * 3600
    assert not c._posts_wait(now) and not c._alerts_wait(now)
    c._core_up("tradecraft", now)
    assert c.down == {} and not c._posts_wait(now) and c._alerts_wait(now)
    c._core_up("tradecraft", now + HOUR - 300)
    assert c._alerts_wait(now + HOUR - 300)
    c._core_up("tradecraft", now + HOUR)
    assert not c._alerts_wait(now + HOUR) and c.core_out == {}


def test_a_short_gap_holds_only_its_own_ticks(tmp_path):
    c = _collector(tmp_path)
    c._core_down("cantex", T, ConnectionError())
    assert c._posts_wait(T) and c._alerts_wait(T)
    c._core_up("cantex", T + 300)
    assert not c._alerts_wait(T + 300) and c.core_out == {}


def test_one_answer_in_the_middle_does_not_start_the_wait_again(tmp_path):
    c = _collector(tmp_path, down_since={"tradecraft": T})
    now = T + 5 * 3600
    c._core_up("tradecraft", now)
    c._core_down("tradecraft", now + 300, ConnectionError())
    assert c.down == {"tradecraft": now + 300}  # what the site says: not read since then
    assert not c._posts_wait(now + 300) and not c._alerts_wait(now + 300)


def test_a_restart_in_the_hour_after_an_outage_keeps_the_hold(tmp_path):
    c = _collector(tmp_path, down_since={"tradecraft": T})
    c._core_up("tradecraft", T + 5 * 3600)
    collect.write_json(c.state / "core_out.json", c.core_out)
    again = _collector(tmp_path, down_since={})
    assert again._alerts_wait(T + 5 * 3600 + 600)


def test_the_collector_starts_while_tradecraft_is_out_and_reads_it_once_it_answers(tmp_path):
    up = {"yes": False}

    def venue(request: httpx.Request) -> httpx.Response:
        if not up["yes"]:
            return httpx.Response(503, text="no available server")
        return httpx.Response(200, json={"pools": []})

    async def run():
        c = collect.Collector(tmp_path / "www")
        c.tradecraft._client = httpx.AsyncClient(transport=httpx.MockTransport(venue))
        c.cantex._client = httpx.AsyncClient(transport=httpx.MockTransport(venue))
        await c.start()  # raised VenueRequestError: the service restarted every 30 s and refreshed nothing
        with pytest.raises(VenueRequestError):
            await c.tradecraft.pool_states()
        up["yes"] = True
        assert await c.tradecraft.pool_states() == []  # no second connect needed
        await c.stop()
    asyncio.run(run())


# --- who a price claim may name -----------------------------------------------------------------

def test_a_venue_not_read_is_not_waited_for_and_not_named():
    now = time.time()
    check = {"t": now, "venues": {"tradecraft": {"status": "not checked"}, "cantex": {"status": "ok"}}}
    assert channel.checked_venues(check, now) == set()  # read but unchecked: as before, no claim at all
    assert channel.checked_venues(check, now, {"tradecraft"}) == {"cantex", "temple", "rocky", "kora"}
    check["venues"]["cantex"]["status"] = "gap"  # our math is off: still no claim at all
    assert channel.checked_venues(check, now, {"tradecraft"}) == set()
    ok = {"t": now, "venues": {"tradecraft": {"status": "ok"}, "cantex": {"status": "ok"}}}
    assert "tradecraft" not in channel.checked_venues(ok, now, {"tradecraft"})  # checked an hour ago, out now
    wed = datetime(2026, 12, 16, 9, 5, tzinfo=UTC)
    assert channel.due({}, wed, channel.checked_venues(ok, now, {"tradecraft"})) == "execution"


# --- a token whose market is gone ---------------------------------------------------------------

def _history(out: Path, key: str, old: float, now: int) -> None:
    ts = list(range(now - 8 * 86400 + 600, now - 60, 300))
    out.mkdir(parents=True, exist_ok=True)
    (out / "history.json").write_text(json.dumps({
        "t": ts, "usd": {key: [old] * len(ts)}, "premium": {}, "steps": [{**s, "t": ts[0]} for s in collect.STEPS]}))


@pytest.mark.parametrize(("cc", "has_market"), [("3000", False), ("30000", True)])  # $700 and $7,000 of pool
def test_a_token_left_with_dust_pools_has_a_price_and_no_move(tmp_path, monkeypatch, cc, has_market):
    now = int(time.time())
    _history(tmp_path / "www" / "api" / "v1", "CETH", 0.004, now)
    tickers = [{"base_currency": "cETH", "target_currency": "CC", "target_volume": "50000", "base_volume": "1"}]
    out = _tick(tmp_path, monkeypatch, states=[_state("cETH", cc, str(int(cc) * 20))], cantex={"tickers": tickers})
    row = next(t for t in out["tokens"]["tokens"] if t["key"] == "CETH")
    assert row["price_usd"] > 0 and row["volume_24h_usd"] > 1_000  # volume alone does not make it a market
    assert (row["change_24h"] is not None) is has_market and (row["change_7d"] is not None) is has_market
    assert (out["history"]["usd"]["CETH"][-1] is not None) is has_market
    cbtc = next(t for t in out["tokens"]["tokens"] if t["key"] == "CBTC")
    assert cbtc["price_usd"] and out["history"]["usd"]["CBTC"][-1]


def test_the_samples_of_the_outage_are_dropped_and_the_older_ones_stay(tmp_path):
    c = _collector(tmp_path)
    step = next(s for s in collect.STEPS if s["id"] == "no-market-no-sample")
    c.history = {"t": [T - 300, T, T + 300], "usd": {"CBNB": [489.0, 485.1, 502.1], "CBTC": [1.0, 2.0, 3.0]},
                 "premium": {}, "steps": [{**s, "t": 1} for s in collect.STEPS if s is not step]}
    c._mark_steps(T + 600)
    assert c.history["usd"] == {"CBNB": [489.0, None, None], "CBTC": [1.0, 2.0, 3.0]}
    assert c.history["steps"][-1]["id"] == "no-market-no-sample"


# --- the paper desk's tables on a phone ---------------------------------------------------------

def test_the_paper_desk_tables_scroll_inside_their_card():
    page = (Path(collect.__file__).parent / "site" / "index.html").read_text()
    desk = page[page.index("<h3>Router</h3><p class=\"sub\">A $1,000"):page.index("/* ---------- spread study")]
    assert desk.count('<table class="mini">') == desk.count('<div class="tablewrap"><table class="mini">') == 3
    assert desk.count("</tbody></table></div>") == 3
