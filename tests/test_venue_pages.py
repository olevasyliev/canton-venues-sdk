"""Offline tests for the Canton Venues per-venue pages and share cards."""

from __future__ import annotations

import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import html

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "canton_venues"))

import venue_pages as vp

T = 1791380618  # 2026-10-07 13:43 UTC


def _venue(i, name, kind, vol, status="priced"):
    return {"id": i, "name": name, "kind": kind, "note": f"{name} note.", "status": status, "volume_24h_usd": vol}


def _row(side, size, out, best):
    return {"side": side, "size_usd": size, "out": out, "best": best, "edge_bps": 10.0}


def data():
    venues = [
        _venue("temple", "Temple", "Spot order book", 34_000_000),
        _venue("cantex", "Cantex", "Spot AMM", 4_000_000),
        _venue("tradecraft", "Tradecraft", "Spot AMM", 200_000),
        _venue("rocky", "Rocky", "Spot order book", 2_800_000),
        _venue("rocky_perp", "Rocky perps", "Perpetuals", 4_600_000),
        _venue("ekiden", "Ekiden", "Perpetuals", 280_000),
        _venue("poolparty", "Pool Party", "Spot AMM", 2_600),
        _venue("oneswap", "OneSwap", "Spot AMM", None),
        _venue("silvana", "Silvana", "Private order book", None, status="closed"),
    ]
    small, big = {"cantex": 1.01, "tradecraft": 1.0}, {"cantex": 1.0, "tradecraft": 1.1}
    pairs = [
        {"key": "USDCX", "kind": "cc", "symbol": "USDCx", "venues": ["cantex", "tradecraft"], "rows": [
            _row("sell", 100, dict(small), "cantex"), _row("buy", 100, dict(small), "cantex"),
            _row("sell", 50_000, dict(big), "tradecraft"), _row("buy", 50_000, dict(big), "tradecraft")]},
        {"key": "CBTC:USD", "kind": "usd", "token": "CBTC", "symbol": "CBTC",
         "venues": ["cantex", "temple", "rocky"], "rows": [
             _row("buy", 10_000, {"cantex": 1, "temple": 2, "rocky": 1.5}, "temple"),
             _row("sell", 10_000, {"cantex": 1, "temple": 2, "rocky": 1.5}, "temple"),
             _row("buy", 50_000, {"cantex": 1, "temple": 2, "rocky": None}, "temple"),
             _row("sell", 50_000, {"cantex": 1, "temple": 2, "rocky": None}, "temple")]},
    ]
    tokens = [
        {"symbol": "USDCx", "key": "USDCX", "venues": {
            "cantex": {"price_usd": 1.0, "liquidity_usd": 400_000, "depth_1pct_usd": 2_000},
            "tradecraft": {"price_usd": 1.0, "liquidity_usd": 1_200_000, "depth_1pct_usd": 3_000},
            "oneswap": {"price_usd": 0.99, "liquidity_usd": 36_000, "depth_1pct_usd": 180},
            "poolparty": {"price_usd": 1.0, "liquidity_usd": 12_000, "depth_1pct_usd": 60}}},
        {"symbol": "CBTC", "key": "CBTC", "venues": {
            "temple": {"price_usd": 83_000, "liquidity_usd": 490_000, "depth_1pct_usd": 490_000,
                       "market": "CBTC/USDCx", "spread_bps": 0.1},
            "rocky": {"price_usd": 83_000, "liquidity_usd": 36_000_000, "depth_1pct_usd": 36_000_000,
                      "market": "CBTC-USDCX", "spread_bps": 0.0}}},
    ]
    pool = lambda v, tvl: {"venue": v, "pair": "CC/USDCx", "tvl_usd": tvl, "volume_24h_usd": 1000.0,
                           "fee": 0.003, "fee_apr": 0.01}
    lp = [pool("tradecraft", 1_200_000), pool("cantex", 400_000), pool("oneswap", 36_000),
          pool("poolparty", 12_000)]
    perp = lambda v, base, vol, oi: {"venue": v, "symbol": base, "base": base, "quote": "USDCx",
                                     "last": 1.0, "mark": None, "index": None, "basis": -0.001,
                                     "funding_rate": None, "open_interest_usd": oi, "turnover_24h_usd": vol,
                                     "spread_bps": 1.0}
    perps = [perp("rocky_perp", "BTC", 4_000_000, None), perp("rocky_perp", "ETH", 600_000, None),
             perp("ekiden", "BTC", 200_000, 40_000), perp("ekiden", "ETH", 60_000, 10_000),
             perp("ekiden", "CC", 20_000, 2_000)]
    # DefiLlama's Canton DEX list as summary.json carries it: it confirms the "on Canton" spot rankings
    llama = [{"name": "Temple", "volume_24h": 34_500_000}, {"name": "Cantex", "volume_24h": 4_500_000},
             {"name": "Rocky Exchange Spot", "volume_24h": 2_600_000}, {"name": "Pool Party", "volume_24h": 2_900}]
    return {"venues": {"t": T, "venues": venues, "spot_volume_24h_usd": 41_002_600},
            "tokens": {"t": T, "tokens": tokens}, "execution": {"t": T, "pairs": pairs},
            "lp": {"t": T, "pools": lp}, "perps": {"t": T, "markets": perps},
            "summary": {"cc_usd": 0.12, "ecosystem": {"venues": llama}}}


def test_every_live_venue_gets_a_page_and_closed_ones_do_not():
    f = vp.facts(data())
    assert set(f) == {"temple", "cantex", "tradecraft", "rocky", "ekiden", "oneswap", "pool-party"}
    # Rocky's spot and perp rows are one venue with both kinds
    assert f["rocky"]["kind"] == "Spot order book + Perpetuals"
    assert f["rocky"]["perp_volume"] == 4_600_000


def test_headline_is_the_venues_best_fact():
    f = vp.facts(data())
    h = {s: vp.headline(x) for s, x in f.items()}
    assert h["temple"]["rule"] == "spot_volume" and "$34M" in h["temple"]["sub"]
    assert h["temple"]["title"] == "The largest spot venue on Canton" and h["temple"]["scope"] == "canton"
    assert h["temple"]["next"] == "Cantex"  # runner-up by spot volume
    assert h["cantex"]["rule"] == "kind_volume" and h["cantex"]["title"] == "The largest AMM on Canton by volume"
    assert h["rocky"]["rule"] == "perp_volume"
    # derivatives coverage is not confirmed by any outside list: stated plainly, the scope in one line under it
    assert h["rocky"]["title"] == "The largest perps venue" and h["rocky"]["scope"] == "read"
    assert vp.head_scope(f["rocky"], h["rocky"]) == "Based on the 7 Canton venues with public market data."
    assert vp.head_scope(f["temple"], h["temple"]) == ""  # confirmed chain-wide: no scope line
    # Tradecraft wins both $50K CC-pair quotes, but its first lead is its pool liquidity, now on its card;
    # the runner-up is kept in code for the margin rule
    tc = f["tradecraft"]["leads"][0]
    assert tc["rule"] == "tvl" and tc["next"] == "Cantex"
    assert h["tradecraft"]["rule"] == "tvl"
    assert h["ekiden"]["rule"] == "perp_markets" and "3 markets trading: BTC, ETH, CC" in h["ekiden"]["sub"]
    # leads nothing: a plain count, never a superlative, and no #1 on its page
    assert h["oneswap"]["rule"] == "pools" and "most" not in h["oneswap"]["title"].lower()
    assert "#1" not in vp.lead_html(f["oneswap"], h["oneswap"])
    assert '<b class="up">#1</b> Largest spot venue on Canton' in vp.lead_html(f["temple"], h["temple"])


def test_no_headline_or_card_tile_ranks_venues_on_price_across_sizes():
    d = data()
    for v in d["venues"]["venues"]:  # nobody leads a volume, pool or count ranking any more
        v["volume_24h_usd"] = None
    d["lp"]["pools"], d["perps"]["markets"], d["tokens"]["tokens"] = [], [], []
    for f in vp.facts(d).values():
        h = vp.headline(f)
        assert "best execution" not in h["title"].lower() and " from $" not in h["title"]
        assert not any(p["k"].startswith("Best price") for p in vp.stats(f))
    # a single quote won clearly is still a fact, named by direction and size, once the leader's own
    # network fee is known (Tradecraft's: $0.10-1.40, its fee page and its swap size)
    lead = vp.facts(d)["tradecraft"]["leads"][0]
    assert lead["rule"] == "best_quote" and lead["title"] == "Best price to buy USDCx with CC at $50K"


def test_a_thin_pool_is_not_a_competitor():
    d = data()
    rows = d["execution"]["pairs"][0]["rows"]
    for r in rows:  # Pool Party joins the CC/USDCx quotes and wins the $100 ones
        r["out"]["poolparty"] = 2.0
    rows[0]["best"] = rows[1]["best"] = "poolparty"
    usdcx = d["tokens"]["tokens"][0]["venues"]
    usdcx["poolparty"]["liquidity_usd"] = vp.MIN_LIQUIDITY_USD + 1
    assert vp.facts(d)["pool-party"]["exec"]["cc:100"] == {"won": 2, "of": 2}
    usdcx["poolparty"]["liquidity_usd"] = vp.MIN_LIQUIDITY_USD - 1
    f = vp.facts(d)
    assert "cc:100" not in f["pool-party"]["exec"]  # neither wins nor is counted
    assert f["cantex"]["exec"]["cc:100"] == {"won": 2, "of": 2}  # the win goes to the best real pool
    # a quote whose only alternative is thin counts for nobody
    usdcx["tradecraft"]["liquidity_usd"] = 500
    f = vp.facts(d)
    assert "cc:100" not in f["cantex"]["exec"] and "cc:100" not in f["tradecraft"]["exec"]


def test_a_tie_never_leads():
    d = data()
    lp = d["lp"]["pools"]
    lp[1]["tvl_usd"] = lp[0]["tvl_usd"]  # Cantex and Tradecraft level on pool liquidity
    assert all(x["rule"] != "tvl" for x in vp.facts(d)["tradecraft"]["leads"])


def test_method_lines_never_repeat():
    lines = vp.method_lines(["Order books from Temple's API (account key); settled volume per market. Taker fee 1 bp.",
                             "Taker fee 1 bp is Temple's published rate."])
    assert lines == ["Order books from Temple's API (account key).", "Settled volume per market.",
                     "Taker fee 1 bp is Temple's published rate."]
    for f in vp.facts(data()).values():
        assert len(f["method"]) == len(set(f["method"]))
    assert vp.method_lines(["MainNet tickers.", "MainNet tickers."]) == ["MainNet tickers."]


def test_card_ranks_only_the_top_half_and_never_of_two():
    panels = {p["k"]: p for p in vp.stats(vp.facts(data())["ekiden"])}
    # #2 of 2 is not shown, and no method on the tile (it is on the page)
    assert panels["Perps volume, 24h"]["n"] == ""
    # #1 of 2 shows as #1 alone
    assert {p["k"]: p for p in vp.stats(vp.facts(data())["rocky"])}["Perps volume, 24h"]["n"] == "#1"
    panels = {p["k"]: p for p in vp.stats(vp.facts(data())["temple"])}
    assert panels["Spot volume, 24h"]["n"] == "#1 of 5"
    assert vp.ordinal_rank(3, 5) == "#3 of 5" and vp.ordinal_rank(4, 5) == "" and vp.ordinal_rank(2, 2) == ""
    assert vp.page_rank(5, 5) == "#5 of 5" and vp.page_rank(1, 2) == "#1" and vp.page_rank(2, 2) == ""


class _Meta(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta, self.links, self.title = {}, [], None
        self._t = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            self.meta[a.get("property") or a.get("name")] = a.get("content")
        elif tag == "a":
            self.links.append(a.get("href"))
        self._t = tag == "title"

    def handle_data(self, data):
        if self._t and self.title is None:
            self.title = data


def test_page_carries_its_own_social_card_and_share_link(tmp_path):
    pytest.importorskip("PIL")
    vp.build(tmp_path, data(), T)
    page = (tmp_path / "venues" / "temple" / "index.html").read_text()
    p = _Meta()
    p.feed(page)
    assert p.title.startswith("Temple on Canton")
    assert p.meta["twitter:card"] == "summary_large_image"
    assert p.meta["og:url"] == "https://cantonvenues.com/venues/temple/"
    img = urlparse(p.meta["og:image"])
    assert img.path == "/venues/temple/card.png" and p.meta["twitter:image"] == p.meta["og:image"]
    assert (p.meta["og:image:width"], p.meta["og:image:height"]) == ("1200", "630")
    intent = next(h for h in p.links if h.startswith("https://x.com/intent/post"))
    q = parse_qs(urlparse(intent).query)
    assert q["text"][0].startswith("Where Temple (@temple_ny) leads on Canton Venues: the largest spot venue")
    assert "Largest spot venue on Canton" in page and "Next:" not in page and q["url"] == ["https://cantonvenues.com/venues/temple/"]
    # a plain card (no lead) tags the venue too, and the page links its X account
    one = (tmp_path / "venues" / "oneswap" / "index.html").read_text()
    oq = parse_qs(urlparse(next(h for h in _links(one) if "intent/post" in h)).query)
    assert oq["text"][0].startswith("OneSwap (@Oneswapcc) on Canton Venues")
    assert "https://x.com/Oneswapcc" in _links(one)
    assert 'href="temple/"' in (tmp_path / "venues" / "index.html").read_text()


def _links(page):
    p = _Meta()
    p.feed(page)
    return p.links


def test_cards_are_1200_by_630_and_kept_between_redraws(tmp_path):
    Image = pytest.importorskip("PIL.Image")
    vp.build(tmp_path, data(), T)
    card = tmp_path / "venues" / "rocky" / "card.png"
    with Image.open(card) as im:
        assert im.size == (1200, 630) and im.format == "PNG"
    before = card.stat().st_mtime_ns
    vp.build(tmp_path, data(), T + 300, cards=False)
    assert card.stat().st_mtime_ns == before
    assert f"card.png?v={int(card.stat().st_mtime)}" in (card.parent / "index.html").read_text()


def test_an_unreachable_venue_keeps_its_last_page(tmp_path):
    pytest.importorskip("PIL")
    vp.build(tmp_path, data(), T)
    d = data()
    next(v for v in d["venues"]["venues"] if v["id"] == "ekiden")["status"] = "down"
    heads = vp.build(tmp_path, d, T + 300, cards=False)
    assert "ekiden" not in heads and (tmp_path / "venues" / "ekiden" / "index.html").exists()


def test_card_colours_are_the_dashboards_own():
    css = (Path(vp.HERE) / "site" / "index.html").read_text()
    for theme, block in (("light", css.split(':root[data-theme="dark"]')[0]),
                         ("dark", css.split(':root[data-theme="dark"]')[1].split("}")[0])):
        for key, var in (("bg", "--bg"), ("bg2", "--bg-2"), ("line", "--line"), ("line2", "--line-2"),
                         ("text", "--text"), ("text2", "--text-2"), ("accent", "--accent")):
            assert f"{var}: {vp.THEMES[theme][key]};" in block, (theme, var)
    assert f"--up: {vp.UP};" in css and f"--down: {vp.DOWN};" in css


def test_a_long_headline_splits_into_two_even_lines():
    ImageDraw = pytest.importorskip("PIL.ImageDraw")
    Image = pytest.importorskip("PIL.Image")
    d = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    font = vp._font("Bold", 58)
    title = "Best price to sell HANDL for CC at $10K"
    lines = vp._balanced(d, title, font, 1088)
    assert lines and " ".join(lines) == title and len(lines) == 2
    widths = [d.textlength(x, font=font) for x in lines]
    assert max(widths) <= 1088 and min(widths) > 0.6 * max(widths)  # no orphaned last word
    assert vp._balanced(d, "word " * 80, font, 1088) is None


# === venue-style cards and outward text ======================================

import venue_style as vs  # noqa: E402

BANNED = ("·", "—", "–")  # middle dot, em dash, en dash: none in anything we publish


class _Text(HTMLParser):
    """A page's visible text plus its title and meta contents; styles and scripts left out."""

    def __init__(self):
        super().__init__()
        self.parts, self._skip = [], False

    def handle_starttag(self, tag, attrs):
        self._skip = tag in ("style", "script")
        a = dict(attrs)
        if tag == "meta" and a.get("content"):
            self.parts.append(a["content"])
        if tag == "img" and a.get("alt"):
            self.parts.append(a["alt"])

    def handle_endtag(self, tag):
        self._skip = False

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def test_no_middle_dot_or_dash_in_cards_pages_or_share_text(tmp_path):
    pytest.importorskip("PIL")
    d = data()
    next(v for v in d["venues"]["venues"] if v["id"] == "temple")["markets_24h"] = [
        "CBTC/USDCx", "CC/USDCx", "eXAU/USDCx"]
    vp.build(tmp_path, d, T)
    for s, f in vp.facts(d).items():
        head = vp.headline(f)
        card = [head["title"], head["sub"], f"{f['name']} / {f['kind']}", vs.strip_line(), vs.footer_note(f, head),
                vp.stamp(T)] + [x for p in vp.stats(f) for x in (p["k"], p["v"], p["n"])]
        page = _Text()
        page.feed((tmp_path / "venues" / s / "index.html").read_text())
        for text in card + page.parts + [vp.share_text(f, head)]:
            assert not any(b in text for b in BANNED), (s, text)
    index = _Text()
    index.feed((tmp_path / "venues" / "index.html").read_text())
    assert not any(b in x for x in index.parts for b in BANNED)
    assert vs.strip_line() == "Live Canton DEX data from cantonvenues.com"


def test_token_tile_names_the_tokens_and_a_listing_venue_its_own_markets():
    d = data()
    f = vp.facts(d)
    tile = vp.token_tile(f["cantex"])
    assert tile["k"] == "Tokens" and tile["names"] == ["USDCx"] and "USDCx" in tile["v"]
    # the venue publishes its own market list: the tile is that list, in plain words, nothing "excluded"
    temple = next(v for v in d["venues"]["venues"] if v["id"] == "temple")
    temple["markets_24h"] = ["CBTC/USDCx", "CC/USDCx", "eXAU/USDCx"]
    temple["markets_24h_usd"] = {"CBTC/USDCx": 17_100_000.0, "CC/USDCx": 2_400_000.0, "eXAU/USDCx": 8_800_000.0}
    f = vp.facts(d)
    tiles = {p["k"]: p for p in vp.stats(f["temple"])}
    assert tiles["Markets"]["names"] == ["CBTC", "CC", "eXAU"] and tiles["Markets"]["n"] == "3 traded in the last 24h"
    # in place of the keyed book's depth: its share and its largest market, computed
    assert tiles["Largest market"]["v"] == "$17.1M" and tiles["Largest market"]["n"] == "CBTC/USDCx, 24h"
    assert tiles["Share of spot volume"]["n"] == "of the spot volume Canton DEXes report"
    assert not any("excluded" in p["n"] or "we price" in p["k"].lower() for p in vp.stats(f["temple"]))
    assert any("we price 1 of them as tokens (CBTC)" in m for m in f["temple"]["method"])
    # many names: four at most, then a count of the rest
    assert vp.names_text(["A", "B", "C", "D", "E", "F"]) == "A, B, C, D +2"
    assert vp.names_text(["A", "B", "C"]) == "A, B, C"


def test_a_long_name_list_drops_names_before_it_shrinks_past_the_floor():
    ImageDraw = pytest.importorskip("PIL.ImageDraw")
    Image = pytest.importorskip("PIL.Image")
    d = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    p = {"k": "Tokens priced", "names": ["USDC.B", "USDCx", "EDELx", "eXAU", "CBTC", "HECTO"]}
    text, font = vp.fit_value(d, p, lambda z: vp._font("Bold", z), 440, 84, 44)
    assert d.textlength(text, font=font) <= 440 and font.size >= 44
    assert text.startswith("USDC.B") and text.endswith(f"+{6 - len(text.split(', '))}")


def test_perp_tile_agrees_with_the_headline():
    d = data()
    d["perps"]["markets"].append(dict(d["perps"]["markets"][-1], base="XAU", symbol="XAU", turnover_24h_usd=1.0))
    f = vp.facts(d)["ekiden"]
    head = vp.headline(f)
    tile = vp.perp_tile(f)
    assert head["sub"].startswith("3 markets trading")
    assert tile["names"] == ["BTC", "ETH", "CC"] and tile["n"] == "3 trading, 4 listed"
    assert vp.perp_tile(vp.facts(data())["rocky"])["n"] == "2 listed, all trading"


def test_style_table_covers_every_venue_with_open_fonts(tmp_path):
    Image = pytest.importorskip("PIL.Image")
    assert set(vs.STYLES) == {v["slug"] for v in vp.VENUES}
    keys = {"source", "bg", "ink", "muted", "accent", "rule", "tile", "tile_edge", "tile_label", "tile_ink",
            "tile_note", "up", "head", "label", "num", "body", "head_case", "label_case", "track", "radius",
            "border"}
    licences = {p.name.split("-")[0] for p in vp.FONTS.glob("*OFL.txt")} | {"Inter"}  # Inter's is OFL.txt
    for slug, s in vs.STYLES.items():
        assert keys <= set(s), (slug, keys - set(s))
        assert s["source"].startswith("https://"), slug
        for face in {s["head"], s["label"], s["num"], s["body"], s.get("names", s["num"])}:
            assert (vp.FONTS / f"{face}.ttf").exists(), face
            assert face.split("-")[0] in licences, face
    # every venue renders in its own style, 1200x630; our two footer lines sit on the card's own
    # background, not on a white strip
    f = vp.facts(data())
    for slug, x in f.items():
        out = tmp_path / f"{slug}.png"
        vs.render(x, vp.headline(x), T, out)
        with Image.open(out) as im:
            assert im.size == (1200, 630)
            s = vs.STYLES[slug]
            px, want = im.convert("RGB").getpixel((1190, 620)), vp._hex(s.get("bg2", s["bg"]))
            assert max(abs(x - y) for x, y in zip(px, want)) <= 3, slug  # a gradient lands within a step


def test_our_own_look_stays_available(tmp_path):
    Image = pytest.importorskip("PIL.Image")
    vp.build(tmp_path, data(), T, look="ours")
    with Image.open(tmp_path / "venues" / "temple" / "card.png") as im:
        assert im.convert("RGB").getpixel((5, 300)) == vp._hex(vp.THEMES["light"]["bg"])


# === the verifier's fixes (2026-10-07) ======================================

def test_an_unpriced_cc_pool_still_counts_from_its_cc_side():
    d = data()
    # Pool Party's fifth pool pairs CC with a token no venue names: 2x its CC reserve, never dropped
    d["lp"]["unpriced_pools"] = [{"venue": "poolparty", "pair": "CC/481871d4", "tvl_usd": 54_000.0,
                                  "reason": "token not named by any venue we price"}]
    f = vp.facts(d)["pool-party"]
    assert f["tvl"] == 66_000 and f["pool_n"] == 2 and f["pool_priced"] == 1
    assert vp.headline({**f, "leads": [], "spot_volume": None})["sub"] == "$66K in pool reserves across 2 CC pools"
    assert vp.pools_text(f) == "2 CC pools"  # no "1 priced": every pool counts from its CC side
    tiles = {p["k"]: p for p in vp.stats(f)}
    assert tiles["In pools"]["v"] == "$66K" and tiles["In pools"]["n"] == "2 CC pools"
    assert tiles["Largest pool"]["n"] == "CC and an unnamed token"  # the unnamed pool is the largest
    assert any("counted from the CC side" in m for m in f["method"])
    # the same rule for every AMM: an unpriced pool on Cantex counts in its total and its pool count
    d["lp"]["unpriced_pools"].append({"venue": "cantex", "pair": "CC/USDCx", "tvl_usd": 5_000.0,
                                      "reason": "a second pool for the same token"})
    assert vp.facts(d)["cantex"]["tvl"] == 405_000


def test_volume_is_labelled_as_the_venue_reports_it_only_when_it_reports_dollars():
    f = vp.facts(data())
    assert vp.volume_note("temple", 0.12) == "as the venue reports it"
    assert vp.volume_note("tradecraft", 0.12) == "as the venue reports it"
    assert vp.volume_note("tradecraft", 0.12, "V4 pools only") == "as the venue reports it, V4 pools only"
    assert vp.volume_note("poolparty", 0.1177) == "CC side at $0.1177 per CC"
    assert vp.volume_note("cantex", 0.1177) == "CC volume at $0.1177 per CC"
    assert vp.volume_note("rocky", 0.12) == "quote-token turnover"
    pp = {p["k"]: p for p in vp.stats(f["pool-party"])}
    # the tile carries no method ("CC side at $0.12 per CC"): bottom of the ranking, under 1% share
    assert pp["Spot volume, 24h"]["n"] == ""
    cx = {p["k"]: p for p in vp.stats(f["cantex"])}
    assert cx["Spot volume, 24h"]["n"] == "#2 of 5"
    head = vp.headline(f["pool-party"])
    assert vp.card_notes(f["pool-party"], head) == "Independent data, not affiliated with Pool Party."
    method = vp.card_method(f["pool-party"], head)
    assert "24h volume: the CC side of each CC pool, converted at $0.1200 per CC." in method
    assert not any("as Pool Party reports it" in x for x in method)


def test_a_lead_needs_a_clear_margin_over_the_runner_up():
    d = data()
    lp = d["lp"]["pools"]
    lp[1]["tvl_usd"] = lp[0]["tvl_usd"] / 1.05  # Tradecraft only 5% ahead of Cantex on pool liquidity
    f = vp.facts(d)["tradecraft"]
    assert all(x["rule"] != "tvl" for x in f["leads"])
    assert {"rule": "tvl", "next": "Cantex"} == {k: f["near"][0][k] for k in ("rule", "next")}
    # it falls to the next category the rule finds: its USDCx pool, 50% deeper than Cantex's
    assert f["leads"][0]["rule"] == "token_depth" and f["leads"][0]["margin"] == pytest.approx(0.5)
    lp[1]["tvl_usd"] = lp[0]["tvl_usd"] / (1 + vp.LEAD_MARGIN)  # exactly at the margin: a lead
    assert vp.facts(d)["tradecraft"]["leads"][0]["rule"] == "tvl"
    assert vp._lead({"a": 109, "b": 100}, "a") is None and vp._lead({"a": 111, "b": 100}, "a")[0] == "b"


def test_a_best_price_lead_must_survive_known_network_fees():
    d = data()
    d["execution"]["pairs"].append({"key": "HANDL", "kind": "cc", "symbol": "HANDL", "venues": ["cantex", "oneswap"],
                                    "rows": [_row("sell", 1000, {"oneswap": 1.0071, "cantex": 1.0}, "oneswap")]})
    d["tokens"]["tokens"].append({"symbol": "HANDL", "key": "HANDL", "venues": {
        "cantex": {"liquidity_usd": 50_000}, "oneswap": {"liquidity_usd": 100_000}}})
    lead = next(x for x in vp.facts(d)["oneswap"]["leads"] if x["rule"] == "best_quote")
    assert lead["title"] == "Best price to buy HANDL with CC at $1K"
    assert lead["sub"].endswith("pool fees, price impact and network fees included")
    # 71 bp quoted; OneSwap charged its $2 network fee (20 bp at $1K), Cantex 0.86 CC at $0.12 (1 bp)
    assert lead["margin"] * 10_000 == pytest.approx(71 - 20 + 1, abs=1)
    # 25 bp quoted is gone once OneSwap's fee is paid: not a lead
    d["execution"]["pairs"][-1]["rows"][0]["out"]["oneswap"] = 1.0025
    assert not any(x["rule"] == "best_quote" for x in vp.facts(d)["oneswap"]["leads"])
    # a venue whose fee we do not know never wins on the fee we know for the other: 5 bp quoted is not 10
    d["execution"]["pairs"][-1]["rows"][0]["out"] = {"poolparty": 1.0005, "cantex": 1.0}
    d["tokens"]["tokens"][-1]["venues"]["poolparty"] = {"liquidity_usd": 50_000}
    assert not any(x["rule"] == "best_quote" for x in vp.facts(d)["pool-party"]["leads"])


def test_on_canton_only_where_an_outside_list_confirms_it():
    assert vp.CATEGORIES["spot_volume"]["source"] == vp.LLAMA_DEXS
    assert all(c["scope"] == "read" for r, c in vp.CATEGORIES.items() if r not in ("spot_volume", "kind_volume"))
    d = data()
    d["summary"]["ecosystem"]["venues"] = []  # no outside list: nothing is claimed for the whole chain
    h = {s: vp.headline(x) for s, x in vp.facts(d).items()}
    assert h["temple"]["title"] == "The largest spot venue" and h["temple"]["scope"] == "read"
    assert h["cantex"]["title"] == "The largest AMM by volume"
    assert vp.head_scope(vp.facts(d)["temple"], h["temple"]).startswith("Based on the 7 Canton venues")
    # DefiLlama lists a bigger spot venue than ours: Temple's lead stays scoped to what we read
    d["summary"]["ecosystem"]["venues"] = [{"name": "Temple", "volume_24h": 1}, {"name": "Elsewhere", "volume_24h": 9}]
    assert vp.headline(vp.facts(d)["temple"])["scope"] == "read"
    # a larger entry we cannot place by kind also blocks "the largest AMM on Canton"
    d["summary"]["ecosystem"]["venues"] = [{"name": "Cantex", "volume_24h": 4}, {"name": "Elsewhere", "volume_24h": 9}]
    assert vp.headline(vp.facts(d)["cantex"])["scope"] == "read"
    for x in vp.facts(data()).values():
        for lead in x["leads"]:
            assert ("on Canton" in lead["title"]) == (lead["scope"] == "canton"), lead["title"]


def test_a_keyed_book_never_appears_on_the_card():
    d = data()
    f = vp.facts(d)["temple"]
    tiles = {p["k"]: p for p in vp.stats(f)}
    assert "Book depth within 1%" not in tiles and tiles["Share of spot volume"]["v"] == "83%"
    assert not any(x["rule"] == "token_depth" for x in f["leads"])
    # Rocky's book is public: its depth tile stays, labelled as book depth, and names the pair
    rocky = {p["k"]: p for p in vp.stats(vp.facts(d)["rocky"])}
    assert rocky["Book depth within 1%"]["n"] == "CBTC/USDCx"


def test_one_money_style_and_tokens_lead_with_non_stablecoins():
    assert [vp.short_money(x) for x in (60_100, 2_636, 84_000, 1_200_000, 490_000, 512, 2.65, 999_960)] == [
        "$60.1K", "$2.6K", "$84K", "$1.2M", "$490K", "$512", "$2.65", "$1M"]
    assert vp.money(34_115_904) == vp.short_money(34_115_904) == "$34.1M"
    f = {"name": "X", "tokens": [{"symbol": s, "key": k, "liquidity_usd": 5_000} for s, k in (
        ("USDC.B", "USDC.B"), ("USDCx", "USDCX"), ("EDELx", "EDELX"), ("eXAU", "EXAU"))]}
    assert vp.token_tile(f)["names"] == ["EDELx", "eXAU", "USDC.B", "USDCx"]


def test_card_footer_is_one_short_line_and_the_method_moves_to_the_page(tmp_path):
    pytest.importorskip("PIL")
    vp.build(tmp_path, data(), T)
    for slug, f in vp.facts(data()).items():
        head = vp.headline(f)
        scope = vp.head_scope(f, head)
        assert vp.card_notes(f, head) == (f"{scope} Independent, not affiliated with {f['name']}." if scope
                                          else f"Independent data, not affiliated with {f['name']}.")
        page = (tmp_path / "venues" / slug / "index.html").read_text()
        for p in vp.stats(f):
            note = vp.metric_note(p["m"], f)
            if not note:  # said once already by the venue's own method line (Rocky's perps volume)
                assert any(x.startswith("Perps volume:") for x in f["method"]), (slug, p["m"])
                continue
            assert note in vp.card_method(f, head) and html.escape(note) in page, (slug, p["m"])


# === second verifier pass (2026-10-07) ======================================

def test_token_count_names_and_footer_apply_the_1k_rule_on_this_venue():
    d = data()
    # HANDL has $500K on Cantex but $300 on Tradecraft: it counts for Cantex only
    d["tokens"]["tokens"].append({"symbol": "HANDL", "key": "HANDL", "venues": {
        "cantex": {"price_usd": 0.1, "liquidity_usd": 500_000, "depth_1pct_usd": 2_500},
        "tradecraft": {"price_usd": 0.1, "liquidity_usd": 300, "depth_1pct_usd": 2}}})
    f = vp.facts(d)
    tc, cx = vp.token_facts(f["tradecraft"]), vp.token_facts(f["cantex"])
    assert (tc["n"], tc["names"], [x["symbol"] for x in tc["thin"]]) == (1, ["USDCx"], ["HANDL"])
    assert (cx["n"], cx["names"]) == (2, ["HANDL", "USDCx"])
    for slug, t in (("tradecraft", tc), ("cantex", cx)):
        tile = vp.token_tile(f[slug])
        assert tile["names"] == t["names"] and tile["n"] == f"{t['n']} with $1K+ liquidity"
        head = vp.headline(f[slug])
        assert (f"Tokens: the {t['n']} with $1K or more of liquidity on {f[slug]['name']} itself."
                in vp.card_method(f[slug], head))
    # an order book is held to its depth within 1% of mid, not its total liquidity
    rows = [{"symbol": "A", "key": "A", "market": "A/USDCx", "liquidity_usd": 9_000, "depth_1pct_usd": 400},
            {"symbol": "B", "key": "B", "market": "B/USDCx", "liquidity_usd": 9_000, "depth_1pct_usd": 4_000},
            {"symbol": "C", "key": "C", "liquidity_usd": None}]
    ok, thin = vp.token_split(rows)
    assert [x["symbol"] for x in ok] == ["B"] and [x["symbol"] for x in thin] == ["A", "C"]


def test_page_lists_thin_tokens_apart_and_counts_only_the_rest(tmp_path):
    pytest.importorskip("PIL")
    d = data()
    d["tokens"]["tokens"].append({"symbol": "HANDL", "key": "HANDL", "venues": {
        "tradecraft": {"price_usd": 0.1, "liquidity_usd": 300, "depth_1pct_usd": 2},
        "cantex": {"price_usd": 0.1, "liquidity_usd": 500_000, "depth_1pct_usd": 2_500}}})
    vp.build(tmp_path, d, T)
    page = (tmp_path / "venues" / "tradecraft" / "index.html").read_text()
    head, _, thin = page.partition("Thin, under $1K of liquidity on Tradecraft")
    assert thin and "HANDL" in thin and "HANDL" not in head.split("<h2>Tokens</h2>")[1]
    assert "The 1 token with $1K or more of liquidity on Tradecraft itself" in page
    assert "Thin, under" not in (tmp_path / "venues" / "cantex" / "index.html").read_text()


def test_best_price_sub_names_what_you_receive():
    row = {"symbol": "HANDL", "kind": "cc", "side": "sell", "edge_bps": 87.0}
    assert vp.best_quote_sub(row) == ("0.87% more HANDL than the next best venue, pool fees, price "
                                      "impact and network fees included")
    # with fee figures on the row, the edge shown is the one after each venue's network fee
    assert vp.best_quote_sub({**row, "edge_after_fee_bps": 42.0}).startswith("0.42% more HANDL ")
    assert vp.best_quote_sub({**row, "side": "buy"}).startswith("0.87% more CC than the next best venue")
    assert vp.best_quote_sub({**row, "kind": "usd", "side": "sell"}).startswith("0.87% more dollars ")
    d = data()
    d["execution"]["pairs"].append({"key": "HANDL", "kind": "cc", "symbol": "HANDL", "venues": ["cantex", "oneswap"],
                                    "rows": [_row("sell", 1000, {"oneswap": 1.0087, "cantex": 1.0}, "oneswap")]})
    d["tokens"]["tokens"].append({"symbol": "HANDL", "key": "HANDL", "venues": {
        "cantex": {"liquidity_usd": 50_000}, "oneswap": {"liquidity_usd": 100_000}}})
    lead = next(x for x in vp.facts(d)["oneswap"]["leads"] if x["rule"] == "best_quote")
    assert lead["sub"].startswith("0.87% more HANDL than the next best venue")


def test_a_venue_can_still_be_set_to_a_plain_card():
    assert all(v.get("lead", True) for v in vp.VENUES)  # every venue shows its lead today
    f = vp.facts(data())["tradecraft"]
    h = vp.headline({**f, "venue": {**f["venue"], "lead": False}})
    assert h["rule"] == "pools" and h["title"] == "Tradecraft on Canton"
    assert "#1" not in vp.lead_html(f, h) and "most" not in vp.share_text(f, h).lower()
    tiles = [p["k"] for p in vp.stats(f)]
    assert not any("1% of mid" in k for k in tiles) and "Largest pool" in tiles


# === third pass: price leads need a known fee and $1K (2026-10-07) ===========

def _edel(d, size, out):
    d["execution"]["pairs"].append({"key": "EDELX", "kind": "cc", "symbol": "EDELx",
                                    "venues": list(out), "rows": [_row("buy", size, out, max(out, key=out.get))]})
    d["tokens"]["tokens"].append({"symbol": "EDELx", "key": "EDELX", "venues": {
        v: {"liquidity_usd": 80_000} for v in out}})
    return vp.facts(d)


def test_a_venue_whose_own_network_fee_is_unknown_never_leads_on_price():
    assert "poolparty" not in vp.NETWORK_FEE
    # Pool Party 2% ahead of Tradecraft at $10K: a clear quote, but Pool Party's fee is unknown
    f = _edel(data(), 10_000, {"poolparty": 1.02, "tradecraft": 1.0})
    assert not any(x["rule"] == "best_quote" for x in f["pool-party"]["leads"])
    assert vp.headline(f["pool-party"])["rule"] == "pools"
    assert vp.headline(f["pool-party"])["title"] == "Pool Party on Canton"
    # OneSwap's documented $1.5-2 counts: charged $2 (2 bp at $10K), the runner-up charged nothing
    f = _edel(data(), 10_000, {"oneswap": 1.02, "tradecraft": 1.0})
    lead = next(x for x in f["oneswap"]["leads"] if x["rule"] == "best_quote")
    assert lead["margin"] * 10_000 == pytest.approx(200 - 2, abs=1)
    # an edge the top of the leader's fee range wipes out is not a lead: 25 bp at $1K vs $2 (20 bp)
    # leaves 5 bp, under the 10 bp bar
    f = _edel(data(), 1_000, {"oneswap": 1.0025, "tradecraft": 1.0})
    assert not any(x["rule"] == "best_quote" for x in f["oneswap"]["leads"])


def test_no_price_lead_under_1k():
    assert vp.MIN_PRICE_LEAD_USD == 1_000
    # OneSwap 5% ahead at $100: even after its $2 fee (2%) that clears the bar, but $100 is too small
    f = _edel(data(), 100, {"oneswap": 1.05, "tradecraft": 1.0})
    assert not any(x["rule"] == "best_quote" for x in f["oneswap"]["leads"])
    f = _edel(data(), 1_000, {"oneswap": 1.05, "tradecraft": 1.0})
    assert any(x["rule"] == "best_quote" for x in f["oneswap"]["leads"])


def test_every_card_footer_fits_two_readable_lines():
    ImageDraw = pytest.importorskip("PIL.ImageDraw")
    Image = pytest.importorskip("PIL.Image")
    d = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    S = 2
    for slug, f in vp.facts(data()).items():
        note = vp.card_notes(f, vp.headline(f))
        lines, font = vp.note_lines(d, note, lambda z: vp._font("Regular", z), (1200 - 112) * S, 19 * S, 17 * S, 14 * S)
        assert len(lines) <= 2 and font.size >= 14 * S and not any("…" in x for x in lines), (slug, note)


# === second design pass (2026-10-07) ==========================================

import re  # noqa: E402

import venue_history as vh  # noqa: E402


def _main_text(page: str) -> str:
    """The venue's own content: between the header (whose menu lists every venue) and the footer."""
    body = page.split("<main", 1)[1].split('<footer class="foot">', 1)[0]
    p = _Text()
    p.feed(body)
    return " ".join(p.parts)


def test_no_competitor_is_named_in_a_venues_public_text(tmp_path):
    pytest.importorskip("PIL")
    d = data()
    vp.build(tmp_path, d, T)
    names = {v["slug"]: v["name"] for v in vp.VENUES}
    for slug, f in vp.facts(d).items():
        head = vp.headline(f)
        page = (tmp_path / "venues" / slug / "index.html").read_text()
        meta = _Meta()
        meta.feed(page)
        texts = [_main_text(page), meta.title, *meta.meta.values(), vp.share_text(f, head), head["title"],
                 head["sub"], vs.footer_note(f, head), vp.lead_html(f, head)]
        texts += [x for p in vp.stats(f) for x in (p["k"], p["v"], p["n"])]
        others = [n for s, n in names.items() if s != slug]
        for text in filter(None, texts):
            assert not any(re.search(rf"\b{re.escape(n)}\b", text) for n in others), (slug, text[:200])
        # the runner-up is still known to the code, for the margin rule and the log
        for lead in f["leads"]:
            if lead["rule"] != "unique_token":
                assert lead["next"] in names.values() and lead["margin"] is not None


def _pool(v, pair, tvl, vol=0.0, apr=None):
    return {"venue": v, "pair": pair, "tvl_usd": tvl, "volume_24h_usd": vol, "fee": 0.003, "fee_apr": apr}


def test_wider_categories_give_each_venue_a_true_lead():
    d = data()
    d["lp"]["pools"] += [_pool("poolparty", "CC/EDELx", 90_000, vol=50_000, apr=0.4),
                         _pool("cantex", "CC/EDELx", 300_000, vol=40_000, apr=0.1),
                         _pool("oneswap", "CC/HECTO", 60_000)]
    d["tokens"]["tokens"] += [
        {"symbol": "HECTO", "key": "HECTO", "venues": {"oneswap": {"liquidity_usd": 60_000}}},
        {"symbol": "SBC", "key": "SBC", "venues": {"tradecraft": {"liquidity_usd": 134_000},
                                                   "cantex": {"liquidity_usd": 4}}},
        {"symbol": "MOD", "key": "MOD", "venues": {"cantex": {"liquidity_usd": 20_000},
                                                   "poolparty": {"liquidity_usd": None}}}]
    f = vp.facts(d)

    def rules(slug):
        return {x["rule"]: x for x in f[slug]["leads"]}

    # the most traded CC/EDELx pool (+25%) and the best fee APR on it: Pool Party now leads something
    pp = rules("pool-party")
    assert pp["pair_volume"]["title"] == "The most traded CC/EDELx pool"
    assert pp["pair_volume"]["margin"] == pytest.approx(0.25)
    assert pp["pair_apr"]["big"] == "40.0%" and pp["pair_apr"]["next"] == "Cantex"
    assert vp.headline(f["pool-party"])["rule"] == "pair_volume"
    # the only venue with a token: no other venue lists HECTO at all
    assert rules("oneswap")["unique_token"]["title"] == "The only HECTO pool"
    # another venue lists SBC, but under $1K: the claim says so
    tc = rules("tradecraft")["unique_token"]
    assert tc["title"] == "The only SBC pool with $1K or more"
    assert tc["next"] is None and tc["margin"] is None
    # an unmeasured market elsewhere is not thin: no "only MOD" claim
    assert "unique_token" not in rules("cantex") or "MOD" not in rules("cantex")["unique_token"]["title"]
    # pools under $1K never count, either way
    d["lp"]["pools"][-3]["tvl_usd"] = 900
    assert "pair_volume" not in {x["rule"] for x in vp.facts(d)["pool-party"]["leads"]}


def test_a_pair_pool_outranks_a_thin_depth_lead():
    """Tradecraft's $1.2M CC/USDCx pool leads its card, not the dollars within 1% of its mid."""
    d = data()
    d["lp"]["pools"].append(_pool("cantex", "CC/EDELx", 750_000))  # pool totals level: no "most liquidity" lead
    leads = [x["rule"] for x in vp.facts(d)["tradecraft"]["leads"]]
    assert leads.index("pool_tvl") < leads.index("token_depth")
    assert list(vp.CATEGORIES).index("pool_tvl") < list(vp.CATEGORIES).index("token_depth")


def test_the_venues_menu_is_the_same_on_the_dashboard_and_every_page(tmp_path):
    pytest.importorskip("PIL")
    dash = (Path(vp.HERE) / "site" / "index.html").read_text()
    assert vp.nav_venues("/") in dash
    vp.build(tmp_path, data(), T)
    for slug in ("temple", "oneswap"):
        page = (tmp_path / "venues" / slug / "index.html").read_text()
        assert vp.nav_venues("/") in page
    links = re.findall(r'href="(/venues/[^"]*)"', vp.nav_venues("/"))
    assert links == ["/venues/"] + [f"/venues/{v['slug']}/" for v in vp.VENUES]
    # the dashboard's venue table: plain links in the text colour, no per-venue colour
    assert 'class="plain" href="venues/${VP[x.id]}/"' in dash and '"color:" + VC[x.id]' not in dash


def test_the_header_is_the_dashboards_on_every_page_with_markets_in_a_menu_and_the_icons_in_one_group():
    dash = (Path(vp.HERE) / "site" / "index.html").read_text()
    shell = vp._shell("x", "y", "https://cantonvenues.com/x/", None, "", T)
    # Telegram, X, the theme switch and the burger: one group, the same block on every page
    icons = vp.site_icons()
    head = shell.split('<header class="head">', 1)[1].split("</header>", 1)[0]
    assert icons in dash and icons in head
    for part in ('id="theme"', 'id="burger"', 'href="https://t.me/cantonvenues"', 'href="https://x.com/cantonvenues"'):
        assert icons.count(part) == 1 and head.count(part) == 1
    # the market sections sit in the Markets menu; the line has no quieter second tier
    menu = re.search(r'<div class="ddm" id="ddmarketsmenu">(.*?)</div>', dash).group(1)
    assert re.findall(r'href="#(\w+)"', menu) == ["premium", "heatmap", "perps", "yields", "study", "desk", "alerts"]
    assert 'class="sec"' not in dash and "a.sec" not in dash
    nav = re.search(r'<nav class="nav" id="nav"[^>]*>(.*?)</nav>', dash, re.DOTALL).group(1)
    assert nav.count('<div class="dd"') == 2 and vp.site_nav().count('<div class="dd"') == 2
    for section in re.findall(r'href="#(\w+)"', nav):  # every in-page link lands on a section
        assert f'id="{section}"' in dash, section
    # both pages drive every menu in the header, not one by id
    assert 'querySelectorAll(".head .dd")' in dash and 'querySelectorAll(".head .dd")' in vp.NAV_JS


def test_venues_index_is_a_table_without_thumbnails(tmp_path):
    pytest.importorskip("PIL")
    vp.build(tmp_path, data(), T)
    idx = (tmp_path / "venues" / "index.html").read_text()
    assert '<table class="vt">' in idx and "card.png" not in idx.split("<main", 1)[1]
    rows = re.findall(r'<tr class="click" data-href="([^"]+)"', idx)
    assert rows[0] == "temple/" and len(rows) == 7  # by 24h volume
    assert '<b class="up">#1</b> Largest spot venue on Canton' in idx


def test_best_price_table_reads_per_token_and_size(tmp_path):
    pytest.importorskip("PIL")
    vp.build(tmp_path, data(), T)
    page = (tmp_path / "venues" / "temple" / "index.html").read_text()
    sec = page.split("Where Temple is the best price", 1)[1].split("</section>", 1)[0]
    assert "Buy CBTC with dollars" in sec and "Sell CBTC for dollars" in sec
    assert sec.count('<span class="best">Best</span>') == 4 + 1  # four sizes won, plus the legend
    text = _Text()
    text.feed(sec)
    assert not re.search(r"\d of \d", " ".join(text.parts))  # no "2 of 6" tallies


def test_venue_history_series(monkeypatch):
    monkeypatch.setattr(vp, "LONG_HISTORY_S", 0)  # a three-day history is drawn here; the 60-day rule is below
    dex = {"totalDataChartBreakdown": [[T - 86400, {"Temple": 30.0, "Cantex": 10.0}],
                                       [T, {"Temple": 20.0, "Cantex": 20.0, "Other": 10.0}]]}
    per, total = vh.llama_daily(dex, T)
    assert per["temple"] == [[T - 86400, 30.0], [T, 20.0]] and total[-1] == [T, 50.0]
    day = 1791331200  # 2026-10-07 00:00 UTC
    hours = [(day - 3600 * 3 + 3600 * k, 1.0) for k in range(20)]  # 21:00 the day before to 16:00
    assert vh.hourly_to_days([hours]) == []  # neither day is complete
    full = [(day + 3600 * k, 2.0) for k in range(24)]
    assert vh.hourly_to_days([full, full]) == [[day, 96.0]]
    st = {}
    assert vh.record_hourly(st, T, {"cantex": {"tvl": 5.0, "spot_volume": 1.0}})
    assert not vh.record_hourly(st, T + 600, {"cantex": {"tvl": 6.0}})  # within the hour
    assert vh.record_hourly(st, T + 3600, {"cantex": {"tvl": 6.0}, "ekiden": {"open_interest": 2.0}})
    c = st["hourly"]["venues"]
    assert c["cantex"]["tvl"] == [5.0, 6.0] and c["cantex"]["spot_volume"] == [1.0, None]
    assert c["ekiden"]["open_interest"] == [None, 2.0]
    # the page labels a series with its source and start
    three = [[T - 2 * 86400, 25.0], *per["temple"]]
    tot3 = [[T - 2 * 86400, 50.0], *total]
    f = vp.facts({**data(), "history": {"daily": {"temple": {"source": "defillama", "points": three}},
                                        "daily_total": tot3, "hourly": st["hourly"]}})
    titles = [(s["title"], s["sub"]) for s in f["temple"]["series"]]
    # the chart's own line never names the outside source; the page credits it once in its method notes
    assert titles[0][0] == "Volume by day" and "DefiLlama" not in titles[0][1] and "since 5 Oct 2026" in titles[0][1]
    assert f["temple"]["series"][0]["source"] == "defillama" and len(f["temple"]["series"]) == 1
    # our own day records win from their first day; the outside record fills only the days before (1 Dec 2026:
    # it drew Rocky at about $0 a day beside its own $190K)
    own = [{"t": T - 86400, "usd": 31.0}, {"t": T, "usd": 21.0}]
    s = vp.venue_series("temple", f["temple"], {"daily": {"temple": {"source": "defillama", "points": three}}}, own)
    assert s[0]["pts"] == [[(T - 2 * 86400) * 1000, 25.0], [(T - 86400) * 1000, 31.0], [T * 1000, 21.0]]
    assert "own figures as we record them from" in s[0]["sub"] and "an outside daily record" in s[0]["sub"]
    only = vp.venue_series("kora", f["temple"], {}, own + [{"t": T + 86400, "usd": 5.0}])
    assert only[0]["source"] == "own" and len(only[0]["pts"]) == 3


def _hist(n_hourly: int, n_daily: int) -> dict:
    """A venue history with ``n_hourly`` hourly readings of every figure and ``n_daily`` days of volume."""
    ts = [T - 3600 * (n_hourly - 1 - k) for k in range(n_hourly)]
    cols = {"tvl": [1000.0 + k for k in range(n_hourly)], "perp_volume": [5.0] * n_hourly,
            "open_interest": [7.0] * n_hourly, "spot_volume": [3.0] * n_hourly}
    days = [[T - 86400 * (n_daily - 1 - k), 10.0 + k] for k in range(n_daily)]
    return {"hourly": {"t": ts, "venues": {s: dict(cols) for s in ("tradecraft", "rocky", "ekiden", "oneswap",
                                                                    "pool-party")}},
            "daily": {"temple": {"source": "defillama", "points": days},
                      "tradecraft": {"source": "tradecraft", "points": days}},
            "daily_total": [[t, 100.0] for t, _ in days]}


def test_a_history_panel_draws_only_once_it_is_a_line(tmp_path, monkeypatch):
    monkeypatch.setattr(vp, "LONG_HISTORY_S", 0)
    """No "recording since" placeholders: a series under its minimum is left out, and the History
    heading with it; the same pages grow their panels by themselves as readings accrue."""
    pytest.importorskip("PIL")
    assert vp.MIN_HOURLY_POINTS == 24 and vp.MIN_DAILY_POINTS == 3
    early = vp.facts({**data(), "history": _hist(vp.MIN_HOURLY_POINTS - 1, vp.MIN_DAILY_POINTS - 1)})
    assert all(not f["series"] for f in early.values())
    out = tmp_path / "early"
    vp.build(out, {**data(), "history": _hist(vp.MIN_HOURLY_POINTS - 1, vp.MIN_DAILY_POINTS - 1)}, T)
    for slug in ("temple", "tradecraft", "rocky", "ekiden", "oneswap", "pool-party"):
        page = (out / "venues" / slug / "index.html").read_text()
        assert "<h2>History</h2>" not in page and "Recording since" not in page and 'class="tchart"' not in page

    later = vp.facts({**data(), "history": _hist(vp.MIN_HOURLY_POINTS, vp.MIN_DAILY_POINTS)})
    kinds = {s: [x["kind"] for x in f["series"]] for s, f in later.items()}
    assert kinds["tradecraft"] == ["daily", "tvl"]  # its own daily record stands in for hourly volume
    assert kinds["rocky"] == ["spot_volume", "perp_volume"]  # no open interest published: no panel for it
    assert kinds["ekiden"] == ["perp_volume", "open_interest"]
    assert kinds["oneswap"] == ["tvl"] and kinds["pool-party"] == ["tvl", "spot_volume"]
    assert kinds["temple"] == ["daily"]  # the share of Canton's volume is gone (1 Dec 2026): Kora was not in it
    assert all(len(x["pts"]) >= vp.MIN_HOURLY_POINTS for x in later["ekiden"]["series"])
    out = tmp_path / "later"
    vp.build(out, {**data(), "history": _hist(vp.MIN_HOURLY_POINTS, vp.MIN_DAILY_POINTS)}, T)
    page = (out / "venues" / "ekiden" / "index.html").read_text()
    assert "<h2>History</h2>" in page and page.count('class="tchart"') == 2
    assert "Our own reading, every hour since 6 Oct 2026" in page


def _ov_text(page: str) -> str:
    """The Overview's visible text (the helper read the "Right now" bars until that section was taken out)."""
    p = _Text()
    p.feed(page.split('<section class="block ov" id="overview">', 1)[1].split("</section>", 1)[0])
    return " ".join(" ".join(p.parts).split())


def test_the_overview_carries_every_figure_right_now_and_perpetuals_showed(tmp_path):
    """The founder took "Right now" and "Perpetuals" off the venue pages on 30 Nov 2026: the Overview
    repeats them. Every market their bars and table named, with its figure, and every line of how they
    were counted, is in the Overview: pools by liquidity (the ones under $1K named on hover), each book
    market's 24h volume (one whose book was not read too), each perp market's volume, open interest,
    price, basis, funding and spread."""
    pytest.importorskip("PIL")
    d = data()
    d["lp"]["pools"] += [_pool("tradecraft", f"CC/T{k:02d}", 100_000 - k * 1000) for k in range(12)]
    d["lp"]["pools"] += [_pool("tradecraft", "CC/DUST", 22), _pool("tradecraft", "CC/ZERO", 0)]
    d["lp"]["pools"] += [_pool("oneswap", "CC/HECTO", 60_000)]
    next(v for v in d["venues"]["venues"] if v["id"] == "temple")["markets_24h_usd"] = {
        "CBTC/USDCx": 30_000_000.0, "CC/USDCx": 3_500_000.0, "eXAU/USDCx": 400.0}
    next(v for v in d["venues"]["venues"] if v["id"] == "rocky")["markets_24h_usd"] = {
        "CBTC-USDCX": 2_000_000.0, "CETH-USDCB": 800_000.0}
    vp.build(tmp_path, d, T)  # no history, no pools.json: no book read
    page = lambda s: (tmp_path / "venues" / s / "index.html").read_text()  # noqa: E731
    for s in ("temple", "cantex", "tradecraft", "rocky", "ekiden", "oneswap", "pool-party"):
        assert "<h2>Right now</h2>" not in page(s) and "<h2>Perpetuals</h2>" not in page(s), s
        assert "As of 7 Oct 2026, 13:43 UTC" in _ov_text(page(s)), s
    tc = _ov_text(page("tradecraft"))
    for pair, liq in [("CC/USDCx", 1_200_000)] + [(f"CC/T{k:02d}", 100_000 - k * 1000) for k in range(12)]:
        assert re.search(rf"{re.escape(pair)} (pool )?{re.escape(vp.money(liq))}", tc), pair  # card or table row
    assert 'title="CC/DUST, CC/ZERO">2 pools under $1K ($22 in all)</span>' in page("tradecraft")
    assert "a CC pool is twice its CC reserve at our CC price" in tc
    one = _ov_text(page("oneswap"))
    assert "CC/HECTO pool $60K in reserves" in one and "CC/USDCx pool $36K in reserves" in one
    # each book market's 24h volume, as the venue counts it, even with no book read this tick
    tm = _ov_text(page("temple"))
    for mk, vol in (("CBTC/USDCx", "$30M"), ("CC/USDCx", "$3.5M"), ("eXAU/USDCx", "$400")):
        assert re.search(rf"{re.escape(mk)} (book not read this tick ){{4}}{re.escape(vol)}", tm), mk
    assert "its settled volume in dollars, as Temple reports it" in tm
    rk = _ov_text(page("rocky"))
    assert "CBTC/USDCx" in rk and "$2M" in rk and "cETH/USDC.B" in rk.replace("CETH", "cETH") and "$800K" in rk
    assert "converted to dollars (USDC.B at $1, other quote tokens at our price)" in rk
    # perps: volume by market, the quote token it is counted in, open interest, the table's columns
    assert re.search(r"BTC/USDCx perpetual .*?24h volume \$4M", rk) and re.search(r"ETH/USDCx .*?24h volume \$600K", rk)
    assert "turnover in its quote token (USDCx), counted at $1" in rk
    ek = _ov_text(page("ekiden"))
    for mk, oi in (("BTC/USDCx", "$40K"), ("ETH/USDCx", "$10K"), ("CC/USDCx", "$2K")):
        assert f"{mk} {oi}" in ek, mk  # the open-interest split
    assert "open contracts at mark price" in ek
    card = ek.split("BTC/USDCx perpetual", 1)[1].split("perpetual", 1)[0]
    for part in ("Basis vs spot \u22120.10%", "Funding not published", "Spread 1.00 bp", "Open interest $40K",
                 "24h volume $200K"):
        assert part in card, part
    assert vp.book_label("CBTC-USDCX") == "CBTC/USDCx" and vp.book_label("eXAU/USDCx") == "eXAU/USDCx"


def test_perp_markets_past_the_six_cards_keep_every_column_the_perps_table_had(tmp_path):
    pytest.importorskip("PIL")
    d = ov_data()
    for k in range(7):  # Ekiden lists ten markets: four past the cards
        d["perps"]["markets"].append({"venue": "ekiden", "symbol": f"X{k}", "base": f"X{k}", "quote": "USDCx",
                                      "last": 2.0, "mark": 2.0, "basis": 0.001, "funding_rate": 2.08e-06,
                                      "funding_interval_s": 600, "funding_rate_1h": 1.25e-05,
                                      "open_interest_usd": 100.0 - k, "turnover_24h_usd": 50.0, "spread_bps": 3.0,
                                      "bid": 1.99, "ask": 2.01, "depth_1pct_usd": 1000.0})
    ov = _section(_ov_build(tmp_path, d)["ekiden"])
    table = ov.split("more perp markets</h3>", 1)[1]
    heads = re.findall(r"<th(?: [^>]*)?>(.*?)</th>", table)
    assert heads == ["Market", "Price", "Basis", "Funding", "Spread", "Open interest", "24h volume"]
    assert "per 10 min" in table and "3.00 bp" in table


def test_no_venue_page_has_right_now_or_perpetuals_and_every_other_section_stays_in_its_place(tmp_path, monkeypatch):
    """Book, pool, perps and book-plus-perps venues, a page whose Overview failed (the stats row stands
    in), and a page kept from before while its venue is not read (Pool Party, 30 Nov 2026): none shows
    the two sections; Share, History, best price, Tokens, Pools and How we track stay where they were."""
    pytest.importorskip("PIL")
    d = ov_data()
    pages = _ov_build(tmp_path, d)
    facts = vp.page_facts(d, T)
    for slug, page in pages.items():
        f = facts[slug]
        want = (["Overview", f"Share {f['name']}"] + (["History"] if f["series"] else [])
                + ([f"Where {f['name']} is the best price"] if f["quotes"] else [])
                + (["Tokens"] if f["tokens"] else [])
                + (["Fee APR for liquidity providers"] if any(
                    p.get("fee_apr") is not None and p["tvl_usd"] >= 1000 and not p.get("not_trading_since")
                    for p in f.get("pools") or []) else [])
                + [f"How we track {f['name']}"])
        assert _h2(page) == want, slug
    assert {"rocky", "ekiden", "canborsa", "tradecraft", "temple", "pool-party"} <= set(pages)
    # the stats row standing in for a failed Overview: the two sections are not back
    monkeypatch.setattr(vo, "section", lambda *a: 1 / 0)
    for page in _ov_build(tmp_path / "failed", d).values():
        assert "<h2>Right now</h2>" not in page and "<h2>Perpetuals</h2>" not in page
    monkeypatch.undo()
    # a page kept from before while its venue is not read: the two sections go, the rest stays as it was
    old = (tmp_path / "venues" / "pool-party" / "index.html").read_text()
    kept = old.replace("  <section class=\"block\">\n    <h2>Share Pool Party</h2>",
                       '  <section class="block">\n    <h2>Right now</h2>\n    <div class="charts" style="margin-top:14px">'
                       '<div class="panel"><h3>Liquidity by pool</h3><p class="sub">Now.</p><div class="hbars"><div '
                       'class="hrow"></div></div></div></div>\n  </section>\n  <section class="block">\n    <h2>Perpetuals'
                       '</h2>\n    <p class="sub">Basis.</p>\n    <div class="panel"><table></table></div>\n  </section>\n'
                       '  <section class="block">\n    <h2>Share Pool Party</h2>', 1)
    assert kept.count("<h2>Right now</h2>") == 1
    (tmp_path / "venues" / "pool-party" / "index.html").write_text(kept)
    down = json.loads(json.dumps(d))
    next(v for v in down["venues"]["venues"] if v["id"] == "poolparty")["status"] = "down"
    vp.build(tmp_path, down, T + 300, cards=False)
    now = (tmp_path / "venues" / "pool-party" / "index.html").read_text()
    assert "<h2>Right now</h2>" not in now and "<h2>Perpetuals</h2>" not in now and vp.NOT_READ_MARK in now
    tail = lambda p: p.split("<h2>Share Pool Party</h2>", 1)[1].split("</section>", 1)[1]  # noqa: E731  after Share
    # the last read's prices and verdicts go while it is not read (1 Dec 2026: a stablecoin at $0.73); the rest stays
    stale = r'\n  <section class="block">\n    <h2>(?:Tokens|Where [^<]* is the best price)</h2>\n.*?\n  </section>'
    assert tail(now) == re.sub(stale, "", tail(old), flags=re.S) and "<h2>Tokens</h2>" not in now
    assert vp.drop_removed_sections(old) == old


# === shareability pass: best fact, no outside list named, plain words (2026-10-08) ===

def _cc_pair(sym, rows, liq):
    """A CC pair quoted on several venues, each with ``liq`` dollars of pool liquidity."""
    return ({"key": sym.upper(), "kind": "cc", "symbol": sym, "venues": list(liq), "rows": rows},
            {"symbol": sym, "key": sym.upper(), "venues": {v: {"liquidity_usd": x} for v, x in liq.items()}})


def _with_trades(d, wins_for, n_tokens=3, size=10_000, liq=None, edge=1.01):
    """``n_tokens`` CC pairs on OneSwap and Tradecraft at ``size``, both directions, each won by
    ``wins_for`` by ``edge``; every pool holds ``liq`` (default 20x the size)."""
    liq = liq or size * 20
    for k in range(n_tokens):
        out = {"oneswap": 1.0, "tradecraft": 1.0}
        out[wins_for] = edge
        rows = [_row(side, size, dict(out), wins_for) for side in ("sell", "buy")]
        pair, tok = _cc_pair(f"TK{k}", rows, {"oneswap": liq, "tradecraft": liq})
        d["execution"]["pairs"].append(pair)
        d["tokens"]["tokens"].append(tok)
    return d


def test_a_count_of_trades_won_beats_one_quote_and_needs_a_known_fee():
    # OneSwap prices 6 of 6 CC trades best at $10K, after its $2 network fee: broader than any one quote
    f = vp.facts(_with_trades(data(), "oneswap"))["oneswap"]
    rules = [x["rule"] for x in f["leads"]]
    assert rules.index("best_count") < rules.index("best_quote")
    head = vp.headline(f)
    assert head["rule"] == "best_count" and head["title"] == "Best price on 6 of 6 CC trades at $10K"
    assert head["sub"] == "Pool fees, price impact and network fees included" and not vp.is_ranked(head)
    # not a place in a ranking, but a majority of the trades won: shown as a win (founder, 2026-10-09)
    assert '<b class="up">#1</b> Best price on CC trades at $10K' in vp.lead_html(f, head) and head["big"] == "6 of 6"
    # the same trades won by Pool Party: its own network fee is unknown, so no price fact at all
    f = vp.facts(_with_trades(data(), "poolparty"))["pool-party"]
    assert not any(x["rule"] in ("best_count", "best_quote") for x in f["leads"])
    assert f["counts"][("cc", 10_000)]["won"] >= 6  # counted, and ready once the fee is known
    # Tradecraft's fee is known ($0.10-1.40)
    rules = [x["rule"] for x in vp.facts(_with_trades(data(), "tradecraft"))["tradecraft"]["leads"]]
    # a whole-venue ranking (its pool liquidity) still outranks a count of trades
    assert rules[0] == "tvl" and "best_count" in rules


def test_a_count_needs_a_majority_real_markets_and_1k():
    # a minority of trades won is not a fact worth a headline
    d = _with_trades(data(), "oneswap", n_tokens=2)
    _with_trades(d, "tradecraft", n_tokens=3)
    for p in d["execution"]["pairs"][-3:]:  # rename the second batch so tokens do not collide
        p["symbol"] = p["key"] = "Z" + p["symbol"]
    for t in d["tokens"]["tokens"][-3:]:
        t["symbol"] = t["key"] = "Z" + t["symbol"]
    c = vp.facts(d)["oneswap"]["counts"][("cc", 10_000)]
    assert (c["won"], c["of"]) == (4, 10)
    assert not any(x["rule"] == "best_count" for x in vp.facts(d)["oneswap"]["leads"])
    # a $10K trade between pools smaller than $10K is not counted at all
    f = vp.facts(_with_trades(data(), "oneswap", liq=5_000))["oneswap"]
    assert ("cc", 10_000) not in f["counts"] and not any(x["rule"] == "best_count" for x in f["leads"])
    # nor under $1K
    f = vp.facts(_with_trades(data(), "oneswap", size=100))["oneswap"]
    assert not any(x["rule"] == "best_count" for x in f["leads"])
    # and a win the leader's own network fee wipes out is not a win: $2 is 20 bp at $1K
    f = vp.facts(_with_trades(data(), "oneswap", size=1_000, edge=1.001))["oneswap"]
    assert f["counts"][("cc", 1_000)]["won"] == 0


def test_the_broadest_fact_leads():
    d = data()
    d["lp"]["pools"] += [_pool("poolparty", "CC/EDELx", 90_000, vol=50_000, apr=0.4),
                         _pool("cantex", "CC/EDELx", 300_000, vol=40_000, apr=0.1)]
    f = vp.facts(d)
    scores = [x["score"] for x in f["pool-party"]["leads"]]
    assert scores == sorted(scores, reverse=True)
    # one pool's volume beats that pool's fee APR
    assert [x["rule"] for x in f["pool-party"]["leads"]][:2] == ["pair_volume", "pair_apr"]
    # the single largest pool of any venue beats "the largest CC/USDCx pool"
    tc = [x["rule"] for x in f["tradecraft"]["leads"]]
    assert tc.index("largest_pool") < tc.index("pool_tvl")
    lp = next(x for x in f["tradecraft"]["leads"] if x["rule"] == "largest_pool")
    assert lp["title"] == "The largest pool by reserves" and lp["sub"] == "$1.2M in its CC/USDCx pool"
    assert all((rule, scope) in vp.SCORE for rule in vp.CATEGORIES for scope in ("read",))


def test_no_outside_list_is_named_in_public_copy_but_its_charts_are_credited(tmp_path, monkeypatch):
    monkeypatch.setattr(vp, "LONG_HISTORY_S", 0)
    pytest.importorskip("PIL")
    d = {**data(), "history": _hist(vp.MIN_HOURLY_POINTS, vp.MIN_DAILY_POINTS)}
    vp.build(tmp_path, d, T)
    for slug, f in vp.facts(d).items():
        head = vp.headline(f)
        card = [head["title"], head["sub"], vs.footer_note(f, head), vp.share_text(f, head)]
        card += [x for p in vp.stats(f) for x in (p["k"], p["v"], p["n"])]
        assert not any("llama" in x.lower() for x in card), slug
        page = (tmp_path / "venues" / slug / "index.html").read_text()
        meta = _Meta()
        meta.feed(page)
        assert not any("llama" in (x or "").lower() for x in [meta.title, *meta.meta.values()])
        # the only mention: one credit line in the method block at the foot, under charts that use it
        body = _main_text(page)
        head_part, _, foot = body.partition(f"How we track {f['name']}")
        assert "llama" not in head_part.lower() and "we read" not in body
        assert foot.count("DefiLlama") == (1 if slug == "temple" else 0), slug
        assert ("DefiLlama" in foot) == (vp.HISTORY_CREDIT in foot)
        # and it is small print, never body copy
        if "DefiLlama" in foot:
            assert f'<p class="fine">{vp.e(vp.HISTORY_CREDIT)}</p>' in page
    idx = (tmp_path / "venues" / "index.html").read_text()
    head_part, _, foot = _main_text(idx).partition("Strongest fact:")
    assert "llama" not in head_part.lower() and foot.count("DefiLlama") == 1
    # the index's "Strongest fact" paragraph under the table never names the source; the credit is small print
    body = idx.split("<main", 1)[1]
    lead_p = re.search(r'<p class="sub"[^>]*>Strongest fact:.*?</p>', body, re.DOTALL).group(0)
    assert "DefiLlama" not in lead_p
    fine = re.findall(r'<p class="fine">(.*?)</p>', body, re.DOTALL)
    assert sum("DefiLlama" in x for x in fine) == 1
    assert ".fine {" in idx and "font-size: 12px" in idx


def test_a_scope_line_sits_under_an_unconfirmed_ranking_on_card_and_page(tmp_path):
    pytest.importorskip("PIL")
    vp.build(tmp_path, data(), T)
    f = vp.facts(data())
    line = "Based on the 7 Canton venues with public market data."
    rocky = vp.headline(f["rocky"])
    assert "among" not in rocky["title"] and vs.footer_note(f["rocky"], rocky).startswith(line)
    page = (tmp_path / "venues" / "rocky" / "index.html").read_text()
    assert line in _main_text(page).partition("How we track Rocky")[2]
    assert line in _Meta_of(page)["og:description"]
    # confirmed chain-wide, or no ranking at all: no line
    for slug in ("temple", "oneswap"):
        page = (tmp_path / "venues" / slug / "index.html").read_text()
        assert line not in page or slug == "oneswap" and vp.headline(f[slug])["rule"] not in vp.PLAIN
    assert vs.footer_note(f["temple"], vp.headline(f["temple"])) == "Independent data, not affiliated with Temple."
    # the count follows the venues read live
    d = data()
    next(v for v in d["venues"]["venues"] if v["id"] == "ekiden")["status"] = "down"
    assert vp.facts(d)["rocky"]["tracked_n"] == 6


def _Meta_of(page):
    p = _Meta()
    p.feed(page)
    return p.meta


def test_venues_index_top_line_coming_block_and_one_lead_per_row(tmp_path):
    pytest.importorskip("PIL")
    vp.build(tmp_path, data(), T)
    idx = (tmp_path / "venues" / "index.html").read_text()
    text = _main_text(idx)
    assert "Every Canton DEX with public market data, live." in text
    coming = idx.split("<h2>Coming to Canton Venues</h2>", 1)[1].split("</section>", 1)[0]
    assert "Trading on Canton, no public market data yet: " + ", ".join(vp.COMING) + "." in coming
    # Canborsa left this list on 2026-10-28, read through its web app's public routes
    assert vp.COMING == ["Trade.Fast", "Swap.Monster", "Kairo", "Silvana"]
    assert 'href="/#contact">Get in touch</a>' in coming
    # each row carries its lead twice in the markup, but only one is ever shown: the column on a wide
    # screen (hide-sm hides it under 720px), the tagline under the name on a phone (hidden above)
    row = re.search(r'<tr class="click" data-href="rocky/">(.*?)</tr>', idx).group(1)
    assert row.count("Largest perps venue") == 2
    assert '<div class="tagline">' in row and 'class="l lead hide-sm"' in row
    assert "table.vt .tagline { display: none;" in idx
    narrow = [b.split("@media", 1)[0] for b in idx.split("@media (max-width: 720px) {")[1:]]
    assert any(".hide-sm { display: none; }" in b for b in narrow)
    assert any("table.vt .tagline { display: block; }" in b for b in narrow)
    # one measure for every venue (1 Dec 2026): depth within 1%, named in the column's head
    assert "<th class=\"hide-sm\">Depth within 1%</th>" in idx and "book depth within 1%" not in row
    # a fact that is not a ranking carries no #1
    assert "#1</b> Best price" not in idx


def test_publish_guard_does_not_watch_a_count_of_trades():
    import publish_guard as pg
    figs = pg.card_figures({}, {"rule": "best_count", "value": 6}, [])
    assert not any(k.startswith("headline:") for k in figs)


def test_every_generated_page_reports_the_dashboards_conversion_events(tmp_path):
    pytest.importorskip("PIL")
    vp.build(tmp_path, data(), T)
    tracker = vp._tracker()
    assert 'track(k, { place: place(a)' in tracker and 'track("copy"' in tracker
    pages = list(tmp_path.rglob("index.html"))
    assert len(pages) > 2 and all(tracker in p.read_text() for p in pages)


def test_a_perps_venue_without_a_lead_still_says_what_it_trades():
    f = {"name": "Ekiden", "kind": "Perpetuals", "venue": {}, "leads": [], "perp_volume": 104_457.8}
    head = vp.headline(f)
    assert head["title"] == "Ekiden on Canton"
    assert head["sub"] == "$104K of perpetuals traded in the last 24 hours" and head["big"] == "$104K"


def test_index_shows_perps_book_depth_and_leaves_what_a_venue_lacks_blank():
    d = data()
    ms = d["perps"]["markets"]
    ms[2]["depth_1pct_usd"], ms[3]["depth_1pct_usd"] = 300_000, 90_000
    # a thin market's large resting quote is not the venue's depth
    ms.append(dict(ms[-1], base="XAU", symbol="XAU", turnover_24h_usd=1.0, depth_1pct_usd=900_000))
    f = vp.facts(d)
    assert f["ekiden"]["perp_depth"] == {"symbol": "BTC", "usd": 300_000}
    idx = vp.index_page(f, {s: vp.headline(x) for s, x in f.items()}, T, depth={"cantex": 9_000.0, "rocky": 5_000.0})
    row = lambda name: re.search(rf'<b>{name}</b>.*?</tr>', idx, re.DOTALL).group(0)
    assert vp.money(9_000) in row("Cantex")  # its depth within 1%, the figure its page shows
    assert vp.money(300_000) in row("Ekiden") and "deepest perp book" in row("Ekiden")
    # Cantex has no perps: blank, not n/a; Rocky has perps but no open interest we can show: n/a
    assert "n/a" not in row("Cantex") and "n/a" in row("Rocky")


def test_best_price_table_ranks_after_network_fees():
    # OneSwap returns more as quoted, but its network fee leaves Cantex ahead: the page marks Cantex,
    # as the dashboard does
    d = data()
    row = _row("sell", 1000, {"oneswap": 1.0071, "cantex": 1.0}, "oneswap")
    row["out_net"] = {"oneswap": 0.9871, "cantex": 0.9990}
    d["execution"]["pairs"].append({"key": "HANDL", "kind": "cc", "symbol": "HANDL", "venues": ["cantex", "oneswap"],
                                    "rows": [row]})
    d["tokens"]["tokens"].append({"symbol": "HANDL", "key": "HANDL", "venues": {
        "cantex": {"liquidity_usd": 50_000}, "oneswap": {"liquidity_usd": 100_000}}})
    f = vp.facts(d)
    best = lambda v: [q["best"] for q in f[v]["quotes"] if q["symbol"] == "HANDL"]  # noqa: E731
    assert best("cantex") == [True] and best("oneswap") == [False]
    assert not any(x["rule"] == "best_quote" for x in f["oneswap"]["leads"])
    assert "network fees are not" not in vp.best_price_html(f["cantex"])


def test_sitemap_lists_the_dashboard_and_every_live_venue_page(tmp_path):
    vp.build(tmp_path, data(), T)
    xml = (tmp_path / "sitemap.xml").read_text()
    locs = re.findall(r"<loc>(.+?)</loc>", xml)
    pages = {p.parent.name for p in (tmp_path / "venues").glob("*/index.html")}
    assert locs[:2] == [f"{vp.SITE}/", f"{vp.SITE}/venues/"]
    assert locs[-4:] == [f"{vp.SITE}/weekly/", f"{vp.SITE}/build/", f"{vp.SITE}/pricing/", f"{vp.SITE}/about/"]
    assert {u.rsplit("/", 2)[1] for u in locs[2:-4]} == pages


def test_agent_guide_and_api_index_list_the_same_endpoints():
    import json

    site = Path(vp.__file__).parent / "site"
    guide = re.findall(r"^- \[(\w+)\.json\]\((\S+)\)", (site / "llms.txt").read_text(), re.M)
    index = json.loads((site / "api-index.json").read_text())
    assert [(e["name"], e["url"]) for e in index["endpoints"]] == guide
    assert all(u == f"{index['base']}{n}.json" for n, u in guide)
    assert "—" not in (site / "llms.txt").read_text()


# === the Overview (venue_overview.py, the founder's mockup of 30 Nov 2026) ===================

import json  # noqa: E402

import venue_history as vhist  # noqa: E402
import venue_overview as vo  # noqa: E402

DAY = 86400
END = T - T % DAY - DAY  # 6 Oct 2026: the last closed UTC day at T
CC = 0.12


def _book(venue, symbol, bids, asks, fee=0.00025, quote_usd=1.0):
    return {"venue": venue, "symbol": symbol, "quote": "USDCX", "quote_usd": quote_usd, "fee": fee,
            "bids": [[str(p), str(q)] for p, q in bids], "asks": [[str(p), str(q)] for p, q in asks]}


def _ccpool(venue, token, tvl, token_usd, gap=0.0, formula="tradecraft", fee="0.003"):
    """pools.json's reserves for a CC pool worth ``tvl`` whose price for ``token`` is ours times 1 + gap."""
    ccr = tvl / 2 / CC
    tr = CC * ccr / (token_usd * (1 + gap))
    return {"venue": venue, "token": token, "cc_reserve": str(ccr), "token_reserve": str(tr), "formula": formula,
            "fee_param": fee, "fee": fee, "lp_share": "0.66"}


def ov_data() -> dict:
    """data() plus what the Overview reads: Temple's seven books (one thin, one with no 24h volume), Rocky's
    book and a cross book it does not read, Tradecraft's ten pools (one not trading, one of two tokens, one
    under $1K), Ekiden's and Canborsa's perps, the venues' own day records and our hourly readings."""
    d = data()
    rows = {v["id"]: v for v in d["venues"]["venues"]}
    rows["temple"]["markets_24h_usd"] = {"CBTC/USDCx": 30_000_000.0, "CC/USDCx": 3_500_000.0, "eXAU/USDCx": 400_000.0,
                                         "eXAG/USDCx": 50_000.0, "cSOL/USDCx": 40_000.0, "BETH/USDCx": 10_000.0}
    rows["rocky"]["markets_24h_usd"] = {"CBTC-USDCX": 2_000_000.0, "EXAU-CBTC": 65_000.0}
    d["venues"]["venues"].append({"id": "canborsa", "name": "Canborsa", "kind": "Perpetuals", "note": "Canborsa note.",
                                  "status": "priced", "volume_24h_usd": None, "volume_30d_usd": 25_600_000.0})
    temple = {
        "CBTC": {"CBTC/USDCx": _book("temple", "CBTC/USDCx", [(58000, 2), (57500, 1)], [(58010, 1.5), (58800, 3)])},
        "CC": {"CC/USDCx": _book("temple", "CC/USDCx", [(0.12, 100_000)], [(0.1201, 90_000)])},
        "EXAU": {"eXAU/USDCx": _book("temple", "eXAU/USDCx", [(3600, 10)], [(3601, 10)])},
        "EXAG": {"eXAG/USDCx": _book("temple", "eXAG/USDCx", [(43, 1000)], [(43.05, 900)])},
        "CSOL": {"cSOL/USDCx": _book("temple", "cSOL/USDCx", [(70, 300)], [(70.1, 300)])},
        "BETH": {"BETH/USDCx": _book("temple", "BETH/USDCx", [(1600, 20)], [(1601, 20)])},
        "SBC": {"SBC/USDCx": _book("temple", "SBC/USDCx", [(0.999, 300)], [(1.001, 100)])}}
    temple["CBTC"]["CBTC-USDCX"] = _book("rocky", "CBTC-USDCX", [(57990, 3)], [(58030, 3)])
    tokens = {"MOD": 1.0, "T1": 2.0, "T2": 0.5, "T3": 3.0, "T4": 1.5, "T5": 0.8, "T6": 1.1}
    tc = {"USDCX": _ccpool("tradecraft", "USDCx", 1_200_000, 1.0), "MOD": _ccpool("tradecraft", "MOD", 200_000, 1.0),
          "T1": _ccpool("tradecraft", "T1", 100_000, 2.0, gap=0.02), "T2": _ccpool("tradecraft", "T2", 90_000, 0.5, gap=-0.005),
          "T3": _ccpool("tradecraft", "T3", 80_000, 3.0), "T4": _ccpool("tradecraft", "T4", 70_000, 1.5),
          "T5": _ccpool("tradecraft", "T5", 60_000, 0.8), "T6": _ccpool("tradecraft", "T6", 50_000, 1.1),
          "DUST": _ccpool("tradecraft", "DUST", 500, 1.0)}
    pools = {k: {"tradecraft": p} for k, p in tc.items()}
    pools["USDCX"]["cantex"] = _ccpool("cantex", "USDCx", 400_000, 1.0, formula="cantex", fee="0.0005")
    d["pools"] = {"t": T, "cc_usd": CC, "pools": pools, "books": temple,
                  "other_pools": [{"venue": "tradecraft", "a": "MOD", "b": "T1", "ra": "20000", "rb": "10000",
                                   "formula": "tradecraft", "fee": "0.003", "usd": 40_000.0}],
                  "not_trading": [{"venue": "tradecraft", "pair": "CC/MOD", "since": T - 7200}]}
    lp = [p for p in d["lp"]["pools"] if p["venue"] != "tradecraft"]
    for k, tvl in (("USDCx", 1_200_000), ("MOD", 200_000), ("T1", 100_000), ("T2", 90_000), ("T3", 80_000),
                   ("T4", 70_000), ("T5", 60_000), ("T6", 50_000), ("DUST", 500)):
        row = {"venue": "tradecraft", "pair": f"CC/{k}", "tvl_usd": float(tvl), "volume_24h_usd": 1000.0,
               "fee": 0.003, "fee_apr": 0.01}
        if k == "MOD":
            row["not_trading_since"] = T - 7200
        lp.append(row)
    d["lp"]["pools"] = lp
    d["lp"]["other_pools"] = [{"venue": "tradecraft", "pair": "MOD/T1", "reason": "pairs two tokens, not CC",
                               "tvl_usd": 40_000.0}]
    d["tokens"]["tokens"] += [{"symbol": k, "key": k, "price_usd": v, "venues": {"tradecraft": {"liquidity_usd": 1.0}}}
                              for k, v in tokens.items()]
    for t in d["tokens"]["tokens"]:
        t.setdefault("price_usd", {"USDCX": 1.0, "CBTC": 58_000.0}.get(t["key"]))
    d["tokens"]["tokens"][0]["image"] = "https://example.org/usdcx.png"
    d["summary"]["cc_image"] = "https://example.org/cc.png"
    canborsa = [{"venue": "canborsa", "symbol": f"{b.lower()}/usdcx", "base": b, "quote": "USDCx", "last": 1.0,
                 "mark": None, "index": None, "basis": 0.002, "funding_rate": 1e-5, "open_interest_usd": None,
                 "turnover_24h_usd": None, "bid": 0.99, "ask": 1.01, "spread_bps": 6.0, "depth_1pct_usd": None,
                 "funding_interval_s": 3600, "funding_rate_1h": 1e-5} for b in ("BTC", "ETH", "CC")]
    for m_ in d["perps"]["markets"]:
        if m_["venue"] == "ekiden":
            m_.update(funding_rate=2.08e-06, funding_interval_s=600, funding_rate_1h=1.25e-05, bid=0.99, ask=1.01,
                      depth_1pct_usd=100_000.0)
    d["perps"]["markets"] += canborsa
    days = [END - (7 - n) * DAY for n in range(8)]  # 29 Sep to 6 Oct
    d["days"] = {
        "temple": {str(x): {"usd": 31e6 + n, "t": x + DAY + 7 * 3600,
                            "markets": {"CBTC/USDCx": 28e6, "CC/USDCx": 3e6 + n}} for n, x in enumerate(days)},
        "cantex": {str(x): {"usd": 4e6, "cc": 4e6 / CC, "t": x + DAY + 7 * 3600} for x in days}}
    hours = [x + DAY + 600 for x in days]  # our first hourly reading after each midnight
    d["history"] = {
        "daily": {"tradecraft": {"source": "tradecraft", "t": T, "points": [[x, 200_000.0] for x in days[-5:]]}},
        "hourly": {"t": hours, "venues": {"ekiden": {"perp_volume": [280_000.0] * 8},
                                          "rocky": {"perp_volume": [4.6e6] * 8, "spot_volume": [2.8e6] * 8}}},
        "market_days": {
            "tradecraft": {"source": "tradecraft", "t": T,
                           "days": {str(x): {"CC/USDCx": 150_000.0, "CC/T1": 50_000.0} for x in days[-3:]}},
            "cantex": {"source": "venue_24h", "t": T,  # its per-pool counters: another record than its own day
                       "days": {str(x): {"CC/USDCx": 3e6, "CC/EDELx": 0.6e6} for x in days}}}}
    # the published volume ledger, as the weekly job wrote it from those records (api/v1/volume.json)
    d["ledger"] = vo.volume_ledger.build(d["history"], d["days"], T, vp.VENUES)
    return d


def _ov_build(tmp_path, d=None, failed=None) -> dict[str, str]:
    d = d or ov_data()
    vp.build(tmp_path, d, T, failed=failed)
    return {p.parent.name: p.read_text() for p in (tmp_path / "venues").glob("*/index.html")}


def _ovdata(page: str) -> dict:
    return json.loads(re.search(r'<script type="application/json" id="ovdata">(.*?)</script>', page, re.S)
                      .group(1).replace("<\\/", "</"))


def _section(page: str) -> str:
    return page.split('<section class="block ov" id="overview">', 1)[1].split("</section>", 1)[0]


def _h2(page: str) -> list[str]:
    return re.findall(r"<h2>(.*?)</h2>", page.split("<main", 1)[1])


def test_every_venue_page_has_the_overview_in_place_of_the_stats_row_and_keeps_every_section(tmp_path):
    """The founder's condition (30 Nov 2026): Share, Right now, History, best price, Tokens, Pools and How
    we track all stay below the Overview; only the stats row goes."""
    pytest.importorskip("PIL")
    d = ov_data()
    pages = _ov_build(tmp_path, d)
    facts = vp.page_facts(d, T)
    assert set(pages) == {"temple", "cantex", "tradecraft", "rocky", "ekiden", "oneswap", "pool-party", "canborsa"}
    for slug, page in pages.items():
        f = facts[slug]
        head = vp.headline(f)
        old = vp.venue_page(f, head, T, T)  # the page as it was: the stats row, no Overview (cards drawn at T)
        assert 'id="overview"' in page and '<div class="stats">' not in page, slug
        assert 'id="overview"' not in old and '<div class="stats">' in old
        assert _h2(page) == ["Overview"] + _h2(old), slug  # every section, in its order
        # every section's own content is the same as before the Overview
        assert page.split(f"<h2>Share {f['name']}</h2>", 1)[1].split("<footer", 1)[0] == \
            old.split(f"<h2>Share {f['name']}</h2>", 1)[1].split("<footer", 1)[0], slug
        # the page's title, card and structured data are untouched
        assert page.split("<style>", 1)[0] == old.split("<style>", 1)[0]
        assert _ovdata(page)["t"] == T and _ovdata(page)["slug"] == slug


def test_a_book_venues_overview(tmp_path):
    pytest.importorskip("PIL")
    d = ov_data()
    page = _ov_build(tmp_path, d)["temple"]
    ov = _section(page)
    data_ = _ovdata(page)
    sp = data_["spot"]
    # the headline row: five figures, measured the same way on every venue
    labels = re.findall(r'<div class="k">(.*?)</div>', ov)[:5]
    assert labels == ["Spot volume, 24h", "Spot volume, 7 days", "Depth within 1% of mid", "Markets $1K+ deep",
                      "Share of spot volume, 24h"]
    assert sp["volume_24h"] == 34_000_000 and "$34M" in ov
    # seven closed UTC days, the volume ledger's own figure for the same days
    assert sp["days_7d"] == [END - (6 - n) * DAY for n in range(7)]
    assert sp["volume_7d"] == pytest.approx(sum(31e6 + n for n in range(1, 8)))
    rows = vo.volume_ledger.venue_days(d["history"], d["days"], "temple", sp["days_7d"])
    assert sp["volume_7d"] == pytest.approx(sum(r["usd"] for r in rows))
    # depth: dollars resting within 1% of each book's own mid, both sides
    cbtc = vo.book_stats(d["pools"]["books"]["CBTC"]["CBTC/USDCx"])
    assert cbtc["mid"] == 58005 and cbtc["depth1"] == pytest.approx(58000 * 2 + 57500 + 58010 * 1.5)
    books = [vo.book_stats(b) for mk in d["pools"]["books"].values() for b in mk.values() if b["venue"] == "temple"]
    assert sp["depth_1pct"] == pytest.approx(sum(b["depth1"] for b in books))
    assert (sp["markets_1k"], sp["markets"]) == (6, 7)  # SBC holds under $1K within 1%
    assert sp["share"] == pytest.approx(34_000_000 / 41_002_600) and "#1 of 5 with a 24h figure" in ov
    # liquidity by token: the depth split by what rests, adding up to it; USDCx in the neutral ink
    split = data_["split"]
    assert sum(split["parts"].values()) == pytest.approx(split["total"]) == pytest.approx(sp["depth_1pct"])
    assert split["parts"]["USDCx"] == pytest.approx(sum(b["depth1_bids"] for b in books))
    assert '<i class="tu"' in ov and "Not Temple&#x27;s TVL" in ov
    # the chart stacks by market: eight days split by market in Temple's own record
    assert "Daily volume by market" in ov and '<div class="vleg">' in ov and "Split by market from" in ov
    # six cards, the seventh book in the table; a book with no 24h figure says so
    assert ov.count('<article class="mcard') == 6 and "1 more market" in ov
    assert "none in Temple&#x27;s 24h report" in ov  # SBC/USDCx: in no 24h report
    card = ov.split('<article class="mcard', 2)[1]
    for part in ("USDCx mid", "Bid ", "ask ", '<svg class="sil"', "Spread", "Within 1% of mid", "Within 0.5% of mid",
                 "Cost of a $1K trade", "24h volume"):
        assert part in card, part
    assert "taker fee (2.5 bp) in" in ov and "No network fee per trade on Temple: Temple settles" in ov
    assert "Books are read with our Temple account key" in ov
    assert "anyone can check them" in ov and "cannot be checked" not in ov  # its public route gives the same books (30 Dec 2026)


def test_temples_page_says_of_its_books_what_its_row_says_this_tick(tmp_path):
    """The page is built from the files: what was held against the public route reaches it in the row's own note (31 Dec 2026)."""
    pytest.importorskip("PIL")
    for how, says in (("account key", "account key. Temple also gives its books"),
                      ("account key, some held against its public route", "account key, and some of them were held at this reading"),
                      ("account key, held against its public route", "account key and held at this reading against the same books")):
        d = ov_data()
        next(x for x in d["venues"]["venues"] if x["id"] == "temple")["note"] = f"Order books from Temple's API ({how}); settled volume per market."
        page = _ov_build(tmp_path, d)["temple"]
        assert f"Books are read with our Temple {says}" in _section(page) and f"Order books from Temple&#x27;s API ({how})." in page


def test_a_cross_book_not_read_is_listed_as_not_read_and_its_depth_called_low(tmp_path):
    pytest.importorskip("PIL")
    ov = _section(_ov_build(tmp_path)["rocky"])
    row = ov.split("<b>EXAU/CBTC</b>", 1)[1].split("</tr>", 1)[0]  # no eXAU in this fixture's tokens.json
    assert row.count("book not read") == 4 and "$65K" in row
    assert "not read: the depth and the depth by token here leave it out, so they read low" in ov


def test_a_pool_venues_overview_in_colour(tmp_path):
    """The founder's change of 30 Nov 2026, after the dark mockup: pool cards in colour that means
    something: each token's mark (and logo where the site has one) in the colour it has in the split
    bar, the pool's two sides in those colours, its price against ours by size and sign, the cost on a
    quiet scale, not trading marked."""
    pytest.importorskip("PIL")
    d = ov_data()
    page = _ov_build(tmp_path, d)["tradecraft"]
    ov = _section(page)
    sp = _ovdata(page)["spot"]
    # one rule on every venue page (1 Dec 2026): markets with $1K or more within 1% of mid; a pool not trading
    # has no depth and is counted among the markets, not among the deep ones
    assert re.findall(r'<div class="k">(.*?)</div>', ov)[3] == "Markets $1K+ deep"
    live = [p for p in d["lp"]["pools"] + d["lp"]["other_pools"]
            if p["venue"] == "tradecraft" and not p.get("not_trading_since")]
    assert sp["markets"] == 10
    assert sp["markets_1k"] == sum(1 for p in live if p["tvl_usd"] * vo.AMM >= 1000)
    assert sp["depth_1pct"] == pytest.approx(sum(p["tvl_usd"] for p in live) * vo.AMM)
    # six cards: the largest that trade, the one not trading after them, in the table
    cards = re.findall(r'<article class="mcard[^"]*">\s*<header>(.*?)</header>', ov, re.S)
    names = [re.search(r"<b>(.*?)</b>", c).group(1) for c in cards]
    assert names == ["CC/USDCx", "CC/T1", "CC/T2", "CC/T3", "CC/T4", "CC/T5"]
    table = ov.split('<div class="panel mrest">', 1)[1]
    assert [re.sub("<.*?>", "", x) for x in re.findall(r'<td class="l"><i[^>]*></i><b>(.*?)</b>', table)] == \
        ["CC/T6", "MOD/T1", "CC/MOD"]
    assert "not trading" in table and '<span title="CC/DUST">1 pool under $1K ($500 in all)</span> are counted' in ov
    # one colour per token across the bar, the marks and the reserves bars
    chips = dict(re.findall(r'<span class="tk"><i class="(s\d|tu|to)"></i><b>([^<]+)</b>', ov))
    slot = {v: k for k, v in chips.items()}
    assert slot["CC"] == "s1"  # CC first: one side of every CC pool
    t1 = next(c for c in ov.split("<article")[1:] if "<b>CC/T1</b>" in c)
    assert f'<i class="sw {slot["T1"]}"></i>' in t1 and f'<i class="{slot["CC"]}" style="width:' in t1
    assert f'<i class="{slot["T1"]}" style="width:' in t1  # the reserves bar's two sides
    # the gap: +2% bold in the up colour, -0.5% in the down colour, in line in grey
    assert '<span class="gup gb">+200.0 bp</span>' in t1
    t2 = next(c for c in ov.split("<article")[1:] if "<b>CC/T2</b>" in c)
    assert '<span class="gdn">−50.0 bp</span>' in t2
    usd = next(c for c in ov.split("<article")[1:] if "<b>CC/USDCx</b>" in c)
    assert '<span class="gq">+0.0 bp</span>' in usd and 'class="tlogo" src="https://example.org/usdcx.png"' in usd
    # the cost of $1K on a quiet scale: green when cheap, grey when dear, never red
    assert re.search(r'<span class="(clo|chi|)">\d+\.\d bp</span> <span class="muted">each way</span>', usd)
    assert 'class="chi"' in ov or 'class="clo"' in ov
    # the two-token pool: its price in its own tokens, its card's figures from its reserves
    row = table.split("MOD/T1", 1)[1].split("</tr>", 1)[0]
    assert "20.0K MOD, 10.0K T1" in row
    # not trading: flagged, its bar grey, out of every price
    mod = vo.pool_entry("cc", next(p for p in d["lp"]["pools"] if p["pair"] == "CC/MOD"),
                        ("cc", d["pools"]["pools"]["MOD"]["tradecraft"]), {"MOD": 1.0}, CC)
    html_ = vo.pool_card(mod, {"img": {}, "sym": {}}, {"MOD": 2}, "n/a")
    assert "not trading since" in html_ and 'class="tn"' in html_ and "left out of every price" in html_
    assert "Not a TVL Tradecraft reports" in ov and "No network fee per swap on Tradecraft: our own trades" in ov


def test_six_cards_at_most_the_rest_in_one_table(tmp_path):
    pytest.importorskip("PIL")
    counts = {}
    for slug, page in _ov_build(tmp_path).items():
        grids = _section(page).split('<div class="mgrid">')[1:]
        # a grid's cards run until the next heading or panel
        counts[slug] = [re.split(r'<h3 class="mh|<div class="panel', g, maxsplit=1)[0].count("<article") for g in grids]
        assert all(n <= vo.CARDS for n in counts[slug]), slug
    assert counts["temple"] == [6] and counts["tradecraft"] == [6]  # seven books, ten pools: the rest in a table
    assert counts["rocky"] == [1, 2] and counts["ekiden"] == [3]


def test_a_perps_venues_overview_and_its_empty_states(tmp_path):
    pytest.importorskip("PIL")
    pages = _ov_build(tmp_path)
    ek = _section(pages["ekiden"])
    assert re.findall(r'<div class="k">(.*?)</div>', ek)[:5] == [
        "Perps volume, 24h", "Open interest", "Depth within 1% of mid", "Markets trading $1K+",
        "Share of perps volume, 24h"]
    # open interest by market, funding with its own period and the hour, the daily chart from our readings
    assert "Open interest by market" in ek and "BTC/USDCx" in ek
    assert "per 10 min" in ek and "an hour)" in ek and "every 10 minutes" in ek
    assert "Daily perps volume" in ek and "just after each midnight UTC" in ek and '<svg class="vchart' in ek
    assert _ovdata(pages["ekiden"])["perps"]["open_interest"] == 52_000
    # Canborsa publishes no 24h volume and no open interest: unknown in words, never $0
    cb = _section(pages["canborsa"])
    assert "not published" in cb and "$25.6M over 30 days, its own figure" in cb
    assert "Canborsa publishes no open interest we can read" in cb
    assert "Canborsa publishes no 24-hour volume, so there is no daily record to draw" in cb
    assert "Perp markets we read" in cb and "$0" not in cb
    assert "an hour" in cb and "per 10 min" not in cb
    perps = _ovdata(pages["canborsa"])["perps"]
    assert perps["volume_24h"] is None and perps["open_interest"] is None and perps["share"] is None
    # Rocky: its spot Overview and its perps under it, both measured the same way as everywhere
    rk = _section(pages["rocky"])
    assert "Spot volume, 24h" in rk and "Perpetuals" in rk and "Perps volume, 24h" in rk
    assert "Rocky publishes no open interest we can read" in rk


def test_unknown_is_shown_as_unknown_never_zero(tmp_path):
    pytest.importorskip("PIL")
    page = _ov_build(tmp_path)["oneswap"]
    ov = _section(page)
    tiles = re.findall(r'<div class="stat"><div class="k">(.*?)</div><div class="v num( unk)?">(.*?)</div>'
                       r'<div class="n">(.*?)</div>', ov)
    got = {k: (v, n) for k, _, v, n in tiles}
    # its volume is read since 30 Dec 2026; here the read failed
    assert got["Spot volume, 24h"] == ("unknown", "not read in the last hour")
    assert got["Spot volume, 7 days"][0] == got["Share of spot volume, 24h"][0] == "unknown"
    assert "OneSwap&#x27;s volume could not be read, and no day of it is on record" in ov
    assert "publishes no volume" not in ov
    sp = _ovdata(page)["spot"]
    assert sp["volume_24h"] is None and sp["volume_7d"] is None and sp["share"] is None
    # nothing published as 0 that is not known
    assert not re.search(r'<div class="v num[^"]*">\$0(\.00)?</div>', ov)


def test_the_daily_chart_stacks_by_market_once_enough_days_are_kept(tmp_path):
    pytest.importorskip("PIL")
    pages = _ov_build(tmp_path)
    # Tradecraft: three days split by pool so far: venue totals, and the line says when it stacks
    tc = _section(pages["tradecraft"])
    assert "<h3>Daily volume</h3>" in tc and "(3 days so far)" in tc and "once 7 days are held" in tc
    # Cantex: its per-pool counters are another record than its own day figure: drawn as shares
    cx = _section(pages["cantex"])
    assert "Daily volume by market" in cx and "Days split by share" in cx
    chart = json.loads(re.search(r"const OV = (\{.*?\});\n", pages["cantex"], re.S).group(1))
    day = chart["vs"]["ranges"]["vs7D"][-1]
    assert day["usd"] == 4e6 and sum(day["parts"].values()) == pytest.approx(4e6)
    assert day["shares"]["CC/USDCx"] == pytest.approx(3 / 3.6)
    # Temple: eight days from its own per-market record add up to the day's figure, in dollars
    tchart = json.loads(re.search(r"const OV = (\{.*?\});\n", pages["temple"], re.S).group(1))
    last = tchart["vs"]["ranges"]["vs7D"][-1]
    assert last["shares"] is None and sum(last["parts"].values()) == pytest.approx(last["usd"])


def test_an_overview_that_fails_leaves_its_page_with_the_stats_row_and_is_named(tmp_path, monkeypatch):
    pytest.importorskip("PIL")
    real = vo.section

    def fail_on_temple(slug, f, ctx):
        if slug == "temple":
            raise ValueError("a bad book")
        return real(slug, f, ctx)
    monkeypatch.setattr(vo, "section", fail_on_temple)
    failed: list[str] = []
    pages = _ov_build(tmp_path, failed=failed)
    assert failed == ["overview:temple"]
    assert '<div class="stats">' in pages["temple"] and 'id="overview"' not in pages["temple"]
    assert 'id="overview"' in pages["cantex"]
    # what every venue's needs failing: every page keeps the stats row, the build goes on
    monkeypatch.setattr(vo, "context", lambda *a: 1 / 0)
    failed = []
    pages = _ov_build(tmp_path / "b", failed=failed)
    assert failed == ["overview"] and all('<div class="stats">' in p for p in pages.values())


def test_market_days_are_kept_per_venue(tmp_path):
    day = 1791331200  # 7 Oct 2026
    full = [(day + 3600 * k, 2.0) for k in range(24)]
    days = vhist.hourly_to_days([full, full[:12]])
    assert days == [[day, 72.0]]
    assert vhist.pool_days([full, full[:12]], ["CC/USDCx", "CC/T1"], days) == {day: {"CC/USDCx": 48.0, "CC/T1": 24.0}}
    st: dict = {}
    vhist.set_market_days(st, "tradecraft", "tradecraft", {day: {"CC/USDCx": 48.0, "CC/T1": 0.0}}, day + DAY)
    vhist.set_market_days(st, "tradecraft", "tradecraft", {day: {"CC/T1": 24.0}}, day + DAY)
    assert st["market_days"]["tradecraft"]["days"] == {str(day): {"CC/USDCx": 48.0, "CC/T1": 24.0}}
    # the first reading after midnight, once, for the day that closed; none later in the day
    assert vhist.record_market_readings(st, day + DAY + 600, {"kora": {"CBTC-USDCx": 5.0, "CC-USDCx": 0}}) == ["kora"]
    assert vhist.record_market_readings(st, day + DAY + 1200, {"kora": {"CBTC-USDCx": 9.0}}) == []
    assert vhist.record_market_readings(st, day + DAY + 7200, {"cantex": {"CC/USDCx": 1.0}}) == []
    assert st["market_days"]["kora"] == {"days": {str(day): {"CBTC-USDCx": 5.0}}, "source": "venue_24h",
                                         "t": day + DAY + 600}
    # the ledger gives them as a day's split where they are the record its figure came from
    hist = {**st, "hourly": {"t": [day + DAY + 600], "venues": {"kora": {"spot_volume": [5.0]}}},
            "daily": {"tradecraft": {"source": "tradecraft", "t": day + 2 * DAY, "points": [[day, 72.0]]}}}
    (k,) = vo.volume_ledger.venue_days(hist, {}, "kora", [day])
    (t,) = vo.volume_ledger.venue_days(hist, {}, "tradecraft", [day])
    assert k["markets_usd"] == {"CBTC-USDCx": 5.0} and t["markets_usd"] == {"CC/T1": 24.0, "CC/USDCx": 48.0}
    hist["market_days"]["cantex"] = {"source": "venue_24h", "days": {str(day): {"CC/USDCx": 1.0}}}
    (c,) = vo.volume_ledger.venue_days(hist, {"cantex": {str(day): {"usd": 2.0, "t": day}}}, "cantex", [day])
    assert "markets_usd" not in c  # another record than its own day figure


def test_the_collector_names_pools_and_reads_markets_as_the_api_writes_them():
    import collect
    from types import SimpleNamespace as NS
    assert collect._tc_pool_name(NS(token_a="USDCx", token_b="CC")) == "CC/USDCx"
    assert collect._tc_pool_name(NS(token_a="MOD", token_b="cSOL")) == "MOD/cSOL"
    venues = {"venues": [{"id": "kora", "status": "priced", "markets_24h_usd": {"CBTC-USDCx": 1.0}},
                         {"id": "temple", "status": "priced", "markets_24h_usd": {"CBTC/USDCx": 2.0}}]}
    lp = {"pools": [{"venue": "cantex", "pair": "CC/USDCx", "volume_24h_usd": 3.0},
                    {"venue": "cantex", "pair": "CC/X", "volume_24h_usd": None},
                    {"venue": "tradecraft", "pair": "CC/USDCx", "volume_24h_usd": 4.0}]}
    assert collect._market_readings(venues, lp) == {"kora": {"CBTC-USDCx": 1.0}, "cantex": {"CC/USDCx": 3.0}}


def test_the_overview_says_nothing_banned_and_names_no_other_venue(tmp_path):
    pytest.importorskip("PIL")
    names = {v["slug"]: v["name"] for v in vp.VENUES}
    for slug, page in _ov_build(tmp_path).items():
        p = _Text()
        p.feed(_section(page) + "</section>")
        text = " ".join(p.parts)
        assert not any(b in text for b in BANNED), slug
        others = [n for s, n in names.items() if s != slug]
        assert not any(re.search(rf"\b{re.escape(n)}\b", text) for n in others), (slug, text[:300])
        assert "TVL" not in text.replace("Not a TVL", "").replace("TVL, which is not public", "").replace(
            "Not TVL", ""), slug


def test_the_seven_days_and_the_recent_bars_are_the_published_ledgers_at_any_hour(tmp_path):
    """30 Nov 2026, a real tick on the server: worked out from the day records every tick, Temple's seven
    days read $108.9M on its page while api/v1/volume.json said $109.4M (the tick had no venue day records,
    so the figure quietly fell back to our midnight readings; and between the weekly job's runs records are
    revised and read anyway). The page now shows the published ledger's figure for the same days, says
    which ledger, and its last seven bars add up to it."""
    pytest.importorskip("PIL")
    d = ov_data()
    ledger = d["ledger"]
    rows = {x["slug"]: x for x in ledger["venues"]}
    want = sum(r["usd"] for r in rows["temple"]["days"][-7:])
    # the records are revised after the ledger was written, and the venues' own records go missing
    revised = json.loads(json.dumps(d))
    for x in revised["days"]["temple"].values():
        x["usd"] += 500_000
    revised["days"].pop("cantex")
    pages = _ov_build(tmp_path, revised)
    page = pages["temple"]
    sp = _ovdata(page)["spot"]
    assert sp["volume_7d"] == want and sp["ledger_t"] == ledger["t"]
    assert sp["days_7d"] == [x["t"] for x in ledger["by_day"][-7:]]
    assert "6 Oct; daily totals published 7 Oct 13:43 UTC" in _section(page)
    chart = json.loads(re.search(r"const OV = (\{.*?\});\n", page, re.S).group(1))
    assert sum(x["usd"] for x in chart["vs"]["ranges"]["vs7D"]) == pytest.approx(want)
    cx = _ovdata(pages["cantex"])["spot"]  # its own records gone from this build: still the ledger's figure
    assert cx["volume_7d"] == sum(r["usd"] for r in rows["cantex"]["days"][-7:])
    # right after midnight UTC, before the 00:20 run: the same ledger, the same seven days, said as of when
    later = T - T % DAY + DAY + 300
    ctx = vo.context(revised, vp.facts(revised), later)
    s7 = vo.seven_days("temple", ctx)
    assert s7["usd"] == want and s7["days"] == sp["days_7d"] and ctx["end"] == END
    # a venue the ledger has no figure for on one of the days: unknown, never a sum of six
    short = json.loads(json.dumps(d))
    next(x for x in short["ledger"]["venues"] if x["slug"] == "temple")["days"][-1]["usd"] = None
    ctx = vo.context(short, vp.facts(short), T)
    assert vo.seven_days("temple", ctx)["usd"] is None and vo.seven_days("temple", ctx)["held"] == 6
    # built outside the web root, with no ledger: the ledger's way from the records, and it says so
    bare = json.loads(json.dumps(d))
    bare.pop("ledger")
    page = _ov_build(tmp_path / "bare", bare)["temple"]
    assert _ovdata(page)["spot"]["ledger_t"] is None and "no volume ledger read" in _section(page)



# === a venue not read: its kept page says so (30 Nov 2026, Pool Party: "Live", "$0.00", feed frozen 2 Nov) ===

def _pp_down(d: dict, stale: int | None = None) -> dict:
    d = json.loads(json.dumps(d))
    row = next(v for v in d["venues"]["venues"] if v["id"] == "poolparty")
    row["status"], row["volume_24h_usd"] = "down", None
    d["lp"]["pools"] = [p for p in d["lp"]["pools"] if p["venue"] != "poolparty"]
    if stale is not None:
        d["stale_feeds"] = {"poolparty": stale}
    return d


def _state(page: str) -> dict:
    import selfcheck as sc
    return sc.page_state(page)


def test_a_venue_whose_feed_stood_still_keeps_its_page_marked_not_read(tmp_path):
    pytest.importorskip("PIL")
    d = ov_data()
    next(v for v in d["venues"]["venues"] if v["id"] == "poolparty")["volume_24h_usd"] = 0.0  # a frozen feed's 0
    vp.build(tmp_path, d, T)
    path = tmp_path / "venues" / "pool-party" / "index.html"
    card = path.parent / "card.png"
    live = path.read_text()
    assert _state(live)["live"] and _state(live)["zero_volume"]  # the page of 30 Nov 2026, 18:03 UTC
    stale = T - 28 * DAY
    vp.build(tmp_path, _pp_down(d, stale), T + 3600, cards=False)
    page = path.read_text()
    assert _state(page) == {"live": False, "not_read": True, "zero_volume": False, "gaps": ""}
    head = page.split("<main", 1)[1].split("<section", 1)[0]
    assert '<span class="vst down">Not read</span>' in head and 'class="vbig' not in head  # no hero figure
    assert ("Pool Party&#x27;s public feed has stood still since 9 Sep 2026, 13:43 UTC, so we are not reading it. "
            "The figures below are from our last read, on 7 Oct 2026, 13:43 UTC, and are as old as its feed.") in head
    # nothing at the top or in the head claims a live figure
    meta = _Meta()
    meta.feed(page)
    assert meta.title == "Pool Party on Canton: not read right now | Canton Venues"
    assert all("$" not in (meta.meta[k] or "") and "Live" not in (meta.meta[k] or "")
               for k in ("description", "og:description", "twitter:description", "og:title", "twitter:title"))
    # the card is redrawn without a figure; the share text says the same
    assert f"card.png?v={T + 3600}" in meta.meta["og:image"]
    intent = parse_qs(urlparse(next(h for h in _links(page) if "intent/post" in h)).query)["text"][0]
    assert "$" not in intent and "Not read: its public feed has stood still since 9 Sep 2026" in intent
    # the figures of the last read stay, dated by the line above; a zero volume is shown as unknown
    assert 'id="overview"' in page and ">unknown</div>" in page
    # listed on the venues index, marked, with no figure
    idx = (tmp_path / "venues" / "index.html").read_text()
    row = idx.split('data-href="pool-party/"', 1)[1].split("</tr>", 1)[0]
    assert '<span class="vst down">Not read</span>' in row and "its public feed has not changed since 9 Sep 2026" in row
    assert "$" not in re.sub(r"<[^>]+>", "", row)
    # the next tick marks it the same way, the card is not redrawn
    vp.build(tmp_path, _pp_down(d, stale), T + 3900, cards=False)
    assert path.read_text() == page and f"card.png?v={T + 3600}" in path.read_text()


def test_a_venue_that_does_not_answer_says_since_its_last_read(tmp_path):
    pytest.importorskip("PIL")
    d = ov_data()
    vp.build(tmp_path, d, T)
    vp.build(tmp_path, _pp_down(d), T + 7200, cards=False, fresh={"poolparty": T + 3600})
    page = (tmp_path / "venues" / "pool-party" / "index.html").read_text()
    assert ("We have not been able to read Pool Party since 7 Oct 2026, 14:43 UTC. The figures below are from our "
            "last read, on 7 Oct 2026, 13:43 UTC.") in page
    assert _state(page)["not_read"] and not _state(page)["live"]
    # with no read time from the collector: the page's own, said once
    vp.build(tmp_path / "b", d, T)
    vp.build(tmp_path / "b", _pp_down(d), T + 7200, cards=False)
    page = (tmp_path / "b" / "venues" / "pool-party" / "index.html").read_text()
    assert ("We have not been able to read Pool Party since our last read, on 7 Oct 2026, 13:43 UTC. The figures "
            "below are from it.") in page


def test_a_market_of_a_venue_with_no_volume_figure_reads_unknown_not_none(tmp_path):
    """29 Dec 2026: Rocky's page, not read, still said "none in Rocky's 24h report" for each of its books."""
    pytest.importorskip("PIL")
    none = "none in Temple&#x27;s 24h report"
    d = ov_data()
    vp.build(tmp_path, d, T)
    path = tmp_path / "venues" / "temple" / "index.html"
    assert none in path.read_text()  # read, and its report leaves SBC/USDCx out
    gone = json.loads(json.dumps(d))
    gone["venues"]["venues"] = [{**v, "status": "unreachable"} if v["id"] == "temple" else v
                                for v in gone["venues"]["venues"]]
    vp.build(tmp_path, gone, T + 3600, cards=False)
    page = path.read_text()
    assert vp.NOT_READ_MARK in page and none not in page
    # read, but with no 24h figure at all
    blank = json.loads(json.dumps(d))
    row = next(v for v in blank["venues"]["venues"] if v["id"] == "temple")
    row["volume_24h_usd"] = None
    row.pop("markets_24h_usd", None)
    vp.build(tmp_path / "b", blank, T)
    page = (tmp_path / "b" / "venues" / "temple" / "index.html").read_text()
    assert vp.NOT_READ_MARK not in page and none not in page and '<dd class="none">unknown</dd>' in page


def test_a_venue_held_by_the_publish_guard_is_read_and_not_marked(tmp_path):
    pytest.importorskip("PIL")
    import publish_guard as pg
    g = pg.PublishGuard(tmp_path / "venues" / "published.json")
    d = ov_data()
    vp.build(tmp_path, d, T, guard=g)
    path = tmp_path / "venues" / "cantex" / "index.html"
    before = path.read_text()
    jump = json.loads(json.dumps(d))
    next(v for v in jump["venues"]["venues"] if v["id"] == "cantex")["volume_24h_usd"] = 40_000_000  # 10x in 5 min
    heads = vp.build(tmp_path, jump, T + 300, guard=g)
    assert "cantex" not in heads and path.read_text() == before  # held: its last good page, as it was
    assert _state(before)["live"] and not _state(before)["not_read"]
    idx = (tmp_path / "venues" / "index.html").read_text()
    assert "Not read" not in idx.split('data-href="cantex/"', 1)[1].split("</tr>", 1)[0]


def test_a_venue_read_again_has_its_normal_page_and_card_on_that_tick(tmp_path):
    pytest.importorskip("PIL")
    d = ov_data()
    vp.build(tmp_path, d, T)
    vp.build(tmp_path, _pp_down(d, T - 28 * DAY), T + 3600, cards=False)
    path = tmp_path / "venues" / "pool-party" / "index.html"
    assert vp.NOT_READ_MARK in path.read_text()
    vp.build(tmp_path, d, T + 3900, cards=False)  # read again, on a tick that draws no cards
    page = path.read_text()
    assert vp.NOT_READ_MARK not in page and _state(page)["live"] and 'id="overview"' in page
    assert f"card.png?v={T + 3900}" in page  # its figures' card, redrawn on that tick
    meta = _Meta()
    meta.feed(page)
    assert meta.title.startswith("Pool Party on Canton") and "not read" not in meta.title
    assert "Not read" not in (tmp_path / "venues" / "index.html").read_text()



def test_the_venues_index_ranks_every_row_by_its_place(tmp_path):
    """Live on 30 Nov 2026: Kora and Rocky ranked "1" on the venues index (their book-depth cell reused the rank)."""
    pytest.importorskip("PIL")
    vp.build(tmp_path, ov_data(), T)
    idx = (tmp_path / "venues" / "index.html").read_text()
    ranks = re.findall(r'<td class="l rank num">(\d*)</td>', idx)
    assert ranks == [str(k) for k in range(1, len(ranks) + 1)]


def test_a_daily_history_that_repeats_the_overviews_thirty_days_is_not_drawn_twice():
    # the Overview draws the last 30 days; History's daily chart only where it reaches 60 days back (1 Dec 2026)
    f = vp.facts(data())["temple"]
    short = [{"t": T - k * 86400, "usd": 10.0} for k in range(40)]
    long = [{"t": T - k * 86400, "usd": 10.0} for k in range(70)]
    assert vp.venue_series("temple", f, {}, short) == []
    assert vp.venue_series("temple", f, {}, long)[0]["kind"] == "daily"


def test_the_second_pools_table_is_fee_apr_only_not_the_overviews_reserves_again(tmp_path):
    pytest.importorskip("PIL")
    pages = _ov_build(tmp_path, ov_data())
    for slug, page in pages.items():
        assert "<h2>Pools</h2>" not in page, slug
    tc = pages["tradecraft"]
    if "<h2>Fee APR for liquidity providers</h2>" in tc:
        block = tc.split("<h2>Fee APR for liquidity providers</h2>", 1)[1].split("</section>", 1)[0]
        assert "Reserves" not in block and "Volume" not in block
