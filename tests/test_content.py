"""A competitor's content and organic growth (content.py)."""

from datetime import UTC, datetime

import pytest

from gtm_crawler.content import channels, content, content_type, topics

from .test_funnel import SITE, site_page

NOW = datetime(2026, 11, 14, tzinfo=UTC)


@pytest.mark.parametrize(
    ("path", "kind"),
    [("/blog/x", "blog"), ("/resources/whitepaper-2026", "whitepaper"), ("/webinars/q3", "webinar"),
     ("/customers/acme", "case_study"), ("/podcast/ep-4", "podcast"), ("/pricing", None)],
)  # fmt: skip
def test_content_type(path: str, kind: str | None) -> None:
    assert content_type(f"{SITE}{path}", None) == kind


def test_topics_count_repeated_words_without_stopwords() -> None:
    got = topics(["How to scale cold email", "Cold email templates", "Scale your SDR team"])
    assert ("cold email", 2) in got
    assert ("scale", 2) in got
    assert all(word not in ("how", "cold", "email") for word, _ in got)


def test_content_frequency_uses_page_dates_then_lastmod() -> None:
    dated = site_page(
        "/blog/cold-email",
        "<p>Post.</p>",
        head='<meta property="article:published_time" content="2026-10-01">',
    )
    sitemap = [(f"{SITE}/blog/cold-email", None),
               (f"{SITE}/blog/sdr-team", datetime(2026, 3, 1, tzinfo=UTC)),
               (f"{SITE}/blog/old-news", datetime(2025, 1, 1, tzinfo=UTC)),
               (f"{SITE}/webinars/q3", None)]  # fmt: skip
    got = content([dated], sitemap, NOW)
    assert got["by_type"]["value"] == {"blog": 3, "webinar": 1}
    assert got["published_90d"]["value"] == 1
    assert got["published_365d"]["value"] == 2
    assert got["last_published"]["value"] == "2026-10-01"


def test_content_finds_seo_pages_and_distribution() -> None:
    body = (
        '<a href="/hubspot-vs-rival">Rival vs HubSpot</a>'
        '<a href="https://www.youtube.com/@rival">YouTube</a>'
        '<form><input type="email" name="email"><button>Subscribe</button></form>'
    )
    feed = '<link rel="alternate" type="application/rss+xml" href="/feed">'
    home = site_page("/", body, head=feed)
    got = content([home], [(f"{SITE}/hubspot-vs-rival", None)], NOW)
    assert got["seo_pages"]["value"] == [f"{SITE}/hubspot-vs-rival"]
    assert got["distribution"]["value"] == ["RSS feed", "newsletter", "YouTube"]


def test_nothing_published_lately_is_an_inference_with_its_sample() -> None:
    sitemap = [(f"{SITE}/blog/old-news", datetime(2025, 1, 1, tzinfo=UTC)),
               (f"{SITE}/blog/undated", None)]  # fmt: skip
    got = content([], sitemap, NOW)
    assert got["published_90d"]["value"] == 0
    assert got["published_90d"]["status"] == "inferred"
    assert "1 of 2" in got["published_90d"]["note"]


def test_a_sitemap_stamping_one_date_on_everything_is_not_a_publishing_date() -> None:
    stamp = datetime(2026, 11, 10, tzinfo=UTC)
    sitemap = [(f"{SITE}/blog/post-{i}", stamp) for i in range(20)]
    sitemap.append((f"{SITE}/blog/other", datetime(2026, 9, 1, tzinfo=UTC)))
    got = content([], sitemap, NOW)
    assert got["by_type"]["value"] == {"blog": 21}
    assert got["published_90d"]["value"] == 1  # only the one dated on its own
    assert "same date" in got["published_90d"]["note"]


def test_seo_summary_is_a_short_analysis_not_links() -> None:
    sitemap = [(f"{SITE}/rival-vs-hubspot", None), (f"{SITE}/vs/apollo", None),
               (f"{SITE}/clay-alternative", None), (f"{SITE}/use-cases/recruiting", None),
               *((f"{SITE}/blog/cold-email-tips-{i}", datetime(2026, 10, i + 1, tzinfo=UTC))
                 for i in range(6)),
               (f"{SITE}/blog/cold-email-seqs", datetime(2026, 10, 20, tzinfo=UTC))]  # fmt: skip
    got = content([], sitemap, NOW)["seo_summary"]
    text = got["value"]
    assert got["status"] == "inferred"
    assert "http" not in text
    assert "3 comparison pages" in text
    assert all(n in text.lower() for n in ("hubspot", "apollo", "clay"))
    assert "rival" not in text.lower()  # not itself
    assert "1 use-case page" in text
    assert "7 posts in the last 90 days" in text
    assert "cold email" in text
    assert len(text) < 400


def test_a_build_stamp_on_under_half_the_sitemap_is_still_a_stamp() -> None:
    stamp = datetime(2026, 11, 14, tzinfo=UTC)
    sitemap = [(f"{SITE}/blog/s-{i}", stamp) for i in range(45)]
    sitemap += [(f"{SITE}/blog/old-{i}", datetime(2025, 1 + i % 12, 1 + i // 12, tzinfo=UTC))
                for i in range(55)]  # fmt: skip
    got = content([], sitemap, NOW)
    assert got["published_90d"]["value"] == 0


def test_seo_names_drop_filler_and_topics_drop_its_own_name() -> None:
    sitemap = [(f"{SITE}/blog/best-apollo-alternatives-2026", None),
               (f"{SITE}/blog/best-clay-alternative-for-gtm-teams", None),
               (f"{SITE}/blog/rival-tips", None), (f"{SITE}/blog/rival-guide", None)]  # fmt: skip
    got = content([], sitemap, NOW)
    text = got["seo_summary"]["value"]
    assert "(vs Apollo, Clay)" in text
    assert all(t != "rival" for t, _ in got["topics"]["value"] or [])


def test_topics_never_list_pieces_of_its_own_domain() -> None:
    site = "https://snov.io"
    sitemap = [(f"{site}/blog/snovio-io-tips", None), (f"{site}/blog/snovio-io-guide", None)]
    got = content([], sitemap, NOW)["topics"]
    words = {w for t, _ in got["value"] or [] for w in t.split()}
    assert not words & {"snov", "snovio", "io"}


def test_seo_summary_with_nothing_found_is_unavailable() -> None:
    assert content([], [], NOW)["seo_summary"]["status"] == "unavailable"


def test_content_traffic_is_always_unavailable() -> None:
    got = content([], [], NOW)
    assert got["traffic"]["status"] == "unavailable"
    assert "not public" in got["traffic"]["note"]


def test_channels_are_the_social_profiles_its_pages_link_to() -> None:
    home = site_page("/", '<a href="https://www.linkedin.com/company/rival">in</a>'
                          '<a href="https://instagram.com/rival">ig</a>')  # fmt: skip
    got = channels([home])
    assert got["platforms"]["value"] == ["Instagram", "LinkedIn"]
    assert got["profiles"]["value"] == {"Instagram": "https://instagram.com/rival",
                                        "LinkedIn": "https://www.linkedin.com/company/rival"}
    assert got["posts"]["status"] == "unavailable"


def test_channels_skip_share_buttons_and_read_subdomains_and_json_ld() -> None:
    json_ld = ('<script type="application/ld+json">{"@type": "Organization", "sameAs": '
               '["https://www.youtube.com/@Rival", "https://www.tiktok.com/@rival"]}</script>')
    home = site_page("/", '<a href="https://www.facebook.com/sharer.php?u=x">share</a>'
                          '<a href="https://twitter.com/intent/tweet?text=x">tweet</a>'
                          '<a href="https://uk.linkedin.com/company/rival">in</a>',
                     head=json_ld)  # fmt: skip
    got = channels([home])
    assert got["platforms"]["value"] == ["LinkedIn", "TikTok", "YouTube"]


def test_channels_with_no_profile_are_unavailable() -> None:
    got = channels([site_page("/", "<p>nothing</p>")])
    assert got["platforms"]["status"] == "unavailable"
    assert got["profiles"]["status"] == "unavailable"


def test_distribution_records_a_public_newsletter_archive() -> None:
    home = site_page("/", '<a href="https://us5.campaign-archive.com/home/?u=1&id=2">past</a>'
                          '<a href="https://rival.substack.com/">letters</a>')  # fmt: skip
    got = content([home], [], NOW)["distribution"]
    assert "newsletter archive" in got["value"]


def test_a_vs_page_between_two_ideas_is_not_a_competitor_comparison() -> None:
    junk = ["crm-vs-erp", "machine-learning-vs-deep-learning", "aeo-grader-vs-otterly",
            "brand-vs-performance-marketing", "certificate-vs-practical-skills-it-jobs"]
    sitemap = [(f"{SITE}/blog/{slug}", None) for slug in junk]
    sitemap += [(f"{SITE}/rival-vs-salesforce", None),
                (f"{SITE}/blog/rival-crm-vs-zoho-vs-an-endless-list-of-others", None)]
    text = content([], sitemap, NOW)["seo_summary"]["value"]
    assert "2 comparison pages (vs Salesforce, Zoho)" in text
    assert "erp" not in text.lower() and "otterly" not in text.lower()
