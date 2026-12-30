"""The daily cross-check, with every outside fetch mocked."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import crosscheck as cx

NOW = datetime(2026, 10, 7, 7, 0, tzinfo=UTC)
CC = 0.12


def published(**over):
    figs = {"temple": {"spot_volume": 34e6}, "cantex": {"spot_volume": 3.6e6, "tvl": 3.1e6},
            "pool-party": {"spot_volume": 2600.0, "tvl": 168_000.0}, "oneswap": {"tvl": 234_000.0, "spot_volume": 720_000.0},
            "supanova": {"tvl": 400_000.0, "spot_volume": 170_000.0},
            "cardiv": {"spot_volume": 6_800.0},
            "rocky": {"perp_volume": 4.7e6, "spot_volume": 2.8e6}, "ekiden": {"perp_volume": 286_000.0}}
    for k, v in over.items():
        figs[k.replace("_", "-")].update(v)
    return {"venues": {s: {"t": int(NOW.timestamp()) - 600, "figures": f} for s, f in figs.items()}}


def fake_get(fail=(), **values):
    """Outside sources agreeing with ``published()`` unless ``values`` says otherwise."""
    v = {"temple": 34.2e6, "cantex_cc": 3.6e6 / CC, "pp_cc": 2600 / CC, "pp_res": 168_000 / CC / 2,
         "os_res": 234_000 / CC / 2, "os_vol": 720_000.0, "sn_res": 400_000 / CC / 2, "sn_cc": 170_000 / CC, "cd": 6_800.0, "rocky": 4.7e6, "ekiden": 286_000.0, "llama_cantex": 4.4e6,
         "llama_tvl": 2.8e6, "llama_rocky": 2.6e6} | values
    calls = []

    def get(url, params=None):
        calls.append(url)
        for name in fail:
            if name in url:
                raise OSError("down")
        if url == cx.GECKO:
            return {"canton-network": {"usd": CC}}
        if url == cx.TEMPLE:
            return {"total_volume_usd": str(v["temple"]), "markets": [{"symbol": "CC/USDC"}]}
        if url == cx.TEMPLE_LIST:
            return [{"base_currency": "CC", "target_currency": "USDC", "target_volume": str(v["temple"]), "last_price": "1"}]
        if url == cx.CANTEX:
            return {"data": {"volume_cc": str(v["cantex_cc"])}}
        if url == cx.CANTEX_TICKERS:  # the same day's CC, by pair, the CC on either side
            return [{"base_currency": "CBTC", "target_currency": "CC", "target_volume": v["cantex_cc"] - 1000, "base_volume": 1},
                    {"base_currency": "CC", "target_currency": "USDCx", "target_volume": 120, "base_volume": 1000}]
        if url == cx.CANBORSA:
            return [{"volume24hUsd": "350000"}]
        if url.endswith("/volume"):
            return {"perPool": {"Amulet-USDCx": {"volume": {"Amulet": str(v["pp_cc"]), "USDCx": "45"}},
                                "HECTO-USDC.B": {"volume": {"USDC.B": "101"}}}}
        if url.endswith("/tvl"):
            return {"pools": {"Amulet-USDCx": {"Amulet": str(v["pp_res"]), "USDCx": "1"},
                              "HECTO-USDC.B": {"HECTO": "9", "USDC.B": "9"}}}
        if url == cx.ONESWAP:
            cc = {"symbol": "CC", "id": "Amulet", "admin": "DSO::1220"}
            return [{"id": "rt-1", "assetX": cc, "assetY": {"symbol": "HANDL", "id": "HANDL", "admin": "x"},
                     "reserveX": str(v["os_res"]), "reserveY": "1"},
                    {"assetX": {"symbol": "HECTO", "id": "HECTO", "admin": "h"}, "assetY": cc,
                     "reserveX": "1", "reserveY": "999999", "visible": False}]
        if url.startswith(cx.ONESWAP[:-1] + "/") and url.endswith("/ticker"):  # the hidden pool, with no id, is not asked
            return {"volume24h": {"usd": str(v["os_vol"]) if "/rt-1/" in url else None, "swaps": None}}
        if url == cx.CARDIV:
            return {"data": [{"pair": "CC/USDXLR", "lastPrice": str(CC), "quoteVolume24h": str(v["cd"] / 2)},
                             {"pair": "cETH/USDXLR", "lastPrice": "1600", "quoteVolume24h": str(v["cd"] / 4)},
                             {"pair": "CBTC/cETH", "lastPrice": "31", "quoteVolume24h": str(v["cd"] / 4 / 1600)}]}
        if url == cx.SUPANOVA:  # a halted pool counts in neither figure
            return {"pools": [{"reserveCc": str(v["sn_res"]), "volume24hCc": str(v["sn_cc"])},
                              {"reserveCc": "9e9", "volume24hCc": "9e9", "halted": True}]}
        if url == cx.ROCKY_PERP:
            return [{"quoteVolume": str(v["rocky"] - 1e6)}, {"quoteVolume": "1000000"}]
        if url in (cx.EKIDEN, cx.EKIDEN_V2):  # its two versions, one of them without a trade
            return {"list": [{"turnover_24h": str(v["ekiden"] if url == cx.EKIDEN_V2 else 0)}]}
        if url == cx.LLAMA_DEXS:
            return {"protocols": [{"name": "Temple", "total24h": 34.5e6}, {"name": "Cantex", "total24h": v["llama_cantex"]},
                                  {"name": "Rocky Exchange Spot", "total24h": v["llama_rocky"]}, {"name": "Pool Party", "total24h": 2900}]}
        if url == cx.LLAMA_PROTOCOLS:
            return [{"name": "Cantex", "chainTvls": {"Canton": v["llama_tvl"]}}, {"name": "Pool Party", "chainTvls": {"Canton": 270_000}}]
        raise AssertionError(url)

    get.calls = calls
    return get


def test_silent_when_every_figure_agrees():
    text, rows = cx.run(published(), fake_get(), NOW)
    assert text is None
    checked = {(r["venue"], r["figure"]) for r in rows}
    assert {("temple", "spot_volume"), ("cantex", "spot_volume"), ("pool-party", "tvl"), ("oneswap", "tvl"), ("oneswap", "spot_volume"), ("supanova", "tvl"), ("supanova", "spot_volume"), ("cardiv", "spot_volume"),
            ("rocky", "perp_volume"), ("ekiden", "perp_volume"), ("cantex", "tvl")} <= checked
    # Pool Party's DefiLlama TVL counts non-CC pools too: never compared with our CC-pool liquidity
    assert not any(r["venue"] == "pool-party" and r["figure"] == "tvl" and "DefiLlama" in r["source"] for r in rows)
    # only CC legs and visible CC pools count, as on the card
    pp = next(r for r in rows if r["venue"] == "pool-party" and r["figure"] == "spot_volume" and "API" in r["source"])
    assert abs(pp["gap"]) < 0.01


def test_one_message_when_a_direct_figure_is_off_by_more_than_the_limit(monkeypatch):
    # Pool Party really holds 5 CC pools worth $169K; a card still showing $115K is 32% short
    text, _ = cx.run(published(pool_party={"tvl": 115_000.0}), fake_get(pp_res=169_000 / CC / 2), NOW)
    assert text.count("\n") == 2 and "pool-party tvl: card $115.0K" in text and "limit 15%" in text
    assert text.endswith("open a Canton session so it gets looked at.")
    sent = []
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t0k3n")
    monkeypatch.setenv("CONTACT_CHAT_ID", "42")

    def call(token, method, fields, timeout=15):
        sent.append((token, method, fields))
        return 200

    monkeypatch.setattr(cx.tgapi, "call", call)
    assert cx.send(text) and sent == [("t0k3n", "sendMessage", {"chat_id": "42", "text": text, "parse_mode": "HTML",
                                                               "disable_web_page_preview": "true"})]


def test_pools_without_cc_count_in_the_reference_as_on_the_card():
    # 2026-10-15 07:00: the cards count pools without CC (d578bdf), the reference counted CC pools
    # only, and the founder got "OneSwap +33%, Pool Party +62%" for a card that was right
    base = fake_get()

    def get(url, params=None):
        out = base(url, params)
        if url.endswith("/tvl"):  # $30K of USDC.B against CBTC: $60K more on the card
            out["pools"]["CBTC-USDC.B"] = {"CBTC": "0.37", "USDC.B": "30000"}
        if url == cx.ONESWAP:  # HECTO priced through its CC pool, then its HECTO/cETH pool counts
            cc = {"symbol": "CC", "id": "Amulet", "admin": "DSO::1220"}
            out += [{"id": "rt-2", "assetX": cc, "assetY": {"symbol": "HECTO", "id": "HECTO", "admin": "h"},
                     "reserveX": str(20_000 / CC), "reserveY": "200000"},
                    {"id": "rt-3", "assetX": {"symbol": "HECTO", "id": "HECTO", "admin": "h"},
                     "assetY": {"symbol": "cETH", "id": "cETH", "admin": "e"}, "reserveX": "100000", "reserveY": "4"},
                    {"id": "rt-4", "assetX": {"symbol": "CC", "id": "Amulet", "admin": "fake::1"},  # not CC: left out
                     "assetY": {"symbol": "USDCx", "id": "USDCx", "admin": "u"}, "reserveX": "1", "reserveY": "50000"}]
        return out

    pub = published(pool_party={"tvl": 168_000.0 + 60_000}, oneswap={"tvl": 234_000.0 + 40_000 + 20_000})
    text, rows = cx.run(pub, get, NOW)
    assert text is None, text
    ref = {r["venue"]: r["theirs"] for r in rows if r["figure"] == "tvl" and "DefiLlama" not in r["source"]}
    assert abs(ref["pool-party"] - 228_018) < 1 and abs(ref["oneswap"] - 294_000) < 1


def test_a_token_priced_two_pools_away_from_cc_still_values_its_pools():
    # 2026-11-21..28: OneSwap opened cSOL, eXAG and cETH pools against tf-usdt, whose only priced
    # neighbour is HECTO (itself priced through CC). The reference priced tokens one pool from CC
    # only, counted those pools as nothing, and told the founder daily that a right card was +45%.
    base = fake_get()

    def get(url, params=None):
        out = base(url, params)
        if url == cx.ONESWAP:
            cc = {"symbol": "CC", "id": "Amulet", "admin": "DSO::1220"}
            tok = lambda s: {"symbol": s, "id": s, "admin": s.lower()}  # noqa: E731
            out += [{"id": "rt-5", "assetX": cc, "assetY": tok("HECTO"), "reserveX": str(20_000 / CC), "reserveY": "200000"},
                    {"id": "rt-6", "assetX": tok("HECTO"), "assetY": tok("TUSDT"), "reserveX": "180000", "reserveY": "18000"},
                    {"id": "rt-7", "assetX": tok("cSOL"), "assetY": tok("TUSDT"), "reserveX": "300", "reserveY": "22000"},
                    {"id": "rt-8", "assetX": tok("AAA"), "assetY": tok("BBB"), "reserveX": "5", "reserveY": "5"}]  # no path: nothing
        return out

    # CC/HECTO $40K; HECTO/TUSDT $18K + $18K; cSOL/TUSDT twice its $22K of TUSDT
    pub = published(oneswap={"tvl": 234_000.0 + 40_000 + 36_000 + 44_000})
    text, rows = cx.run(pub, get, NOW)
    assert text is None, text
    ref = {r["venue"]: r["theirs"] for r in rows if r["figure"] == "tvl" and "DefiLlama" not in r["source"]}
    assert abs(ref["oneswap"] - 354_000) < 1


def test_defillama_gaps_use_their_own_looser_limit():
    # Rocky's spot volume has no keyless source of its own: DefiLlama is its only check
    # 20% under DefiLlama's: within LLAMA_GAP, silent
    assert cx.run(published(), fake_get(llama_rocky=3.5e6), NOW)[0] is None
    # 60% under: past LLAMA_GAP, reported
    text, _ = cx.run(published(), fake_get(llama_rocky=7e6), NOW)
    assert "rocky spot_volume" in text and "DefiLlama Canton DEX volume" in text and "limit 35%" in text
    # DefiLlama undercounts Rocky ($36 against our $219K on 10 Nov 2026): a card above it is not a fault
    quiet, rows = cx.run(published(), fake_get(llama_rocky=36.0), NOW)
    assert quiet is None and any(r.get("floor") for r in rows)


def test_a_defillama_gap_on_a_figure_the_venues_own_api_confirms_is_not_told():
    # 16.10 07:00 UTC: Pool Party $2.0K on the card and in its own API, $3.7K on DefiLlama
    text, rows = cx.run(published(), fake_get(llama_cantex=9e6), NOW)
    assert text is None, text
    assert any(r["venue"] == "cantex" and r.get("outranked") for r in rows)
    # the venue's own figure disagrees too: both are told
    text, _ = cx.run(published(), fake_get(llama_cantex=9e6, cantex_cc=9e6 / CC), NOW)
    assert "Cantex /volume" in text and "DefiLlama Canton DEX volume" in text


def test_a_failed_source_is_not_a_zero_and_stale_cards_are_reported():
    get = fake_get(fail=("ekiden", "templedigital"))
    text, rows = cx.run(published(), get, NOW)
    # nothing disagrees, but a source that did not answer is told (a silent check is not a pass, 2026-10-14)
    assert not any(r["venue"] in ("ekiden",) for r in rows)
    assert "sources did not answer" in text and "Not checked (source did not answer): ekiden, temple" in text
    old = published()
    for v in old["venues"].values():
        v["t"] -= 3 * 3600
    text, _ = cx.run(old, fake_get(fail=("ekiden",)), NOW)
    assert "card not republished for 3.2 h" in text and "Not checked (source did not answer): ekiden" in text
    one = published()
    next(iter(one["venues"].values()))["t"] -= 3 * 3600  # one card held, the others fresh: still told
    assert "card not republished for 3.2 h" in cx.run(one, fake_get(), NOW)[0]
    assert "is empty).\n" in cx.run({}, fake_get(), NOW)[0]


def test_a_silent_source_is_told_once_and_a_venue_the_collector_reports_down_is_left_to_the_watchdog():
    """30 Oct to 10 Nov 2026: Pool Party's API was out, the watchdog said so, and this check added
    "pool-party card not republished" and "Not checked: poolparty" every morning for eleven days."""
    held = published()
    held["venues"]["pool-party"]["t"] -= 300 * 3600
    get = fake_get(fail=("pool-party",))
    text, _ = cx.run(held, get, NOW)
    assert "pool-party card not republished for 300.2 h" in text and "source did not answer): poolparty" in text
    # the collector's summary names it as not read: nothing from here
    assert cx.run(held, get, NOW, down=frozenset({"poolparty"}))[0] is None
    # read again but its API still silent here: told the first day, with nothing to do, then not again
    state: dict = {}
    first, _ = cx.run(published(), get, NOW, state=state)
    assert "sources did not answer" in first and "Nothing for you to do" in first and state["failed"] == ["poolparty"]
    assert cx.run(published(), get, NOW, state=state)[0] is None
    # another source going silent is new; one that answers again and fails later is told again
    assert "source did not answer): ekiden" in cx.run(published(), fake_get(fail=("pool-party", "ekiden")), NOW, state=state)[0]
    assert cx.run(published(), fake_get(), NOW, state=state)[0] is None and state["failed"] == []
    assert "poolparty" in cx.run(published(), get, NOW, state=state)[0]
    # a figure that disagrees is told every day it holds, whatever was told before
    off = published(pool_party={"tvl": 115_000.0})
    assert all("pool-party tvl" in cx.run(off, fake_get(pp_res=169_000 / CC / 2), NOW, state=state)[0] for _ in range(2))


def test_no_secret_in_the_code_and_nothing_sent_without_one(monkeypatch):
    src = (Path(cx.__file__)).read_text()
    assert 'tgapi.call(token, "sendMessage"' in src and "os.getenv(\"TELEGRAM_BOT_TOKEN\")" in src
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("CONTACT_CHAT_ID", raising=False)
    assert cx.send("x") is False


def test_http_get_tries_again_after_a_server_error_but_not_after_a_client_error(monkeypatch):
    import io
    import urllib.error

    answers, waits = [], []

    def urlopen(req, timeout=None):
        code = answers.pop(0)
        if code != 200:
            raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(b""))
        return io.BytesIO(b'{"ok": 1}')

    monkeypatch.setattr(cx.urllib.request, "urlopen", urlopen)
    answers[:] = [502, 200]  # Temple's first answer for a cold window, then the data
    assert cx.http_get("https://x", sleep=waits.append) == {"ok": 1} and waits == [2]
    answers[:] = [502, 502, 502]
    try:
        cx.http_get("https://x", sleep=waits.append)
        raise AssertionError("three server errors must raise")
    except urllib.error.HTTPError:
        pass
    answers[:] = [400]
    try:
        cx.http_get("https://x", sleep=waits.append)
        raise AssertionError("a client error is not tried again")
    except urllib.error.HTTPError:
        pass
    assert answers == []
