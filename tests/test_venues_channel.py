"""Offline tests for the Canton Venues channel's morning posts."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import channel  # noqa: E402

MON = datetime(2026, 10, 12, 9, 5, tzinfo=UTC)


def test_due_follows_the_weekday_once_a_day():
    checked = {"tradecraft", "cantex", "temple", "rocky"}  # a passing quote check (test_channel_pause)
    assert channel.due({}, MON) == "weekly"
    assert channel.due({}, MON.replace(hour=8)) is None
    assert channel.due({"date": "2026-10-12"}, MON) is None
    assert [channel.due({}, MON.replace(day=d), checked) for d in range(13, 19)] == \
        ["venue", "execution", "venue", "pegs", None, None]


def test_weekly_post_only_for_the_week_that_just_closed():
    w = {"slug": "2026-10-11", "t": 7, "label": "Canton DEX spot volume", "range": "5 to 11 Oct 2026",
         "total_usd": 262_646_343, "change": 0.051, "shares_shown": ["79.3%", "12.3%"],
         "venues": [{"name": "Temple"}, {"name": "Cantex"}]}
    post = channel.weekly_post(w, MON)
    assert post.photo == "https://cantonvenues.com/weekly/2026-10-11/card.png?v=7"
    assert "$262.6M" in post.html and "+5.1%" in post.html and "Temple 79.3%, Cantex 12.3%" in post.html
    assert channel.weekly_post({**w, "slug": "2026-10-10"}, MON) is None  # a held card is not posted
    tiny = {**w, "shares_shown": ["99.9%", "<0.1%"]}  # Telegram's HTML refuses a bare "<"
    assert "Cantex &lt;0.1%" in channel.weekly_post(tiny, MON).html


def test_venue_post_takes_turns_and_skips_venues_without_a_card():
    # each entry carries the card drawn and when (publish_guard.accept), as published.json does
    now = int(MON.timestamp())
    pub = {"venues": {"temple": {"card": {"t": now - 600, "head": {"rule": "spot_volume",
                                                                   "title": "The largest spot venue", "sub": "$29.7M"}}},
                      "rocky": {"card": {"t": now - 600, "head": {"rule": "perp_volume",
                                                                  "title": "The largest perps venue", "sub": "$7.1M"}}}}}
    cards = {"temple": now - 600, "rocky": now - 600}
    post, turn = channel.venue_post(pub, 0, cards, now=now)
    assert post.photo.endswith(f"/venues/temple/card.png?v={now - 600}") and "<b>Temple</b>" in post.html
    post, turn = channel.venue_post(pub, turn, cards, now=now)  # cantex has no head: skipped
    assert "<b>Rocky</b>" in post.html
    post, _ = channel.venue_post(pub, turn, cards, now=now)
    assert "<b>Temple</b>" in post.html  # round again
    assert channel.venue_post({}, 0, {}) == (None, 0)


def test_execution_post_counts_wins_net_of_fees(tmp_path, monkeypatch):
    monkeypatch.setattr(channel, "EXEC_SINCE", 0)  # the counting itself; the cut-off: test_channel_pause
    now = int(MON.timestamp())
    with (tmp_path / "2026-10-12.jsonl").open("w") as f:
        for h in range(30):
            best = "tradecraft" if h % 3 else "cantex"
            f.write(json.dumps({"t": now - 3600 * h, "rows": [
                ["USDCX", "sell", 1000, "cantex", 9.0, best, 10.0],
                ["USDCX", "buy", 10000, "tradecraft", 30.0, "tradecraft", 20.0],
                ["CBTC:USD", "buy", 1000, "rocky", 1.0, "rocky", 1.0]]}) + "\n")
    post = channel.execution_post(channel.read_exec(tmp_path, now))
    assert "<b>$1K</b>: Tradecraft 67% of the time, Cantex 33%" in post.html
    assert "<b>$10K</b>: Tradecraft 100% of the time. The next venue returned a median 0.20% less" in post.html
    assert "$50K" not in post.html and "Rocky" not in post.html
    assert channel.execution_post([]) is None


def test_pegs_post_skips_thin_pools_and_names_the_worst_reading():
    now = int(MON.timestamp())
    ts = [now - 300 * i for i in range(7 * 288)][::-1]
    usdcx = [0.001] * len(ts)
    usdcx[100] = -0.03            # one odd reading: not the furthest held
    usdcx[200:206] = [-0.012, -0.013, -0.015, -0.012, -0.014, -0.02]
    hist = {"t": ts, "premium": {"USDCX": usdcx, "USX": [0.03] * len(ts), "CC": [-0.004] * len(ts)}}
    tokens = [{"key": "USDCX", "symbol": "USDCx", "liquidity_usd": 1_600_000},
              {"key": "USX", "symbol": "USX", "liquidity_usd": 6_000}]
    post = channel.pegs_post(hist, tokens, {"USDCX": "USDCx", "CC": "CC"}, now)
    # 30 Nov 2026: 7 of 2,016 readings outside the band used to round to "100%" beside the furthest
    # held; a share that is not every reading never reads 100%
    assert "USDCx: within 0.5% of $1 99.6% of the time, furthest −1.20% held 30 min" in post.html
    assert "USX" not in post.html and "CC −0.40% vs global CC markets" in post.html
    assert channel.pegs_post({"t": ts[-10:], "premium": {}}, tokens, {}, now) is None


def test_execution_post_never_reads_zero_for_a_winner_and_gives_a_new_venue_its_own_hours(monkeypatch):
    # 25.11: Kora won 2 of 334 checks at $10K and the post said "Kora 0%"; added 23.11, its week share 5% at $1K
    # was 24% over the hours it was compared
    monkeypatch.setattr(channel, "EXEC_SINCE", 0)
    now = int(MON.timestamp())
    samples = []
    for h in range(168):
        t = now - 3600 * (167 - h)
        new = h >= 130  # the last 38 hours
        best_1k = "kora" if new and h % 2 else "temple"
        best_10k = "kora" if h == 160 else "temple"
        samples.append({"t": t, "venues": {"USDCX": ["temple", "tradecraft"] + (["kora"] if new else [])},
                        "rows": [["USDCX", "buy", 1000, "temple", 5.0, best_1k, 5.0],
                                 ["USDCX", "buy", 10000, "temple", 50.0, best_10k, 50.0]]})
    post = channel.execution_post(samples)
    assert "<b>$10K</b>: Temple 99% of the time, Kora under 1%." in post.html  # 167/168 and 1/168
    assert "<b>$1K</b>: Temple 89% of the time, Kora 11%." in post.html  # 19 of 168
    assert "Kora joined the comparison on " in post.html
    assert "since then it got the best price at $1K 50% of the time, at $10K 3%." in post.html  # 19/38, 1/38
    assert channel.share(0.0) == "0%" and channel.share(99.6) == "99%" and channel.share(100.0) == "100%"
    assert channel.share(12.5) == "13%" and channel.share(0.6) == "under 1%"


def test_the_caption_is_the_headline_on_the_card_not_the_one_accepted_since():
    # 10 Dec 2026: Rocky's card, drawn at 08:52, said "The deepest CBTC order books, $475K"; the headline
    # accepted on a later tick said "The deepest cSOL book, $384K", and that went out as its caption
    now = int(MON.timestamp())
    on_card = {"rule": "token_depth", "title": "The deepest CBTC order books",
               "sub": "$475K of book depth within 1% of mid across 2 books"}
    since = {"rule": "token_depth", "title": "The deepest cSOL book", "sub": "$384K of book depth within 1% of mid"}
    pub = {"venues": {"rocky": {"t": now - 60, "head": since, "card": {"t": now - 480, "head": on_card}}}}
    post, _ = channel.venue_post(pub, 0, {"rocky": now - 470}, now=now)
    assert "The deepest CBTC order books" in post.html and "$475K" in post.html
    assert "cSOL" not in post.html and "$384K" not in post.html
    # a card file drawn well apart from its record is not the card the record describes
    old = {"venues": {"rocky": {"t": now - 60, "head": since, "card": {"t": now - 25 * 60, "head": on_card}}}}
    assert channel.venue_post(old, 0, {"rocky": now - 60}, now=now) == (None, 0)
