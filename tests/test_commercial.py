"""A competitor's partners, marketplaces, offers, terms and releases (commercial.py)."""

from datetime import UTC, datetime, timedelta

from gtm_crawler.commercial import (
    COMMERCIAL_FACTS,
    commercial,
    distribution,
    offers,
    partnerships,
    recent_releases,
    terms,
)
from gtm_crawler.config import ParseSettings, UrlSettings
from gtm_crawler.pack import SitePage
from gtm_crawler.parse import parse_page

SITE = "https://rival.example"
NOW = datetime(2026, 11, 16, tzinfo=UTC)
MENU = '<nav><a href="/pricing">Pricing</a><a href="/blog">Blog</a></nav>'


def site_page(path: str, body: str) -> SitePage:
    html = f"<html><head><title>{path}</title></head><body>{MENU}{body}</body></html>".encode()
    url = f"{SITE}{path}"
    page = parse_page(html, url, "text/html", ParseSettings(), UrlSettings())
    return SitePage(url, page, html, 200, 50_000, None)


def test_partnerships_name_integration_entries_and_directory_logos_not_the_menu() -> None:
    site = [
        site_page("/", '<a href="/integrations/hubspot">HubSpot</a><p>Hello there.</p>'),
        site_page("/integrations", '<a href="/integrations/salesforce">Salesforce</a>'
                  '<img src="s.png" alt="Slack logo"><img src="x.png" alt="">'),
        site_page("/about", "<p>Become a partner and resell our platform.</p>"),
        site_page("/pricing", "<p>Plans</p>"),
    ]  # fmt: skip
    got = partnerships(site)
    assert got["partnerships"]["value"] == ["HubSpot", "Salesforce", "Slack"]
    assert "Pricing" not in got["partnerships"]["value"]
    assert got["partner_programme"]["value"] is True
    assert got["partner_programme"]["citations"][0]["url"] == f"{SITE}/about"


def test_partner_names_drop_image_words_urls_and_its_own_name() -> None:
    logos = "".join(f'<img src="x.png" alt="{a}">' for a in (
        "monday-logo-square", "Microsoft logomark", "AI-icon-new", "rival.example/integrations/x",
        "Rival", "Integration Collection image", "8x8"))  # fmt: skip
    got = partnerships([site_page("/integrations", logos)])["partnerships"]["value"]
    assert got == ["monday", "Microsoft", "8x8"]


def test_partnerships_absent_are_unavailable() -> None:
    got = partnerships([site_page("/", "<p>Nothing here.</p>")])
    assert got["partnerships"]["status"] == got["partner_programme"]["status"] == "unavailable"


def test_distribution_names_marketplace_listings_once() -> None:
    site = [site_page("/", '<a href="https://apps.shopify.com/rival">Shopify app</a>'
                      '<a href="https://www.apps.shopify.com/rival">Again</a>'
                      '<a href="https://chromewebstore.google.com/detail/x">Add to Chrome</a>'
                      '<a href="https://example.org/apps">Other</a>')]  # fmt: skip
    got = distribution(site)
    assert got["value"] == ["Shopify App Store", "Chrome Web Store"]
    assert distribution([site_page("/", "<p>x</p>")])["status"] == "unavailable"


def test_offers_read_selling_pages_not_articles() -> None:
    site = [
        site_page("/pricing", "<p>Pay yearly and save 20% on every plan.</p>"
                  "<p>Startup discount program for teams under 10.</p>"),
        site_page("/blog/promo-codes", "<p>Use promo code SAVE10 at other shops.</p>"),
    ]  # fmt: skip
    got = offers(site)
    assert got["value"] == ["annual or volume discount",
                            "group discount (student, military, nonprofit or startup)"]
    assert all(c["url"] == f"{SITE}/pricing" for c in got["citations"])
    assert "promo code" not in got["value"]


def test_terms_find_guarantees_and_contract_terms() -> None:
    site = [site_page("/pricing", "<p>No credit card required. Cancel anytime.</p>"
                      "<p>30-day money-back guarantee and a 99.9% uptime SLA.</p>")]  # fmt: skip
    got = terms(site)
    assert got["value"] == ["money-back guarantee", "cancel anytime", "no credit card required",
                            "uptime or SLA"]  # fmt: skip
    assert terms([site_page("/", "<p>Welcome.</p>")])["status"] == "unavailable"


def test_recent_releases_newest_first_within_180_days() -> None:
    sitemap = [(f"{SITE}/changelog/ai-agents", NOW - timedelta(days=5)),
               (f"{SITE}/changelog/new-crm-sync", NOW - timedelta(days=40)),
               (f"{SITE}/changelog/old-thing", NOW - timedelta(days=400)),
               (f"{SITE}/blog/post", NOW - timedelta(days=1))]  # fmt: skip
    got = recent_releases([], sitemap, NOW)
    assert got["value"] == ["ai agents", "new crm sync"]
    assert got["citations"][0]["quote"] == (NOW - timedelta(days=5)).date().isoformat()
    assert "2 release entries" in got["note"]
    stale = recent_releases([], sitemap[2:3], NOW)
    assert stale["status"] == "inferred" and stale["value"] == []
    assert recent_releases([], sitemap[3:], NOW)["status"] == "unavailable"
    same = [(f"{SITE}/release-notes/{i}", NOW - timedelta(days=i)) for i in (1, 2)]
    pages = [site_page(f"/release-notes/{i}", "<p>x</p>") for i in (1, 2)]
    pages = [SitePage(p.url, type(p.page)(**{**p.page.__dict__, "title": "Release notes"}),
                      p.html, 200, 1, None) for p in pages]  # fmt: skip
    assert recent_releases(pages, same, NOW)["value"] == ["Release notes"]


def test_commercial_with_no_pages_has_every_fact_unavailable() -> None:
    got = commercial([], [], NOW)
    assert {f: set(v) for f, v in got.items()} == {f: set(k) for f, k in COMMERCIAL_FACTS.items()}
    assert all(x["status"] == "unavailable" for v in got.values() for x in v.values())
