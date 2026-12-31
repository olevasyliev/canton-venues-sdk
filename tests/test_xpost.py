"""Offline tests for the daily X post sent to the founder's chat (xpost.py)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import channel  # noqa: E402
import collect  # noqa: E402
import xpost  # noqa: E402

MON = datetime(2026, 11, 9, 9, 5, tzinfo=UTC)
WED = datetime(2026, 11, 11, 9, 5, tzinfo=UTC)
CHECKED = {"tradecraft", "cantex", "temple", "rocky"}
WED_T = int(WED.timestamp())
HEADS = {
    "temple": {"rule": "spot_volume", "title": "The largest spot venue on Canton",
               "sub": "$19.3M traded in the last 24 hours, 92% of Canton DEX spot volume"},
    "tradecraft": {"rule": "best_count", "title": "Best price on 19 of 32 CC trades at $1K",
                   "sub": "Pool fees, price impact and network fees included"},
    "ekiden": {"rule": "read", "title": "Ekiden on Canton", "sub": "$122K of perpetuals traded in the last 24 hours"}}


def _pub(t: int) -> dict:
    """published.json as the venue publish guard writes it: each head with when it was accepted (30 Nov 2026),
    and the card drawn with it (10 Dec 2026)."""
    return {"venues": {slug: {"t": t, "head": head, "card": {"t": t, "head": head}} for slug, head in HEADS.items()}}


PUB = _pub(WED_T - 300)
CARDS = {"temple": WED_T - 605, "tradecraft": WED_T - 606, "ekiden": WED_T - 607}  # each card's mtime
WEEK = {"slug": "2026-11-08", "t": 7, "range": "2 to 8 Nov 2026", "total_usd": 142_820_580, "change": -0.05344,
        "shares_shown": ["90.0%", "8.2%", "1.1%", "0.7%"],
        "venues": [{"slug": "temple", "name": "Temple"}, {"slug": "cantex", "name": "Cantex"},
                   {"slug": "rocky", "name": "Rocky"}, {"slug": "tradecraft", "name": "Tradecraft"}],
        "left_out": [{"slug": "pool-party", "name": "Pool Party", "why": "no daily figure for 2 Nov"}]}


def _samples(now: int, n: int = 30) -> list[dict]:
    return [{"t": now - 3600 * h, "rows": [
        ["USDCX", "sell", 1000, "cantex", 9.0, "tradecraft" if h % 3 else "temple", 10.0],
        ["USDCX", "buy", 10000, "temple", 30.0, "temple", 20.0]],
        "network_fee": {"rocky": {"basis": "assumed", "point": 1.5, "unit": "cc"}},
        "venues": {"USDCX": ["temple", "tradecraft", "rocky"]}} for h in range(n)]


def test_x_counts_a_link_as_23_and_a_wide_character_as_two():
    assert xpost.x_len("abc") == 3
    assert xpost.x_len("see cantonvenues.com/weekly/2026-11-08/") == 4 + 23
    assert xpost.x_len("−1.2%") == 6  # the minus sign is outside X's single-weight ranges


def test_weekly_post_tags_each_venue_and_says_who_is_left_out():
    post = xpost.weekly(WEEK, MON)
    assert post.text.startswith("Spot volume on Canton venues, 2 to 8 Nov: $142.8M, down 5.3% on the same venues")
    assert "@temple_ny 90.0%, @cantex_io 8.2%, @Rocky_exchange 1.1%, @TradecraftFi 0.7%." in post.text
    assert "Not counted: Pool Party" in post.text
    assert post.photo == "https://cantonvenues.com/weekly/2026-11-08/card.png?v=7"
    assert post.reply.endswith("cantonvenues.com/weekly/2026-11-08/")
    assert "cantonvenues.com" not in post.text  # the link goes in the reply
    assert xpost.weekly({**WEEK, "slug": "2026-11-07"}, MON) is None  # a held card


def test_venue_post_reads_the_card_headline_as_a_sentence():
    post, turn = xpost.venue(PUB, 0, CARDS, CHECKED, WED_T)
    assert post.text == ("Temple (@temple_ny): the largest spot venue on Canton. "
                         "$19.3M traded in the last 24 hours, 92% of Canton DEX spot volume.")
    assert post.photo.endswith(f"/venues/temple/card.png?v={WED_T - 605}")
    post, turn = xpost.venue(PUB, turn, CARDS, CHECKED, WED_T)
    assert post.text == ("Tradecraft (@TradecraftFi): best price on 19 of 32 CC trades at $1K right now. "
                         "Pool fees, price impact and network fees included.")
    post, _ = xpost.venue(PUB, turn, CARDS, CHECKED, WED_T)
    assert post.text == "Ekiden (@ekidenfi) on Canton: $122K of perpetuals traded in the last 24 hours."
    # a price headline without a passing quote check is skipped, as in the channel
    post, _ = xpost.venue(PUB, 1, CARDS, set(), WED_T)
    assert post.text.startswith("Ekiden")


def test_execution_post_tags_the_winners_and_puts_the_method_in_the_reply(monkeypatch):
    monkeypatch.setattr(channel, "EXEC_SINCE", 0)
    post = xpost.execution(_samples(int(WED.timestamp())), CHECKED)
    assert "$1K: @TradecraftFi 67%, @temple_ny 33%" in post.text
    assert "$10K: @temple_ny 100%" in post.text and post.photo is None
    assert post.reply.startswith("The runner-up returned a median 0.10% less at $1K, 0.20% less at $10K.")
    assert "Rocky publishes no network fee, so its fee is assumed at 1.5 CC" in post.reply
    assert xpost.execution([], CHECKED) is None


def test_pegs_post_lists_stablecoins_and_keeps_within_the_limit(monkeypatch):
    now = int(WED.timestamp())
    ts = [now - 300 * i for i in range(7 * 288)][::-1]
    prem = {f"S{i}": [0.001] * len(ts) for i in range(30)}
    prem["S0"] = [-0.012] * len(ts)
    prem["CC"] = [-0.004] * len(ts)
    tokens = [{"key": k, "symbol": f"STABLE{k}", "liquidity_usd": 1_000_000} for k in prem if k != "CC"]
    monkeypatch.setattr(channel, "STABLES", set(prem) - {"CC"})
    post = xpost.pegs({"t": ts, "premium": prem}, tokens, {t["key"]: t["symbol"] for t in tokens} | {"CC": "CC"}, now)
    assert post.text.startswith("Stablecoin prices in Canton pools and order books, last 7 days: the share")
    assert "\n\nSTABLES0 0%, furthest −1.20% for 30 min\nSTABLES1 100%" in post.text  # the slipped one first
    assert xpost.x_len(post.text) <= 280 and xpost.x_len(post.reply) <= 280  # 30 coins trimmed to fit
    assert "CC −0.40% vs global CC markets" in post.reply


def test_build_falls_back_to_a_venue_card_and_moves_the_turn():
    state = {}
    src = {"now": WED, "published": PUB, "card_v": CARDS, "samples": []}
    post = xpost.build("execution", src, state, set())  # no passing quote check: no price post
    assert post.kind == "venue" and state["venue_turn"] == 1  # temple (first in the site's order) used
    mon_cards = {slug: int(MON.timestamp()) - 305 for slug in CARDS}  # the card files of that morning
    post = xpost.build("weekly", {**src, "now": MON, "published": _pub(int(MON.timestamp()) - 300),
                                  "card_v": mon_cards, "weekly": {**WEEK, "slug": "2026-11-01"}}, state, CHECKED)
    assert post.kind == "venue" and post.text.startswith("Tradecraft")
    assert xpost.build("weekly", {**src, "now": MON, "weekly": WEEK}, {}, CHECKED).kind == "weekly"
    assert xpost.build("venue", {"now": WED}, {}, CHECKED) is None  # nothing to post at all


def test_due_once_a_day_every_day_and_messages_say_what_to_do():
    assert xpost.due({}, WED) and not xpost.due({}, WED.replace(hour=8))
    assert not xpost.due({"date": "2026-11-11"}, WED)
    assert set(xpost.SCHEDULE) == set(range(7))
    post, _ = xpost.venue(PUB, 0, CARDS, CHECKED, WED_T)
    msgs = xpost.messages(post, WED)
    assert [p for _, p in msgs] == [post.photo, None, None]
    assert msgs[0][0].startswith("X post for Wed 11 Nov. Save this card")
    assert msgs[1][0] == post.text and msgs[2][0] == post.reply


def test_the_collector_sends_the_draft_to_the_founder_never_to_the_channel(tmp_path, monkeypatch):
    out = tmp_path / "www"
    (out / "venues" / "temple").mkdir(parents=True)
    (out / "venues" / "temple" / "card.png").write_bytes(b"png")
    os.utime(out / "venues" / "temple" / "card.png", (CARDS["temple"], CARDS["temple"]))  # drawn that morning
    (out / "venues" / "published.json").write_text(json.dumps(PUB))
    c = collect.Collector(out)
    asyncio.run(c.http.aclose())
    sent = []

    async def fake(body, photo=None, chat=None, html=True):
        sent.append((body, photo, chat, html))
        return True
    monkeypatch.setattr(c, "_telegram", fake)

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return WED
    monkeypatch.setattr(collect, "datetime", Fixed)
    monkeypatch.delenv("CONTACT_CHAT_ID", raising=False)
    asyncio.run(c._x_morning([]))
    assert sent == [] and not (c.state / "x.json").exists()  # no founder chat: nothing, never the channel
    monkeypatch.setenv("CONTACT_CHAT_ID", "42")
    asyncio.run(c._x_morning([]))
    assert [(chat, html) for _, _, chat, html in sent] == [("42", False)] * 3
    assert sent[1][0].startswith("Temple (@temple_ny)")
    asyncio.run(c._x_morning([]))  # once a day
    assert len(sent) == 3
    assert json.loads((c.state / "x.json").read_text())["posts"][-1]["sent"] == "venue"


def test_execution_post_puts_a_new_venue_under_the_rows_and_keeps_the_fee_note(monkeypatch):
    monkeypatch.setattr(channel, "EXEC_SINCE", 0)
    now = int(WED.timestamp())
    samples = []
    for h in range(168):
        new = h >= 130
        samples.append({"t": now - 3600 * (167 - h),
                        "venues": {"USDCX": ["temple", "tradecraft"] + (["kora"] if new else [])},
                        "rows": [["USDCX", "buy", 1000, "temple", 5.0, "kora" if new and h % 2 else "temple", 5.0],
                                 ["USDCX", "buy", 10000, "temple", 50.0, "kora" if h == 160 else "temple", 50.0]]})
    post = xpost.execution(samples, {"temple", "tradecraft", "kora"})
    assert re.search(r"Kora( \(@Kora_Protocol\))? under 1%|@Kora_Protocol under 1%", post.text) and not re.search(r"(?<![0-9])0%", post.text)
    assert post.text.endswith(" since " + datetime.fromtimestamp(now - 3600 * 37, UTC).strftime("%-d %b")
                              + ": $1K 50%, $10K 3%")
    assert xpost.x_len(post.text) <= 280 and xpost.x_len(post.reply) <= 280


def test_a_left_out_venue_big_enough_to_move_the_shares_is_named_with_what_it_did():
    """14-20 Dec 2026: Kora, $19.9M on six days, was "not counted" by name only while Temple read 90%."""
    w = dict(WEEK)
    w["left_out"] = [{"slug": "kora", "name": "Kora", "why": "no daily figure for 2 Nov", "known_days": 6,
                      "known_usd": 0.2 * w["total_usd"]},
                     {"slug": "edel", "name": "Edel", "why": "no daily figure for 2 Nov", "known_days": 5,
                      "known_usd": 0.01 * w["total_usd"]}]
    text = xpost.weekly(w, MON).text
    line = next(x for x in text.splitlines() if x.startswith("Not counted"))
    assert "Kora (" in line and " on 6 of 7 days)" in line and "Edel (" not in line and "Edel" in line


# 31 Dec 2026: five venues not counted made the text 283 characters, and there was no draft at all
JAN4 = datetime(2027, 1, 4, 9, 5, tzinfo=UTC)
FIVE = ["Rocky", "OneSwap", "Pool Party", "Supanova", "Cardiv"]
EIGHT = [f"Exchange number {n} of Canton" for n in ("one", "two", "three", "four", "five", "six", "seven", "eight")]


def _january(names: list[str], known: float = 0.0) -> dict:
    """The card of 4 January 2027 with these venues not counted, each with ``known`` dollars on 6 of 7 days."""
    shown = [("temple", "Temple", "57.8%"), ("kora", "Kora", "32.7%"), ("edel", "Edel", "4.3%"), ("cantex", "Cantex", "3.1%"),
             ("tradecraft", "Tradecraft", "2.1%")]
    return {"slug": "2027-01-03", "t": 9, "range": "28 Dec 2026 to 3 Jan 2027", "total_usd": 209_700_000, "change": 0.039,
            "venues": [{"slug": s, "name": n} for s, n, _ in shown], "shares_shown": [x for *_, x in shown],
            "left_out": [{"slug": n.lower(), "name": n, "known_usd": known, "known_days": 6 if known else 0} for n in names]}


JAN_TOP = ("Spot volume on Canton venues, 28 Dec 2026 to 3 Jan: $209.7M, up 3.9% on the same venues the week before.\n\n"
           "@temple_ny 57.8%, @Kora_Protocol 32.7%, @edeldotfinance 4.3%, @cantex_io 3.1%.\n\n")


def test_five_names_too_many_become_a_count_and_the_draft_is_still_made():
    text = xpost.weekly(_january(FIVE), JAN4).text
    assert text == JAN_TOP + "Not counted: 5 venues without a full week of daily figures."
    named = JAN_TOP + f"Not counted: {', '.join(FIVE)}, without a full week of daily figures."
    assert xpost.x_len(named) > 280 >= xpost.x_len(text)


def test_eight_long_names_become_a_count():
    post = xpost.weekly(_january(EIGHT, known=20e6), JAN4)
    assert post.text == JAN_TOP + "Not counted: 8 venues without a full week of daily figures." and xpost.x_len(post.text) <= 280


def test_the_amounts_go_before_the_names_do():
    text = xpost.weekly(_january(["Rocky", "OneSwap"], known=20e6), JAN4).text  # each a tenth of the week
    assert text == JAN_TOP + "Not counted: Rocky, OneSwap, without a full week of daily figures."


def test_a_draft_that_fits_reads_as_it_always_did():
    assert xpost.weekly(_january(["Rocky", "Cardiv"]), JAN4).text == (
        JAN_TOP + "Not counted: Rocky, Cardiv, without a full week of daily figures.")
    assert xpost.weekly(_january(["Rocky"], known=20e6), JAN4).text == (
        JAN_TOP + "Not counted: Rocky ($20.0M on 6 of 7 days), without a full week of daily figures.")
    assert xpost.weekly(_january([]), JAN4).text == JAN_TOP.strip()
    assert xpost.weekly(WEEK, MON).text == (
        "Spot volume on Canton venues, 2 to 8 Nov: $142.8M, down 5.3% on the same venues the week before.\n\n"
        "@temple_ny 90.0%, @cantex_io 8.2%, @Rocky_exchange 1.1%, @TradecraftFi 0.7%.\n\n"
        "Not counted: Pool Party, without a full week of daily figures.")
    assert xpost.counted_out(1) == "Not counted: 1 venue"


def test_the_total_and_the_shares_are_never_cut_for_room():
    w = _january(FIVE)
    for v in w["venues"]:  # four names no draft has room for
        v.update(slug="", name=v["name"] * 12)
    assert xpost.weekly(w, JAN4) is None
