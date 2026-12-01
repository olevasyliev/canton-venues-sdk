"""The site read the way a professional reads it (1 Dec 2026): one measure under one name, the not-trading rule
applied everywhere, no "Best" on a trade that loses most of its value, every network fee with where it comes from,
and the spread study without the runs priced on Pool Party's frozen feed."""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import channel  # noqa: E402
import model as m  # noqa: E402
import spread_study  # noqa: E402
import venue_pages as vp  # noqa: E402
from test_kora_venue_2026_11_23 import _kora, _tick  # noqa: E402


def test_a_venue_grid_names_no_best_venue_past_a_ten_percent_loss_and_spells_out_every_other_cell():
    row = {"best": True, "cost": 50.0}
    assert vp._grid_cell(row, "Cantex") == '<span class="best">Best</span>'
    # the most back from a $500K trade into a $142K pool, losing 88%: not a place to trade it
    ruin = vp._grid_cell({"best": True, "cost": 8755.0}, "Cantex")
    assert "Best" not in ruin and "−88%" in ruin and "no venue fills this size within 10%" in ruin
    assert "fills 81%" in vp._grid_cell({"best": False, "partial": 0.81}, "Temple")
    assert "too thin" in vp._grid_cell(None, "Temple") and "n/a" not in vp._grid_cell(None, "Temple")
    assert vp._grid_cell({"best": False, "cost": 20.0}, "Temple") == '<span class="muted">No</span>'


def test_the_study_drops_the_runs_priced_on_pool_partys_frozen_feed_and_keeps_the_rest():
    frozen = spread_study.POOLPARTY_STILL_FROM
    before = {"v": 2, "start": frozen - 86400, "top": [{"buy": "cantex", "sell": "poolparty"}]}
    bad = {"v": 4, "start": frozen + 86400, "top": [{"buy": "cantex", "sell": "poolparty", "net": 3579.15}]}
    good = {"v": 4, "start": frozen + 2 * 86400, "top": [{"buy": "temple", "sell": "rocky"}]}
    assert spread_study.prune([before, bad, good]) == [before, good]


def test_the_prune_only_mode_rewrites_the_file_without_a_run(tmp_path):
    path = tmp_path / "spreads.json"
    frozen = spread_study.POOLPARTY_STILL_FROM
    m_runs = [{"v": 4, "start": frozen + 1, "end": frozen + 3601, "top": [{"buy": "poolparty", "sell": "cantex"}]},
              {"v": 5, "start": frozen + 9, "end": frozen + 3609, "top": []}]
    spread_study.write_json(path, {"runs": m_runs, "t": frozen + 3609})
    out = spread_study.append_run(path, None)
    assert [r["v"] for r in out["runs"]] == [5] and out["t"] == frozen + 3609


def test_every_network_fee_says_where_it_comes_from_and_the_order_books_charge_none_per_trade():
    table = m.fee_table_json()
    assert all(row.get("source") for row in table.values())
    for v in ("temple", "kora", "rocky"):
        assert table[v]["point"] == 0 and table[v]["source"].startswith("none per trade")
    assert table["kora"]["basis"] == "observed" and "not confirmed by Kora" in table["kora"]["source"]
    assert table["poolparty"]["basis"] == "assumed" and m.fee_known("kora") and not m.fee_known("poolparty")
    assert m.swap_cost_cc("kora", Decimal("0.125")) == 0


def test_a_tokens_depth_and_reserves_are_two_figures_and_a_pool_not_trading_is_in_neither(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch, optional={"kora": _kora()})
    for t in out["tokens"]["tokens"]:
        live = {v: x for v, x in t["venues"].items() if "not_trading_since" not in x}
        assert set(t["venues_trading"]) == set(live)
        assert t["depth_1pct_usd"] == round(sum(x["depth_1pct_usd"] or 0 for x in live.values()), 2)
        assert t["reserves_usd"] == round(sum(x["liquidity_usd"] for x in live.values() if "market" not in x), 2)


def test_the_weekly_execution_post_says_when_a_venues_fee_stopped_being_assumed():
    # hours before 1 Dec 2026 charged Kora and Rocky an assumed 1.5 CC; the week's post says so, then none
    t = 1796125056  # 1 Dec 2026, 11:37 UTC
    st = {"assumed": [], "fee": None, "until": [("Kora", t), ("Rocky", t)]}
    assert channel.assumed_fee_note(st) == "; Kora and Rocky: network fee assumed at 1.5 CC until 1 Dec, none since"
    assert channel.assumed_fee_note({"assumed": [], "fee": None, "until": []}) == ""
