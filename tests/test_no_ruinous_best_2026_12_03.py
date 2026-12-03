"""3 Dec 2026: the API names no best venue past a 10% loss, as the page has since 1 Dec.

A $1M CC sale through the quote tool named Tradecraft's pool best: it returned $222K. The page already said
"no venue within 10% of the market" for such sizes; execution.json's ``best``/``best_net``, quote()'s and
exit_cost()'s ``best_venue`` did not (197 of 398 live execution rows had a best costing over 10%).
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

SITE = Path(__file__).resolve().parents[1] / "examples" / "canton_venues"
sys.path.insert(0, str(SITE))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import exec_history  # noqa: E402
import model as m  # noqa: E402
import selfcheck as sc  # noqa: E402
import venue_pages  # noqa: E402
from test_partial_fills_2026_11_30 import ladders  # noqa: E402

NAMES = ("best", "edge_bps", "best_net", "edge_net_bps", "no_best")


def test_past_a_ten_percent_loss_only_the_best_and_its_edge_change(monkeypatch):
    new = ladders()
    with monkeypatch.context() as mp:
        mp.setattr(m, "drop_ruinous_best", lambda r: r)
        old = ladders()
    dropped = 0
    for k in old:
        assert len(old[k]) == len(new[k])
        for a, b in zip(old[k], new[k]):
            assert {f: x for f, x in a.items() if f not in NAMES} == {f: x for f, x in b.items() if f not in NAMES}
            ruin = a["cost_bps"][a["best"]] > m.NO_BEST_PAST_BPS
            assert (b["best"], b["edge_bps"]) == ((None, None) if ruin else (a["best"], a["edge_bps"]))
            net_ruin = m.net_cost_bps(a, a["best_net"]) > m.NO_BEST_PAST_BPS
            assert (b["best_net"], b["edge_net_bps"]) == ((None, None) if net_ruin else (a["best_net"], a["edge_net_bps"]))
            # the row itself says why its best is empty (F 3 Dec 2026: how would they know?)
            assert b.get("no_best") == (m.NO_BEST_ROW if ruin else m.NO_BEST_NET_ROW if net_ruin else None)
            dropped += ruin
    assert dropped > 0  # the fixture has ruinous sizes, so the rule was exercised


def test_the_self_check_wants_no_name_past_ten_percent_and_a_name_within_it():
    out = {"tradecraft": 90.0, "cantex": 80.0, "temple": None}
    ruin, fine = {"tradecraft": 1500.0}.get, {"tradecraft": 500.0}.get
    assert sc._argmax_ok(out, None, ruin) and not sc._argmax_ok(out, "tradecraft", ruin)
    assert sc._argmax_ok(out, "tradecraft", fine) and not sc._argmax_ok(out, None, fine)
    assert not sc._argmax_ok(out, "cantex", fine)  # not the one that returns the most
    assert sc._argmax_ok({"temple": None}, None, fine)  # nobody fills: nobody named, as before


def test_the_self_check_wants_the_reason_beside_an_empty_best():
    row = {"side": "sell", "size_usd": 500_000, "amount_in": 1.0, "out": {"tradecraft": 0.2},
           "cost_bps": {"tradecraft": 8000.0}, "best": None, "edge_bps": None}
    def found(row: dict) -> str:
        r = sc.Result()
        sc._rows_consistent({"key": "USDCX", "kind": "usd", "rows": [row]}, None, r)
        return " ".join(str(f) for f in r.findings)

    assert "no no_best saying why" in found(row)
    assert "no no_best saying why" not in found(row | {"no_best": m.NO_BEST_ROW})


def test_one_line_drawn_in_the_page_the_venue_pages_the_api_and_the_self_check():
    page = (SITE / "site" / "index.html").read_text()
    assert int(re.search(r"const NO_FILL_BP = (\d+);", page).group(1)) == m.NO_BEST_PAST_BPS
    assert venue_pages.NO_FILL_BPS == sc.NO_BEST_PAST_BPS == m.NO_BEST_PAST_BPS == 1000


def test_the_hourly_record_keeps_a_row_with_no_best():
    rows = [{"side": "sell", "size_usd": 500_000, "best": None, "edge_bps": None, "best_net": None,
             "edge_net_bps": None},
            {"side": "sell", "size_usd": 1_000, "best": "temple", "edge_bps": 12.345, "best_net": "temple",
             "edge_net_bps": 6.789}]
    s = exec_history.sample(1_796_237_929, [{"key": "USDCX", "rows": rows, "venues": ["temple"]}], {})
    assert s["rows"] == [["USDCX", "sell", 500_000, None, None, None, 0.0],
                         ["USDCX", "sell", 1_000, "temple", 12.35, "temple", 6.79]]
