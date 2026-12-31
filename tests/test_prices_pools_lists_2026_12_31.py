"""A wrong price, a wrong pool and a name that left a list (guards.py, 31 Dec 2026). The review of 30 Dec found that
each still reached the site with nothing said; every case here is one of its rows, on made-up figures. Each rule has
to fire on the fault, stay silent on the ordinary thing that looks like it, and end when the fault does."""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import gaps  # noqa: E402
import guards as g  # noqa: E402
import listings  # noqa: E402
import model as m  # noqa: E402
import watchdog  # noqa: E402
from test_accuracy_batch1 import _book, _state, _tick, _Venue  # noqa: E402
from test_kora_trusd_2026_12_29 import _books, _kora  # noqa: E402
from test_temple_every_quote_2026_12_30 import _temple  # noqa: E402

D = Decimal
T0 = int(datetime(2026, 12, 31, 12, 0, tzinfo=UTC).timestamp())
ROWS = {v: {"id": v, "name": n, "kind": k, "status": "priced", "volume_24h_usd": 9e6} for v, n, k in (
    ("temple", "Temple", "Spot order book"), ("kora", "Kora", "Spot order book"), ("cantex", "Cantex", "Spot AMM"))}


def _run(steps, every: int = 300) -> list[list[dict]]:
    x, out = g.Guards(None), []
    for i, step in enumerate(steps):
        x.begin(T0 + i * every)
        step(x)
        x.state = json.loads(json.dumps(x.state))  # as kept on disk between two ticks
        out.append(x.end())
    return out


def _text(found: list[dict]) -> str:
    return " ".join(e["text"] for e in gaps.build(list(ROWS.values()), T0 + 900, since={}, stale={}, odd=found))


# --- which pages and trades a note goes to ---

@pytest.mark.parametrize("venue, missing, market, on, off", [
    ("temple", "books_still", "CC/USDC", "CC EXAU", ""),          # CC's own book: every trade may go through it
    ("edel", "markets", "CC/USDCx", "CC EXAU", ""),               # so it was to 31 Dec 2026 on none of them
    ("cantex", "pools_size", "CC/USDCx", "CC EXAU", ""),
    ("cantex", "pools_size", "CC/CBTC", "CBTC", "CC EXAU"),
    ("oneswap", "pools_size", "cSOL/TUSDT", "CSOL TUSDT", "CC USDCX"),
    ("tradecraft", "pools_size", "EDELx/USDCx V7", "EDELX", "USDCX"),
    ("temple", "books_quote", "cSOL/SBC", "CSOL", "SBC EXAU"),
    ("kora", "books_odd", "CBTC-trUSD", "CBTC", "TRUSD EXAU"),
])
def test_a_note_is_beside_what_it_touches(venue, missing, market, on, off):
    e = [{"venue": venue, "name": venue, "missing": missing, "markets": [market], "affects": ["prices"]}]
    assert all(gaps.touching(e, k) for k in on.split()) and not any(gaps.touching(e, k) for k in off.split())


def test_the_home_page_knows_the_same_kinds_and_book_venues():
    page = (Path(gaps.__file__).parent / "site" / "index.html").read_text()
    kinds = page.split("const GAP_BY_MARKET = ")[1].split(";")[0]
    assert json.loads(kinds) == list(gaps.BY_MARKET)
    assert json.dumps(list(gaps.BOOK_VENUES)) + ".includes(x.venue)" in page
    assert set(gaps.BOOK_VENUES) == set(m.BOOK_TAKER_FEE)


@pytest.mark.skipif(not shutil.which("node"), reason="node reads the page's own script")
def test_the_home_page_puts_every_note_where_python_does():
    page = (Path(gaps.__file__).parent / "site" / "index.html").read_text()
    script = page[page.index("const gapsOf = "):page.index("const andList = ")]
    markets = {"temple": ["CC/USDC", "cSOL/SBC", "CBTC/eXAU"], "kora": ["CC-USDCx", "CBTC-trUSD"], "edel": ["CC/USDCx"],
               "cantex": ["CC/CBTC", "CC/USDCx"], "oneswap": ["cSOL/TUSDT", "EDELx/USDCx"], "tradecraft": ["Amulet/RIZE V7", "EDELx/MOD V7"]}
    kinds = [k for k in (*gaps.SAID.values(), "markets", "all", "books", "volume", "pairs") if k != "depth_fell"]
    entries = [{"venue": v, "missing": k, "markets": [x], "affects": ["prices"]} for v, xs in markets.items() for x in xs for k in kinds]
    entries += [{"venue": v, "missing": k, "markets": [], "affects": ["prices"]} for v in markets for k in ("route", "volume_odd", "levels", "all")]
    entries += [{"venue": None, "missing": "depth_fell", "markets": [k], "affects": ["prices"]} for k in ("cSOL", "CC")]
    entries += [{"venue": "supanova", "missing": "coins", "markets": x, "affects": ["prices"]} for x in (["CC", "EDELx"], ["NEOPRIME"])]
    keys = ["CC", "CBTC", "CSOL", "EDELX", "USDCX", "TUSDT", "SBC", "RIZE", "EXAU", "NEOPRIME"]
    out = subprocess.run(["node", "-e", f"const D = {{summary: {{not_read: {json.dumps(entries)}}}}};\n{script}\n"
                          f"const all = D.summary.not_read;\nconsole.log(JSON.stringify({json.dumps(keys)}.map((k) => gapsFor(k, 'prices').map((x) => all.indexOf(x)))));"],
                         capture_output=True, text=True, timeout=60, check=True).stdout
    for k, got in zip(keys, json.loads(out), strict=True):
        assert [entries[i] for i in got] == gaps.touching(entries, k), k


# --- who has to do what ---

def test_the_owner_is_asked_only_for_what_does_not_end_by_itself():
    def told(kind, **x):
        odd = [{"venue": "temple", "kind": kind, "since": T0, **x}]
        return watchdog.check({"t": T0 + 900, "status": "ok", "odd": odd}, {}, datetime.fromtimestamp(T0 + 901, UTC))[0]
    assert told("price", names=["A/USDC"], prices={"A/USDC": [1.0, 10.0, 1.0]}).endswith(watchdog.ACT)
    assert told("quote", names=["A/SBC"], quotes={"SBC": 9.9}).endswith(watchdog.ACT)
    for text in (told("size", names=["CC/A"], times={"CC/A": 50.0}), told("still", names=["A/USDC"], off={"A/USDC": 0.03}),
                 told("depth", token="A", was=7e5, now=0)):
        assert text.endswith(watchdog.NO_ACT)
