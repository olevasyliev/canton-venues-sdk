"""The about page (13.12): what Canton Venues is, in the brand's own voice, and no person named on the site."""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parents[1] / "examples" / "canton_venues"
sys.path.insert(0, str(HERE))

import about_page as ap  # noqa: E402
import venue_pages as vp  # noqa: E402

T = 1797160000


def test_about_says_what_is_measured_since_when_how_checked_and_who_pays():
    html = ap.page(T)
    for heading in ("What we measure, and since when", "How we check it", "Who pays for it", "Quote any figure", "Reach us"):
        assert f"<h2>{heading}</h2>" in html
    for name, _, since, _ in ap.FIGURES:
        assert f"<dt>{name}</dt>" in html and f"since {since}" in html
    assert '<link rel="canonical" href="https://cantonvenues.com/about/">' in html


def test_the_page_reads_without_scripts():
    """The two live parts (the trade, the last check) fill themselves in; without them the text still holds."""
    body = ap.page(T).split("<main", 1)[1].split("</main>", 1)[0]
    assert 'href="/#execution">Open the live comparison' in body and "opacity: 0" not in ap.PAGE_CSS


def test_no_person_is_named_and_no_grant_is_talked_about():
    pages = (ap.page(T), (HERE / "site" / "index.html").read_text(), (HERE / "site" / "llms.txt").read_text())
    for text in pages:
        assert "Oleksii" not in text and "Built by" not in text
    assert "grant" not in ap.page(T).lower() and "778" not in ap.page(T)


def test_every_page_links_the_about_page_and_deploy_writes_it():
    shell = vp._shell("x", "y", "https://cantonvenues.com/x/", None, "", T)
    assert 'href="/about/"' in shell and 'href="/about/"' in (HERE / "site" / "index.html").read_text()
    assert "about_page.py --out /var/www/canton-venues" in (HERE / "deploy" / "deploy.sh").read_text()
    assert "<loc>https://cantonvenues.com/about/</loc>" in vp.sitemap({}, T)


def test_kept_weekly_pages_lose_the_old_byline_and_nothing_else(tmp_path):
    old = "<h1>$156.1M</h1>" + ap.OLD_BYLINE + 'href="https://github.com/olevasyliev/canton-venues-sdk">SDK</a></p>'
    for rel in ("weekly", "weekly/2026-12-06"):
        (tmp_path / rel).mkdir(parents=True, exist_ok=True)
        (tmp_path / rel / "index.html").write_text(old)
    assert ap.renew_footers(tmp_path) == 2 and ap.renew_footers(tmp_path) == 0
    new = (tmp_path / "weekly" / "2026-12-06" / "index.html").read_text()
    assert new == old.replace(ap.OLD_BYLINE, ap.NEW_BYLINE) and "Oleksii" not in new
    assert ap.NEW_BYLINE in vp._shell("x", "y", "https://cantonvenues.com/x/", None, "", T)
