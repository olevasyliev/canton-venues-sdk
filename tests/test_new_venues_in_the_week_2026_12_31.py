"""31 Dec 2026: a venue read for under seven days is named as not counted from its first day, on the weekly page and in
volume.json, and the first Monday posts that count it say so. OneSwap, Supanova and Cardiv, read since 30 Dec, were in no
total and named in none that day, and the post of 11 Jan would have grown by them without a word."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import channel  # noqa: E402
import volume_ledger as vl  # noqa: E402
import weekly as wk  # noqa: E402
import xpost  # noqa: E402
from test_weekly import DAY, END, FINAL, hist  # noqa: E402
from test_xpost import EIGHT, FIVE, JAN4, _january  # noqa: E402

VENUES = [{"slug": s, "name": n} for s, n in (("temple", "Temple"), ("oneswap", "OneSwap"), ("pool-party", "Pool Party"))]


def _read_since(first: int, until: int, vol: float = 700_000.0, tvl_from: int | None = None) -> dict:
    """An hourly record of OneSwap: its pools from the start, its volume from ``first``."""
    h = hist(days=21, read=until)
    ts = list(range(tvl_from or first - 2 * DAY, until + 1, 3600))
    h["hourly"] = {"t": ts, "venues": {"oneswap": {"tvl": [1e6] * len(ts), "spot_volume": [vol if t >= first else None for t in ts]}}}
    return h


def test_from_its_first_hour_it_is_named_as_not_counted():
    first = FINAL + 4 * 3600  # read since eleven this morning: no day of it has closed
    h = _read_since(first, first + 3600)
    w = wk.week(h, first + 3600)
    (x,) = [x for x in w["left_out"] if x["slug"] == "oneswap"]
    assert x["why"] == "our record of its volume starts on 7 Oct, so it has no full week yet"
    assert (x["known_days"], x["known_usd"], x["since"]) == (0, 0, "2026-10-07")
    assert any(n.startswith("Not in the total: OneSwap, our record of its volume starts on 7 Oct") for n in wk.notes(w))
    doc = vl.build(h, {}, first + 3600, VENUES)
    assert all("OneSwap" in d["missing"] and "OneSwap" not in d["venues"] for d in doc["by_day"])
    row = next(v for v in doc["venues"] if v["slug"] == "oneswap")
    assert all(d["usd"] is None and d["check"] == "none" for d in row["days"])


def test_a_venue_whose_volume_was_never_read_or_not_in_these_days_is_in_no_list():
    h = _read_since(END, FINAL)
    h["hourly"]["venues"]["oneswap"].pop("spot_volume")
    assert not [x for x in wk.week(h, FINAL)["left_out"] if x["slug"] == "oneswap"]
    assert "OneSwap" not in vl.build(h, {}, FINAL, VENUES)["by_day"][-1]["missing"]
    old = _read_since(END - 60 * DAY, END - 50 * DAY)  # read once, and not since the month began
    assert "OneSwap" not in vl.build(old, {}, FINAL, VENUES)["by_day"][-1]["missing"]


def test_the_first_full_week_says_so_and_the_next_does_not():
    first = END - 12 * DAY + 5 * 3600  # five days of the week before
    w = wk.week(_read_since(first, FINAL), FINAL)
    assert [v["slug"] for v in w["joined"]] == ["oneswap"] and w["change"] is None
    api = wk._api(w, FINAL)
    assert api["joined"] == [{"slug": "oneswap", "name": "OneSwap", "total_usd": 4_900_000.0}]
    assert "OneSwap is counted for the first time ($4.9M): the seven days before this period are without it." in api["notes"]
    monday = datetime.fromtimestamp(FINAL, UTC)
    line = "Counted for the first time: OneSwap"
    assert f"{line}, $4.9M of the total." in channel.weekly_post(api, monday).html
    assert f"{line} ($4.9M)." in xpost.weekly(api, monday).text
    w = wk.week(_read_since(first - 7 * DAY, FINAL), FINAL)
    assert not w["joined"] and "joined" not in wk._api(w, FINAL) and w["change"] is not None
    assert "first time" not in channel.weekly_post(wk._api(w, FINAL), monday).html


@pytest.mark.parametrize("left", [[], ["Rocky", "Pool Party"], FIVE, EIGHT])
@pytest.mark.parametrize("new", [FIVE[:1], FIVE[1:], EIGHT])
def test_the_x_draft_always_fits_and_always_says_it(left, new):
    # a week that counts a venue for the first time has no week before to compare with (weekly.week)
    w = {**_january(left), "change": None, "joined": [{"slug": n.lower(), "name": n, "total_usd": 2_200_000.0} for n in new]}
    text = xpost.weekly(w, JAN4).text
    assert xpost.x_len(text) <= 280 and "ounted for the first time" in text and "$209.7M" in text and "@cantex_io 3.1%" in text
    assert not left or "Not counted: " in text
