"""Kora halted all nine of its markets on 30 Dec 2026 at 12:01 UTC and went on answering: its row still said
"priced", its volume was counted, and nothing said that no price of its was in any figure."""

from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import gaps  # noqa: E402
import watchdog  # noqa: E402
import xfigures  # noqa: E402
from test_accuracy_batch1 import _tick, _Venue  # noqa: E402
from test_kora_trusd_2026_12_29 import VOLUME, _kora  # noqa: E402


def _halted_kora() -> _Venue:
    markets = [replace(x, is_trading=False) for x in asyncio.run(_kora().markets())]

    def no_book(s, *_):
        raise AssertionError(f"{s} is halted: its book is not asked for")
    vols = {s: {"usd": Decimal(v), "stale": False, "as_of": None} for s, v in VOLUME.items()}
    return _Venue(markets=markets, taker_fees={}, order_book=no_book, volumes_usd=vols)


@pytest.fixture(scope="module")
def out(tmp_path_factory):
    with pytest.MonkeyPatch.context() as mp:
        return _tick(tmp_path_factory.mktemp("halted"), mp, optional={"kora": _halted_kora()})


def test_a_venue_with_every_market_halted_is_said_and_its_volume_stands(out):
    row = next(v for v in out["venues"]["venues"] if v["id"] == "kora")
    assert row["status"] == "volume" and row["volume_24h_usd"] == sum(map(float, VOLUME.values()))
    assert "halted by Kora" in row["note"]
    said = [x for x in out["summary"]["not_read"] if x["venue"] == "kora"]
    assert len(said) == 1 and said[0]["missing"] == "books" and said[0]["halted"]
    assert said[0]["short"].startswith("Kora's order books (every market halted by Kora; last seen open ")
    assert "until they open" in said[0]["text"] and "not read" not in said[0]["text"]
    assert "kora" not in out["summary"]["venues_priced"] and "kora" in out["summary"]["halted"]


def test_the_owner_hears_that_the_venue_did_it():
    t = datetime(2026, 12, 30, 14, 0, tzinfo=UTC).timestamp()
    line = watchdog._troubles({"halted": {"kora": t - 7200}}, t, False)["venue:kora"][1]
    assert line.startswith("Kora has halted every one of its markets, last seen open ")
    assert "venue:kora" not in watchdog._troubles({"halted": {"kora": t - 600}}, t, False)


def test_a_post_says_halted_and_not_that_we_could_not_read_it():
    row = {"id": "kora", "name": "Kora", "kind": "Spot order book", "status": "volume", "volume_24h_usd": 9e6}
    doc = {"not_read": gaps.build([row], 1798635600, since={}, stale={}, halted={"kora": 1798632060})}
    left = xfigures._left(doc, "CBTC")
    assert left == "Kora (halted)" and xfigures._not_in("Not counted", left) == "\n\nNot counted: Kora (halted)."
    assert xfigures._not_in("Not counted", "Rocky") == "\n\nNot counted, because we could not read them: Rocky."
