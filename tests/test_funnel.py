"""A competitor's website funnel and trust signals (funnel.py)."""

import pytest

from gtm_crawler.config import ParseSettings, UrlSettings
from gtm_crawler.funnel import SitePage, forms, funnel, homepage, page_kind, trust_signals
from gtm_crawler.parse import parse_page

SITE = "https://rival.example"


def site_page(path: str, body: str, head: str = "", duration: int = 200,
              size: int = 50_000) -> SitePage:  # fmt: skip
    html = f"<html><head><title>{path}</title>{head}</head><body>{body}</body></html>".encode()
    url = f"{SITE}{path}"
    page = parse_page(html, url, "text/html", ParseSettings(), UrlSettings())
    return SitePage(url, page, html, duration, size, None)


@pytest.mark.parametrize(
    ("path", "kind"),
    [("/", "home"), ("/pricing", "pricing"), ("/book-a-demo", "demo"), ("/signup", "signup"),
     ("/blog/x", "blog"), ("/rival-vs-acme", "comparison"), ("/contact", "contact"),
     ("/acme-alternative", "comparison"), ("/vs/acme", "comparison"),
     # Two other things compared (a tutorial), not the rival against someone.
     ("/python-vs-php", None), ("/blog/aws-vs-azure", "blog"),
     ("/customers/acme", "case_study"), ("/resources/ebook", "resources"), ("/about", None)],
)  # fmt: skip
def test_page_kind(path: str, kind: str | None) -> None:
    assert page_kind(f"{SITE}{path}", None) == kind


DEMO_FORM = """<form action="/submit"><h3>Book a demo</h3>
<input name="name"><input type="email" name="email"><input name="company">
<select name="size"><option>1-10</option></select><input type="hidden" name="utm">
<button type="submit">Book my demo</button></form>"""
NEWSLETTER = """<form><input type="email" name="email" placeholder="Your email">
<button>Subscribe</button></form>"""


def test_forms_count_visible_fields_and_guess_purpose() -> None:
    found = forms(f"<html><body>{DEMO_FORM}{NEWSLETTER}</body></html>".encode(), f"{SITE}/")
    assert [(f["purpose"], f["fields"]) for f in found] == [("demo", 4), ("newsletter", 1)]
    assert found[0]["quote"] == "Book my demo"


def test_funnel_finds_trial_demo_booking_and_journey() -> None:
    home = site_page("/", '<a href="/signup">Start free trial</a><a href="/demo">Book a demo</a>'
                          '<a href="/about">About</a>',
                     head='<meta name="viewport" content="width=device-width">')  # fmt: skip
    signup = site_page("/signup", "<form><input type='email' name='email'>"
                                  "<input type='password' name='pw'>"
                                  "<button>Start free trial</button></form>")  # fmt: skip
    demo = site_page("/demo", '<a href="https://calendly.com/rival/demo">Pick a time</a>')
    got = funnel([home, signup, demo])
    assert got["page_kinds"]["value"] == {"home": [f"{SITE}/"], "signup": [f"{SITE}/signup"],
                                          "demo": [f"{SITE}/demo"]}  # fmt: skip
    assert got["free_trial"]["value"] is True
    assert got["free_trial"]["citations"][0]["quote"] == "Start free trial"
    assert got["demo"]["value"] is True
    assert got["booking_tools"]["value"] == ["calendly.com"]
    assert got["journey"]["value"] == ["home", "signup", "signup"]
    assert got["primary_ctas"]["value"]["home"] == ["Start free trial", "Book a demo"]
    assert got["mobile_ready"]["value"] is True
    assert got["speed"]["value"] == {"median_ms": 200, "median_kb": 49}
    assert got["speed"]["note"].startswith("observed")


def test_funnel_with_no_pages_is_unavailable() -> None:
    got = funnel([])
    assert got and all(f["status"] == "unavailable" for f in got.values())


def test_trust_signals_find_soc2_and_testimonials() -> None:
    page = site_page("/", "<p>Trusted by 2,000 sales teams.</p><p>We are SOC 2 Type II "
                          "certified and GDPR compliant.</p><blockquote>“Rival cut our "
                          "reporting time in half,” says Jane, VP Sales.</blockquote>")  # fmt: skip
    got = trust_signals([page])
    assert got["certifications"]["value"] == ["SOC 2", "GDPR"]
    assert got["logos"]["citations"][0]["quote"] == "Trusted by 2,000 sales teams."
    assert len(got["testimonials"]["value"]) == 1
    assert got["awards"]["status"] == "unavailable"


def test_homepage_lists_sections_in_order_without_menus_or_footer() -> None:
    body = ("<nav><h2>Menu</h2></nav><h1>Enrich every lead</h1><p>Sub.</p>"
            "<h2>Trusted by 5,000 teams</h2><h2>Waterfall enrichment</h2><h3>Card</h3>"
            "<h2>What our customers say</h2><h2>Frequently asked questions</h2>"
            "<h2>Ready to grow? Get started</h2><footer><h2>Company</h2></footer>")  # fmt: skip
    got = homepage([site_page("/", body), site_page("/pricing", "<h1>Plans</h1>")])
    assert [s["kind"] for s in got["value"]] == ["hero", "logos", "features", "testimonials",
                                                  "faq", "cta"]  # fmt: skip
    assert got["value"][0]["heading"] == "Enrich every lead"
    assert got["citations"][0]["url"] == f"{SITE}/"
    assert homepage([site_page("/pricing", "<h1>Plans</h1>")])["status"] == "unavailable"
