"""Every token wears its own logo or none (30 Dec 2026: USDC, BETH and Edel's stocks had none, and five dollar tokens
wore Tether's, whose CoinGecko id Cantex gives them)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parents[1] / "examples" / "canton_venues"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import collect  # noqa: E402
from test_accuracy_batch1 import _tick  # noqa: E402


def test_every_logo_of_ours_is_a_small_square_png_the_deploy_copies():
    for name in set(collect.LOGO_FILE.values()):
        raw = (HERE / "site" / f"logo-{name}.png").read_bytes()
        assert raw[:8] == b"\x89PNG\r\n\x1a\n" and len(raw) < 40_000
        assert int.from_bytes(raw[16:20], "big") == int.from_bytes(raw[20:24], "big") == 128
    assert {p.stem[5:] for p in (HERE / "site").glob("logo-*.png")} == set(collect.LOGO_FILE.values())
    assert "canton_venues/site/*.png" in (HERE / "deploy" / "deploy.sh").read_text()


def test_no_token_wears_another_tokens_logo_and_usdc_has_its_own():
    assert not set(collect.LOGO_ID) & set(collect.LOGO_FILE)
    assert not collect.NO_LOGO & (set(collect.LOGO_ID) | set(collect.LOGO_FILE))
    c = collect.Collector.__new__(collect.Collector)
    c.slow = {"tokens_info": [{"instrument_symbol": s, "instrument_admin": "a", "instrument_id": s, "coingecko_id": i}
                              for s, i in (("CC", "canton-network"), ("trUSD", "tether"), ("ONE", "tether"), ("BETH", "beth-network"))]}
    asked = {}

    async def answer(url, params=None):
        asked.update(params)
        return [{"id": i, "image": f"https://img/{i}.png"} for i in params["ids"].split(",")]
    c._json = answer
    asyncio.run(c._read_logos())
    assert "tether" not in asked["ids"] and "beth-network" not in asked["ids"]
    assert c._logo("CC") == "https://img/canton-network.png" and c._logo("TRUSD") == "https://img/tori-trusd.png"
    assert c._logo("USDC") == "https://img/usd-coin.png" and c._logo("ONE") is None and c._logo("NEW") is None
    assert c._logo("BETH") == "https://cantonvenues.com/logo-beth.png"


def test_a_tick_without_coingecko_still_has_our_own_files(tmp_path, monkeypatch):
    out = _tick(tmp_path, monkeypatch)
    assert out["summary"]["cc_image"] is None and all("image" in t for t in out["tokens"]["tokens"])
