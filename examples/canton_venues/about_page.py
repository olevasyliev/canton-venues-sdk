"""The about page: what Canton Venues is, what it measures and since when, how the figures are checked and
who pays for it. It speaks as Canton Venues: no person is named here (the operator's name the law asks for
is on the privacy and terms pages).

Two things on it are live: the same $10,000 sale of Canton Coin on every venue (execution.json) and the
result of the last hourly quote check (quotecheck.json). The rest changes only with this file, so deploy
writes it once:

    python about_page.py --out /var/www/canton-venues
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from pathlib import Path

from venue_pages import SITE, _shell, _write, e

# what is measured: the figure, how it is made, the first day of our own record of it, how often it is read
FIGURES = [
    ("Best venue for a trade", "The same amount priced on every venue, at nine sizes from $100 to $2M, after pool fees, "
     "price impact and the venue's network fee.", "8 Oct 2026", "hourly"),
    ("Price", "Every venue's price for the token, each weighed by the dollars it can trade within 1% of that price.",
     "27 Oct 2026", "every 5 minutes"),
    ("Depth", "The dollars that trade within 1% of the market price, in order books and pools, bids and asks "
     "together. Full pool reserves are shown apart.", "27 Oct 2026", "every 5 minutes"),
    ("Cost of selling", "The share of its value a token keeps when it is sold for USDCx, and the largest sale that "
     "stays within 1%, 2% and 5%.", "27 Oct 2026", "every 5 minutes"),
    ("Volume", "Each venue's own figures, day by day. Where a second record of the same day exists the two are "
     "compared, and a gap over 5% is shown.", "6 Oct 2026", "daily"),
    ("Issued value", "The supply the issuer's registry publishes, at our price.", "4 Dec 2026", "hourly"),
]

PAGE_CSS = """
.about { padding-bottom: 12px; }
.about h1 { font-size: 40px; font-weight: 700; letter-spacing: -0.02em; line-height: 1.12; margin: 30px 0 0; }
.about .lead { font-size: 19px; line-height: 1.55; color: var(--text-2); margin: 16px 0 0; max-width: 62ch; text-wrap: pretty; }
.about section { display: grid; grid-template-columns: 270px minmax(0, 1fr); gap: 12px 64px; margin-top: 60px; }
.about h2 { font-size: 20px; font-weight: 700; letter-spacing: -0.01em; line-height: 1.3; margin: 0; text-wrap: balance; }
.about p, .about li { font-size: 15px; line-height: 1.6; color: var(--text-2); text-wrap: pretty; }
.about section p { margin: 0 0 14px; max-width: 68ch; }
.about section p:last-child { margin-bottom: 0; }
.about b { color: var(--text); font-weight: 600; }
/* one trade on every venue: the bar is what the trade returns out of $10,000 */
.about .trade { grid-template-columns: minmax(0, 1fr); margin-top: 40px; padding: 26px 28px 28px; background: var(--bg-2); border-radius: 16px; gap: 20px; }
.trade .say { font-size: 17px; font-weight: 600; color: var(--text); line-height: 1.45; margin: 0; max-width: none; }
.trade .say span { color: var(--text-2); font-weight: 400; }
.legs { display: grid; gap: 12px; }
.leg { display: grid; grid-template-columns: 96px minmax(0, 1fr) 150px; align-items: center; gap: 18px; font-size: 15px; }
.leg a { color: var(--text); font-weight: 600; }
.leg .bar { height: 14px; border-radius: 4px; background: var(--line-2); overflow: hidden; }
.leg .bar i { display: block; height: 100%; border-radius: 4px; background: var(--text-2); }
.leg.top .bar i { background: var(--accent); }
.leg .got { text-align: right; font-variant-numeric: tabular-nums; color: var(--text); font-weight: 600; white-space: nowrap; }
.leg .got small { display: block; font-size: 12px; font-weight: 400; color: var(--text-2); }
.trade .fine { font-size: 13px; margin: 0; max-width: none; }
/* what is measured */
.figs { display: grid; gap: 20px; margin: 0; }
.figs > div { display: grid; grid-template-columns: 180px minmax(0, 68ch) minmax(130px, 1fr); gap: 4px 32px; align-items: baseline; }
.figs dt { font-size: 15px; font-weight: 600; color: var(--text); }
.figs dd { margin: 0; font-size: 15px; line-height: 1.55; color: var(--text-2); text-wrap: pretty; }
.figs .since { font-size: 13px; white-space: nowrap; }
.figs .since span { display: block; }
.about .cite { font-size: 17px; font-weight: 600; color: var(--text); margin: 0 0 14px; user-select: all; }
@media (max-width: 900px) {
  .about section { grid-template-columns: minmax(0, 1fr); margin-top: 44px; }
  .figs > div { grid-template-columns: minmax(0, 1fr); }
  .figs .since span { display: inline; }
  .figs .since span::before { content: ", "; }
}
@media (max-width: 600px) {
  .about h1 { font-size: 30px; } .about .lead { font-size: 17px; }
  .about .trade { padding: 20px 18px 22px; }
  .leg { grid-template-columns: minmax(0, 1fr) auto; gap: 6px 14px; }
  .leg .bar { grid-column: 1 / -1; grid-row: 2; }
}
"""

JS = """
(function () {
  var NAMES = { temple: "Temple", kora: "Kora", edel: "Edel", rocky: "Rocky", cantex: "Cantex", tradecraft: "Tradecraft", oneswap: "OneSwap", poolparty: "Pool Party", supanova: "Supanova", cardiv: "Cardiv" };
  var SLUG = { poolparty: "pool-party" };
  function get(f) { return fetch("/api/v1/" + f).then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); }); }
  function clock(t) { return new Date(t * 1000).toISOString().slice(11, 16) + " UTC"; }
  function n(v) { return Math.round(v).toLocaleString("en-US"); }
  get("execution.json").then(function (d) {
    var p = d.pairs.filter(function (x) { return x.key === "USDCX"; })[0];
    var row = p.rows.filter(function (r) { return r.side === "sell" && r.size_usd === 10000; })[0];
    var legs = p.venues.map(function (v) {
      var part = (row.partial || {})[v], full = row.out_net[v];
      return { v: v, full: full != null, got: full != null ? full : part ? part.out_net : 0, part: part };
    }).filter(function (x) { return x.got > 0; }).sort(function (a, b) { return (b.full - a.full) || (b.got - a.got); });
    if (!legs.length) return;
    document.getElementById("legs").innerHTML = legs.map(function (x, i) {
      var w = Math.min(100, x.got / 100);
      return '<div class="leg' + (i ? "" : " top") + '"><a href="/venues/' + (SLUG[x.v] || x.v) + '/">' + (NAMES[x.v] || x.v) + '</a>' +
        '<div class="bar"><i style="width:' + w.toFixed(1) + '%"></i></div><div class="got">' + n(x.got) + " USDCx" +
        (x.full ? "" : "<small>takes $" + n(x.part.filled_usd) + " of it</small>") + "</div></div>";
    }).join("");
    document.getElementById("legst").textContent = "Read at " + clock(d.t) + ".";
  }).catch(function () {});
  get("quotecheck.json").then(function (d) {
    var of = 0, ok = 0;
    Object.keys(d.venues).forEach(function (k) { var v = d.venues[k]; if (v.checked) { of += v.checked; ok += v.agree; } });
    if (of) document.getElementById("lastcheck").textContent = " At " + clock(d.t) + " " + ok + " of " + of + " agreed.";
  }).catch(function () {});
})();
"""


def figures() -> str:
    return "\n".join(f'        <div><dt>{e(name)}</dt><dd>{e(how)}</dd><dd class="since">since {e(day)}<span>{e(often)}</span></dd></div>'
                     for name, how, day, often in FIGURES)


def page(t: int) -> str:
    body = f"""  <p class="crumbs"><a href="/">Canton Venues</a> / About</p>
  <article class="about">
    <h1>What is Canton Venues</h1>
    <p class="lead">An independent record of trading on the Canton Network. Every five minutes we read the order books and pools of the venues that publish them, and work out what a trade costs on each. Online since 2&nbsp;October&nbsp;2026.</p>

    <section class="trade" aria-label="One trade on every venue">
      <p class="say">Sell $10,000 of Canton Coin for USDCx, and this is what each venue returns after its fees. <span id="legst"></span></p>
      <div class="legs" id="legs"><p><a href="/#execution">Open the live comparison</a></p></div>
      <p class="fine">The same comparison runs for every token, in both directions, from $100 to $2M: <a href="/#execution">best execution</a>.</p>
    </section>

    <section id="measure">
      <h2>What we measure, and since when</h2>
      <dl class="figs">
{figures()}
      </dl>
    </section>

    <section id="checks">
      <h2>How we check it</h2>
      <div>
        <p><b>Against the venues themselves.</b> Every hour our pool prices are compared with the quotes Tradecraft, Cantex and OneSwap give for the same trades.<span id="lastcheck"></span> <a href="/api/v1/quotecheck.json">The last result</a> is public.</p>
        <p><b>On a record we cannot rewrite.</b> Each hour's check is also written to Arkiv, a public test network that refuses any change to an entry and keeps it for 30 days. <a href="/api/v1/arkiv.json">How to read it</a>.</p>
        <p><b>With the gaps showing.</b> A venue that stops publishing is marked as not read. A pool whose price has stood still is left out. A week with a hole in it says so.</p>
        <p><b>In the open.</b> The code that reads the venues and prices a trade is <a href="https://github.com/olevasyliev/canton-venues-sdk">on GitHub</a>, and the method is at the foot of every page.</p>
      </div>
    </section>

    <section id="independence">
      <h2>Who pays for it</h2>
      <div>
        <p>No venue, issuer or market maker pays for what is shown here, and none can buy a place. We do not execute trades, hold funds or earn from where you trade; links to venues carry no referral code.</p>
        <p>Canton Venues is not affiliated with the Canton Foundation, Digital Asset or any venue. Its income is meant to come from <a href="/pricing/">paid plans</a> for history, alerts and delivery. The open API stays free.</p>
      </div>
    </section>

    <section id="quote">
      <h2>Quote any figure</h2>
      <div>
        <p>Free, for any use, with the source named:</p>
        <p class="cite">Source: Canton Venues, cantonvenues.com</p>
        <p>Canton News has quoted our <a href="https://cantonnews.org/canton-roundup-splice-upgrade-clears-a-threshold-and-four-spot-venues-trade-124-4-million">weekly volume</a> and Canton Army <a href="https://x.com/CantonArmy/status/2130542941064352102">each venue's share of it</a>. The <a href="/weekly/">weekly card</a> always covers the last seven days; everything else is in the <a href="/build/">free API</a>.</p>
      </div>
    </section>

    <section id="write">
      <h2>Reach us</h2>
      <div>
        <p>If a figure about your venue or token looks wrong, <a href="/#contact">write to us</a>: we check it against your own feed and answer. News goes to <a href="https://x.com/cantonvenues">X</a> and the <a href="https://t.me/cantonvenues">Telegram channel</a>.</p>
      </div>
    </section>
  </article>"""
    html = _shell("What is Canton Venues: independent data on Canton trading | Canton Venues",
                  "An independent record of trading on the Canton Network: what is measured and since when, how each "
                  "figure is checked against the venues, and who pays for it.", f"{SITE}/about/", None, body, t, JS)
    html = html.replace("Every number on this page is in the open JSON API", "Every market number on this site is in the open JSON API", 1)
    return html.replace("</style>", PAGE_CSS + "</style>", 1)


# the footer line every page carried until 13 Dec 2026, and what stands in its place now (venue_pages._shell)
OLD_BYLINE = '<p>Built by <a href="https://github.com/olevasyliev">Oleksii</a> on <a '
NEW_BYLINE = '<p><a href="/about/">What is Canton Venues</a>. Built on <a '


def renew_footers(out: Path) -> int:
    """The weekly permalinks are written once and kept, so each still carries the footer of its day: the
    old byline in them is replaced, everything else on the page stays as it was published."""
    n = 0
    for path in sorted((out / "weekly").glob("**/index.html")):
        html = path.read_text()
        if OLD_BYLINE in html:
            _write(path, html.replace(OLD_BYLINE, NEW_BYLINE))
            n += 1
    return n


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", type=Path, required=True, help="the web root; writes <out>/about/index.html")
    args = ap.parse_args()
    _write(args.out / "about" / "index.html", page(int(datetime.now(UTC).timestamp())))
    if n := renew_footers(args.out):
        print(f"footer renewed on {n} weekly pages")


if __name__ == "__main__":
    main()
