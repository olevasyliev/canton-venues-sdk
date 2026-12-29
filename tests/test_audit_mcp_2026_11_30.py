"""MCP server and its GET routes after the 30 Nov 2026 audit: every answer says how old its data is
(and a stale quote says so in a sentence), token("CC") answers, bad sizes and times are refused with a
clear error instead of HTTP 500, and the call log cannot fill the disk.

Without the ``mcp`` package (as on a laptop without the [venues] extra) the server is loaded against a
small stand-in for that package: the tools are plain functions either way, and what is tested here is
their own logic, not the MCP transport."""

from __future__ import annotations

import decimal
import importlib.util
import json
import logging
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
from starlette.requests import Request

SITE = Path(__file__).resolve().parents[1] / "examples" / "canton_venues"
sys.path.insert(0, str(SITE))

FEES = {"tradecraft": {"unit": "usd", "point": 0.10, "low": 0.10, "high": 1.40, "basis": "documented"},
        "oneswap": {"unit": "usd", "point": 1.30, "low": 1.0, "high": 2.0, "basis": "measured"},
        "temple": {"unit": "cc", "point": 1.5, "low": 1.5, "high": 1.5, "basis": "assumed"}}


def _stub_mcp() -> dict[str, types.ModuleType]:
    """The names mcp_server imports from the mcp package, each doing nothing but hand the function back."""
    class ToolError(Exception):
        pass

    class MCPServer:
        def __init__(self, *a, **kw):
            self.kw = kw

        def tool(self, *a, **kw):
            return lambda fn: fn

        def custom_route(self, *a, **kw):
            return lambda fn: fn

    mods = {n: types.ModuleType(n) for n in ("mcp", "mcp.server", "mcp.server.mcpserver",
                                              "mcp.server.mcpserver.exceptions", "mcp.server.transport_security",
                                              "mcp.types")}
    mods["mcp.server.mcpserver"].MCPServer = MCPServer
    mods["mcp.server.mcpserver.exceptions"].ToolError = ToolError
    mods["mcp.server.transport_security"].TransportSecuritySettings = lambda **kw: kw
    mods["mcp.types"].Icon = lambda **kw: kw
    mods["mcp.types"].ToolAnnotations = lambda **kw: SimpleNamespace(**kw)
    return mods


@pytest.fixture(scope="module")
def ms():
    try:
        import mcp  # noqa: F401
    except ImportError:
        stubs = _stub_mcp()
        saved = {k: sys.modules.get(k) for k in stubs}
        sys.modules.update(stubs)
        try:
            spec = importlib.util.spec_from_file_location("mcp_server_audit_2026_11_30", SITE / "mcp_server.py")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = mod
            spec.loader.exec_module(mod)
        finally:  # the stand-in leaves no trace for other tests, which skip without mcp
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
        return mod
    import mcp_server
    return mcp_server


def _fn(ms, name):
    f = getattr(ms, name)
    return getattr(f, "fn", f)


def _pool(venue: str, cc: str, usd: str) -> dict:
    return {"venue": venue, "token": "USDCx", "cc_reserve": cc, "token_reserve": usd, "formula": "cp",
            "fee_param": "0.003", "fee": "0.003", "lp_share": "0"}


def _write_api(ms, tmp_path: Path, monkeypatch, t: int, status: str = "ok") -> Path:
    """Every file a tool reads, all from one tick at unix time ``t``."""
    api = tmp_path / "api"
    api.mkdir(exist_ok=True)
    hist_t = [t - 8 * 86400 + 300 * i for i in range(8 * 288 + 1)]  # eight days in five-minute steps
    files = {
        "pools": {"t": t, "cc_usd": 0.1,
                  "pools": {"USDCX": {"tradecraft": _pool("tradecraft", "1000000", "100000"),
                                      "oneswap": _pool("oneswap", "200000", "19800")}},
                  "books": {"CC": {"CC/USDCx": {"venue": "temple", "symbol": "CC/USDCx", "quote": "USDCX",
                                                "quote_usd": 1.0, "fee": 0.0,
                                                "bids": [["0.0998", "500000"], ["0.0980", "500000"]],
                                                "asks": [["0.1002", "500000"], ["0.1020", "500000"]]}}},
                  "other_pools": [], "not_trading": []},
        "tokens": {"t": t, "tokens": [{"key": "USDCX", "symbol": "USDCx", "price_usd": 1.0, "change_24h": 0.0,
                                       "change_7d": 0.0, "liquidity_usd": 240000.0, "volume_24h_usd": 50000.0,
                                       "venues": {"tradecraft": {"price_usd": 1.0}}, "spark_7d": [1.0]}]},
        "summary": {"t": t, "status": status, "cc_usd": 0.1, "cc_change_24h": -0.012,
                    "cc_24h": {"volume_usd": 4_825_832.79, "venues": {"temple": 2_738_830.42}}},
        "premium": {"t": t, "assets": [{"key": "CC", "symbol": "CC", "kind": "reference", "reference": "global CC",
                                        "reference_usd": 0.0995, "canton_usd": 0.1, "premium": 0.005025,
                                        "premium_by_venue": {"tradecraft": 0.005025, "temple": 0.005025},
                                        "status": "ok"}]},
        "lp": {"t": t, "pools": [{"venue": "tradecraft", "pair": "CC/USDCx", "tvl_usd": 200000.0},
                                 {"venue": "tradecraft", "pair": "CC/CBTC", "tvl_usd": 90000.0}]},
        "execution": {"t": t, "network_fee": FEES},
        "scan": {"t": t, "swap_cost_cc": {}, "routes": []},
        "perps": {"t": t, "markets": []},
        "exit": {"t": t, "sell_for": "USDCx", "worst_since": t - 86400, "not_trading": [],
                 "tokens": [{"key": "CC", "symbol": "CC", "ladder": []}]},
        "venues": {"t": t, "venues": []},
        "alerts": {"feed": []},
        # CC at 0.08 until seven days ago, 0.10 since: a 7-day change of +25%
        "history": {"t": hist_t, "usd": {"CC": [0.08 if x <= t - 7 * 86400 else 0.1 for x in hist_t]},
                    "premium": {}},
    }
    for name, doc in files.items():
        (api / f"{name}.json").write_text(json.dumps(doc))
    monkeypatch.setattr(ms, "API_DIR", str(api))
    ms._cache.clear()
    return api


# --- 1. stale data is said -------------------------------------------------------------------------------

def test_a_quote_says_how_old_its_prices_are_and_warns_when_stale(ms, tmp_path, monkeypatch):
    quote = _fn(ms, "quote")
    _write_api(ms, tmp_path, monkeypatch, int(time.time()) - 3000)  # the 29 Nov outage: 50 minutes
    q = quote("CC", "USDCx", amount=1000)
    assert q["best_venue"] and 2990 <= q["age_s"] <= 3100 and q["stale"] is True
    assert q["warning"] == ("These prices are 50 minutes old and the collector has not refreshed them; "
                            "do not read them as live.")
    assert list(q)[-4:] == ["age_s", "stale", "not_read", "warning"]  # new fields last

    _write_api(ms, tmp_path, monkeypatch, int(time.time()) - 60)
    q = quote("CC", "USDCx", amount=1000)
    assert q["stale"] is False and "warning" not in q and q["age_s"] < 120

    # a failed tick leaves the files at the last good one: stale at once, whatever the age
    _write_api(ms, tmp_path, monkeypatch, int(time.time()) - 60, status="error")
    q = quote("CC", "USDCx", amount=1000)
    assert q["stale"] is True and "collector has not refreshed" in q["warning"]


def test_every_answer_with_as_of_carries_age_and_stale(ms, tmp_path, monkeypatch):
    t = int(time.time()) - 1200
    _write_api(ms, tmp_path, monkeypatch, t)
    answers = {
        "market_overview": _fn(ms, "market_overview")(),
        "list_tokens": _fn(ms, "list_tokens")(),
        "token": _fn(ms, "token")("USDCx"),
        "premiums": _fn(ms, "premiums")(),
        "spreads": _fn(ms, "spreads")(),
        "pools": _fn(ms, "pools")(),
        "perps": _fn(ms, "perps")(),
        "exit_cost": _fn(ms, "exit_cost")("CC"),
    }
    for name, a in answers.items():
        assert a["as_of"] == t and 1190 <= a["age_s"] <= 1300 and a["stale"] is True, name
        # what it leaves out and a sentence to pass on, from 29 Dec 2026, in every answer
        assert list(a)[-4:] == ["age_s", "stale", "not_read", "warning"], name
        assert a["not_read"] == [] and "20 minutes old" in a["warning"], name
    sale = _fn(ms, "exit_cost")("CC", amount_usd=100)["this_sale"]
    assert sale["warning"].startswith("These prices are 20 minutes old")


# --- 2. token("CC") -----------------------------------------------------------------------------------------

def test_token_cc_answers_in_the_shape_of_every_other_token(ms, tmp_path, monkeypatch):
    t = int(time.time()) - 60
    _write_api(ms, tmp_path, monkeypatch, t)
    cc = _fn(ms, "token")("cc")
    usdcx = _fn(ms, "token")("USDCx")
    assert [k for k in cc if k != "note"] == list(usdcx)  # the same fields in the same order, and a note
    assert cc["symbol"] == "CC" and cc["price_usd"] == 0.1 and cc["change_24h"] == -0.012
    assert cc["volume_24h_usd"] == 4_825_832.79
    bv = cc["by_venue"]
    assert set(bv) == {"tradecraft", "oneswap", "temple"}
    assert bv["tradecraft"]["price_usd"] == pytest.approx(0.1) and bv["oneswap"]["price_usd"] == pytest.approx(0.099)
    assert bv["tradecraft"]["liquidity_usd"] == pytest.approx(200_000) and bv["oneswap"]["liquidity_usd"] == pytest.approx(40_000)
    assert bv["temple"]["price_usd"] == pytest.approx(0.1) and bv["temple"]["market"] == "CC/USDCx"
    assert bv["temple"]["spread_bps"] == pytest.approx((0.1002 / 0.0998 - 1) * 10_000, abs=0.01)
    assert cc["liquidity_usd"] == pytest.approx(sum(x["liquidity_usd"] for x in bv.values()), abs=0.01)
    assert cc["premium"] == {"vs": "global CC", "premium": 0.005025, "outside_price_usd": 0.0995,
                             "by_venue": {"tradecraft": 0.005025, "temple": 0.005025}}
    assert [p["pair"] for p in cc["pools"]] == ["CC/USDCx"]
    assert cc["change_7d"] == pytest.approx(0.25)
    assert len(cc["price_history_7d"]) == 168 and cc["price_history_7d"][-1] == 0.1
    assert cc["as_of"] == t and cc["stale"] is False and "CC/USDCx" in cc["note"]
    assert cc["page"] == "https://cantonvenues.com/"


def test_token_cc_without_history_keeps_the_rest(ms, tmp_path, monkeypatch):
    api = _write_api(ms, tmp_path, monkeypatch, int(time.time()) - 60)
    (api / "history.json").unlink()
    cc = _fn(ms, "token")("CC")
    assert cc["price_usd"] == 0.1 and cc["change_7d"] is None and cc["price_history_7d"] is None


def test_a_dollar_sized_quote_selling_cc_still_works(ms, tmp_path, monkeypatch):
    _write_api(ms, tmp_path, monkeypatch, int(time.time()) - 60)
    q = _fn(ms, "quote")("CC", "USDCx", amount_usd=100)
    assert q["amount_in"] == pytest.approx(1000) and q["best_venue"] in {"tradecraft", "temple", "oneswap"}


# --- 3. bad sizes and times -----------------------------------------------------------------------------------

@pytest.mark.parametrize("kw", [{"amount": float("nan")}, {"amount": float("inf")}, {"amount": -5.0},
                                {"amount": 0.0}, {"amount_usd": float("nan")}, {"amount_usd": -1.0}])
def test_quote_refuses_a_size_that_is_not_a_finite_number_above_zero(ms, tmp_path, monkeypatch, kw):
    _write_api(ms, tmp_path, monkeypatch, int(time.time()) - 60)
    with pytest.raises(ms.ToolError, match="must be a finite number above 0"):
        _fn(ms, "quote")("CC", "USDCx", **kw)


def _get(route, path: str, query: str):
    req = Request({"type": "http", "method": "GET", "path": path, "query_string": query.encode(), "headers": []})
    r = anyio.run(route, req)
    return r.status_code, json.loads(r.body)


@pytest.mark.parametrize("query", ["amount=nan", "amount=inf", "amount=1e999", "amount=-5", "amount=0",
                                   "amount_usd=NaN"])
def test_the_quote_route_answers_a_bad_size_with_400(ms, tmp_path, monkeypatch, query):
    _write_api(ms, tmp_path, monkeypatch, int(time.time()) - 60)
    status, body = _get(ms.quote_route, "/quote", f"sell=CC&buy=USDCx&{query}")
    assert status == 400 and "finite number above 0" in body["error"]
    assert _get(ms.quote_route, "/quote", "sell=CC&buy=USDCx&amount=1000")[0] == 200


@pytest.mark.parametrize("query, says", [
    ("amount_in=nan&amount_out=1&time=2026-10-27T11:20:00Z", "finite positive"),
    ("amount_in=1e999&amount_out=1&time=2026-10-27T11:20:00Z", "finite positive"),
    ("amount_in=10&amount_out=-1&time=2026-10-27T11:20:00Z", "finite positive"),
    ("amount_in=10&amount_out=1&time=1000000000000000", "in the future"),
    ("amount_in=10&amount_out=1&time=-99999999999999999", "the record is empty"),
    ("amount_in=10&amount_out=1&time=2%C2%B2", "ISO"),  # "2²": isdigit, yet int() refuses it
])
def test_the_check_route_answers_a_bad_size_or_time_with_400(ms, tmp_path, monkeypatch, query, says):
    monkeypatch.setattr(ms, "STATE_DIR", str(tmp_path))  # no archive under it: the record is empty
    status, body = _get(ms.check_route, "/check", f"sell=CC&buy=USDCx&{query}")
    assert status == 400 and says in body["error"]


def test_check_trade_refuses_nan_as_a_tool_error(ms, tmp_path, monkeypatch):
    monkeypatch.setattr(ms, "STATE_DIR", str(tmp_path))
    with pytest.raises(ms.ToolError, match="finite positive"):
        _fn(ms, "check_trade")("CC", "USDCx", float("nan"), 1.0, "2026-10-27T11:20:00Z")


def test_a_pricing_error_is_a_short_422_and_a_logged_traceback(ms, caplog):
    def broken():
        return decimal.Decimal("NaN") > 0  # decimal.InvalidOperation, as an unchecked NaN once raised

    def missing():
        return {}["cc_usd"]

    with caplog.at_level(logging.ERROR, logger="canton_venues.mcp"):
        r = ms._json(broken)
        k = ms._json(missing)
    assert r.status_code == 422 and json.loads(r.body) == {"error": "this request could not be priced (InvalidOperation)"}
    assert k.status_code == 422 and "KeyError" in json.loads(k.body)["error"]
    assert [rec.exc_info is not None for rec in caplog.records] == [True, True]


# --- 4. the call log ---------------------------------------------------------------------------------------

def _ctx(method, params):
    return SimpleNamespace(method=method, params=params, request=SimpleNamespace(client=SimpleNamespace(host="203.0.113.7")))


async def _answered(c):
    return {"content": [], "isError": False}


def test_the_call_log_cuts_long_names_and_strips_control_characters(ms, tmp_path, monkeypatch):
    log = tmp_path / "mcp-calls.jsonl"
    monkeypatch.setattr(ms, "CALL_LOG", log)

    async def run():
        await ms.log_calls(_ctx("initialize", {"clientInfo": {"name": "x" * 1_000_000, "version": "1"}}), _answered)
        await ms.log_calls(_ctx("initialize", {"clientInfo": {"name": "evil\n{\"t\":0}\x1b[2J‮", "version": "0.1\r"}}),
                           _answered)
        await ms.log_calls(_ctx("tools/call", {"name": "q" * 500_000}), _answered)
        await ms.log_calls(_ctx("initialize", {"clientInfo": {"name": "claude-ai", "version": "0.1"}}), _answered)

    anyio.run(run)
    rows = [json.loads(x) for x in log.read_text().splitlines()]
    assert len(rows) == 4 and log.stat().st_size < 1000
    assert rows[0]["client"] == "x" * 80
    assert rows[1]["client"] == 'evil{"t":0}[2J/0.1'
    assert rows[2]["tool"] == "q" * 80
    assert rows[3]["client"] == "claude-ai/0.1"


def test_the_call_log_moves_aside_past_its_size_and_keeps_one_old_file(ms, tmp_path, monkeypatch):
    log = tmp_path / "mcp-calls.jsonl"
    monkeypatch.setattr(ms, "CALL_LOG", log)
    monkeypatch.setattr(ms, "LOG_MAX_BYTES", 500)

    async def calls(n, tool):
        for _ in range(n):
            await ms.log_calls(_ctx("tools/call", {"name": tool}), _answered)

    anyio.run(calls, 8, "quote")  # ~90 B a line: past 500 B after six
    old = log.with_name("mcp-calls.jsonl.1")
    assert old.exists() and log.exists() and log.stat().st_size <= 500 + 100
    anyio.run(calls, 16, "token")  # two more moves: the second one's .1 holds only these
    assert "token" in old.read_text() and "quote" not in old.read_text()  # the older .1 was replaced
    assert sorted(p.name for p in tmp_path.iterdir()) == ["mcp-calls.jsonl", "mcp-calls.jsonl.1"]


def test_a_log_that_cannot_be_written_never_fails_a_call(ms, tmp_path, monkeypatch):
    monkeypatch.setattr(ms, "CALL_LOG", tmp_path)  # a directory: every write fails
    got = anyio.run(ms.log_calls, _ctx("tools/call", {"name": "quote"}), _answered)
    assert got == {"content": [], "isError": False}
