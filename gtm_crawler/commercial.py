"""What a competitor sells through and on what terms (analysis.py, spec A and B): its
partners and integrations, the marketplaces it is listed on, the offers and commercial
terms its pages publish, and its recent product releases; rules only, over the pages
its crawl stored and its sitemap.

Negotiated prices and private discounts are not public: only what a page says is read.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from lxml import html as lxml_html

from .content import _slug_title, dated
from .funnel import _CTA, PAGE_KINDS, page_kind
from .pack import SitePage, cite, fact, unavailable

__all__ = ["COMMERCIAL_FACTS", "commercial", "distribution", "offers", "partnerships",
           "recent_releases", "terms"]  # fmt: skip

# A partner or integration directory, and one entry of it ("/integrations/hubspot").
_PARTNER_DIR = re.compile(r"/(?:partners?|integrations?|marketplace|apps|ecosystem|connectors?)"
                          r"(?:/|$)", re.I)  # fmt: skip
_PARTNER_ENTRY = re.compile(r"/(?:partners?|integrations?|apps|connectors?)/[^/]+/?$", re.I)
_PROGRAMME = re.compile(r"\b(become an? (?:\w+ )?partner|partner program(?:me)?|resellers?|"
                        r"affiliate program(?:me)?|referral program(?:me)?|"
                        r"(?:solutions?|agency|channel) partners?)\b", re.I)  # fmt: skip
# Where a listing lives: (name, host + path prefix), "www." dropped.
MARKETPLACES = (
    ("Shopify App Store", "apps.shopify.com"),
    ("Salesforce AppExchange", "appexchange.salesforce.com"),
    ("Atlassian Marketplace", "marketplace.atlassian.com"),
    ("AWS Marketplace", "aws.amazon.com/marketplace"),
    ("Azure Marketplace", "azuremarketplace.microsoft.com"),
    ("Microsoft AppSource", "appsource.microsoft.com"),
    ("Google Workspace Marketplace", "workspace.google.com/marketplace"),
    ("Google Cloud Marketplace", "console.cloud.google.com/marketplace"),
    ("Chrome Web Store", "chromewebstore.google.com"),
    ("Chrome Web Store", "chrome.google.com/webstore"),
    ("App Store", "apps.apple.com"),
    ("Google Play", "play.google.com/store"),
    ("HubSpot App Marketplace", "ecosystem.hubspot.com"),
    ("Slack Marketplace", "slack.com/apps"),
    ("Zapier", "zapier.com/apps"),
)  # fmt: skip
# Pages that sell, not articles about selling ("save 20% on ads" in a blog post).
_SELLING: set[str | None] = {"home", "pricing", "landing", "signup", "product", "demo",
                              "contact", None}  # fmt: skip
_NOT_ARTICLES: set[str | None] = {*PAGE_KINDS, None} - {"blog", "resources", "case_study",
                                                         "comparison"}  # fmt: skip
OFFER_KINDS = [
    ("annual or volume discount", r"\b(?:annual(?:ly)?|yearly|per year)\b.{0,40}"
                                  r"\b(?:save|get)\s+(?:up to\s+)?\d{1,2}\s?%|"
                                  r"\b(?:save|get)\s+(?:up to\s+)?\d{1,2}\s?%.{0,40}"
                                  r"\b(?:annual(?:ly)?|yearly|per year|volume|seats?)\b|"
                                  r"\bvolume (?:discount|pricing)\b|"
                                  r"\b(?:two|2|three|3) months free\b|"
                                  r"\bbilled annually\b.{0,40}\b(?:save|discount|free)\b"),
    ("percentage discount", r"\b\d{1,2}\s?% off\b"),
    ("promo code", r"\b(?:promo|coupon|discount) code\b"),
    ("limited-time offer", r"\blimited[- ]time\b|\blaunch (?:offer|deal|pricing)\b|"
                           r"\bblack friday\b|\bearly[- ]bird\b"),
    ("group discount (student, military, nonprofit or startup)",
     r"\b(?:startups?|non-?profits?|education(?:al)?|students?|military|veterans?|teachers?|"
     r"NGOs?) (?:discount|program(?:me)?|pricing|plan)s?\b|"
     r"\bdiscounts? for (?:startups|non-?profits|students|education|military|veterans|"
     r"teachers)\b"),
    # What consumer brands and shops offer. Not "offer free shipping": that is advice.
    ("free shipping", r"(?<!offer )(?<!offers )(?<!offering )"
                      r"\bfree (?:shipping|delivery|returns)\b"),
    ("bundle or multi-buy", r"\bbuy (?:one|1|two|2) get\b|\bBOGO\b|\bbundle (?:and|&) save\b|"
                            r"\bmix (?:and|&) match\b"),
    # "first Order" alone is contract wording: it needs a saving beside it.
    ("first-order discount", r"(?:%|\b(?:save|off|discount|free|deal)\b).{0,40}"
                             r"\b(?:first|1st) (?:order|purchase)\b|"
                             r"\b(?:first|1st) (?:order|purchase)\b.{0,40}"
                             r"(?:%|\b(?:save|off|discount|free|deal)\b)|"
                             r"\bwelcome (?:offer|discount)\b"),
    ("gift with purchase", r"\bfree gift\b|\bgift with (?:purchase|order)\b"),
    ("seasonal sale", r"\b(?:summer|winter|spring|holiday|clearance|flash|warehouse|end[- ]of[- ]"
                      r"season|cyber monday) sale\b|\bsale ends\b"),
    ("loyalty or referral reward", r"\b(?:loyalty|rewards?) (?:program(?:me)?|points|club)\b|"
                                   r"\brefer a friend\b"),
]  # fmt: skip
TERM_KINDS = [
    ("money-back guarantee", r"\bmoney[- ]back\b|\b\d+[- ]day (?:refund|guarantee)\b|"
                             r"\bfull refund\b|\brefund guarantee\b"),
    ("cancel anytime", r"\bcancel (?:at )?any ?time\b"),
    ("no credit card required", r"\bno credit card\b"),
    ("no long-term contract", r"\bno (?:long[- ]term )?contracts?\b|\bno commitments?\b|"
                              r"\bmonth[- ]to[- ]month\b"),
    ("annual contract", r"\bannual (?:contract|commitment)\b|\bminimum term\b"),
    ("uptime or SLA", r"\b\d{2}(?:\.\d+)?\s?% uptime\b|\bSLA\b|\bservice level agreement\b"),
    ("free onboarding or migration", r"\bfree (?:onboarding|migration|setup|implementation)\b"),
]  # fmt: skip
_RELEASES = re.compile(r"changelog|release-?notes|/releases?(?:/|$)|whats-?new|what-s-new|"
                       r"product-?updates|/updates?/[^/]+", re.I)  # fmt: skip
MAX_NAMES = 20
MAX_QUOTE = 300
MAX_CITED = 5
RELEASE_DAYS = 180
COMMERCIAL_FACTS = {"business": ("partnerships", "partner_programme", "distribution"),
                    "pricing": ("offers", "terms"), "product": ("recent_releases",)}  # fmt: skip


def _place(url: str) -> str:
    parts = urlsplit(url)
    return (parts.hostname or "").lower().removeprefix("www.") + parts.path.lower()


def _site_wide(site: list[SitePage]) -> set[str]:
    """Link words on at least half the pages: the site's menu and footer, not a name."""
    counts: dict[str, int] = {}
    for p in site:
        for text in {link.text.strip().casefold() for link in p.page.links}:
            counts[text] = counts.get(text, 0) + 1
    return {t for t, n in counts.items() if len(site) >= 4 and n >= len(site) / 2}


# Image-file words in logo alt text ("monday-logo-square", "Microsoft logomark").
_IMAGE_WORDS = re.compile(r"[-_ ]*\b(?:logo(?:mark|type)?|icon|image|img|square|new|svg|png|"
                          r"integration)\b", re.I)  # fmt: skip
_URLISH = re.compile(r"/|^https?:|\.[a-z]{2,4}$", re.I)
_GENERIC = frozenset("integration integrations collection partner partners app apps all more "
                     "view see marketplace directory ai".split())  # fmt: skip


def _name(text: str, own: str = "") -> str | None:
    """A partner's name from link or logo text; None for menu words, URLs, image-file
    words and the site's own name (``own``: its domain's first label)."""
    text = re.sub(r"\s+", " ", _IMAGE_WORDS.sub(" ", text)).strip(" -|·_")
    squashed = re.sub(r"[\s.\-]", "", text).casefold()
    if (len(text) < 3 or len(text.split()) > 4 or len(text) > 40 or _CTA.search(text)
            or _URLISH.search(text) or set(text.casefold().split()) <= _GENERIC
            or (own and squashed.startswith(own))):  # fmt: skip
        return None
    return text


def partnerships(site: list[SitePage]) -> dict[str, Any]:
    """The partners and integrations it names, and whether it runs a partner, reseller or
    affiliate programme."""
    menu = _site_wide(site)
    names: dict[str, dict[str, Any]] = {}
    own = (urlsplit(site[0].url).hostname or "").removeprefix("www.").split(".")[0] if site else ""

    def add(raw: str, url: str) -> None:
        name = _name(raw, own)
        if name and name.casefold() not in menu and len(names) < MAX_NAMES:
            names.setdefault(name.casefold(), cite(url, name))

    for p in site:
        for link in p.page.links:  # an entry of its integration or partner directory
            if _PARTNER_ENTRY.search(urlsplit(link.url).path) and link.url != p.url:
                add(link.text or _slug_title(link.url), p.url)
        if _PARTNER_DIR.search(urlsplit(p.url).path):  # logos on the directory itself
            try:
                doc = lxml_html.fromstring(p.html)
            except (ValueError, lxml_html.etree.ParserError):
                continue
            for img in doc.iter("img"):
                add(img.get("alt") or "", p.url)
    programme = [cite(p.url, b.text[:MAX_QUOTE]) for p in site for b in p.page.blocks
                 if _PROGRAMME.search(b.text)][:MAX_CITED]  # fmt: skip
    programme += [cite(p.url, link.text.strip()) for p in site for link in p.page.links
                  if _PROGRAMME.search(link.text)][: MAX_CITED - len(programme)]  # fmt: skip
    cites = list(names.values())
    return {
        "partnerships": fact([c["quote"] for c in cites], cites) if cites
        else unavailable("no partners or integrations named on the pages read"),
        "partner_programme": fact(True, programme) if programme
        else unavailable("no partner, reseller or affiliate programme on the pages read"),
    }  # fmt: skip


def distribution(site: list[SitePage]) -> dict[str, Any]:
    """The app marketplaces and stores its pages link to its listing on."""
    found: dict[str, dict[str, Any]] = {}
    for p in site:
        for link in p.page.links:
            place = _place(link.url)
            for name, prefix in MARKETPLACES:
                if place.startswith(prefix) and name not in found:
                    found[name] = cite(p.url, link.text.strip() or link.url)
    return (fact(list(found), list(found.values()), note="marketplace listings its pages link to")
            if found else unavailable("no marketplace or app store listing linked"))  # fmt: skip


def _kinds(site: list[SitePage], kinds: list[tuple[str, str]], missing: str,
           pages: set[str | None] | None = None) -> dict[str, Any]:  # fmt: skip
    """Which of ``kinds`` (name, pattern) the pages' text states, each cited once."""
    found: dict[str, dict[str, Any]] = {}
    for p in site:
        if pages is not None and page_kind(p.url, p.page.title) not in pages:
            continue
        for b in p.page.blocks:
            for name, pattern in kinds:
                if name not in found and re.search(pattern, b.text, re.I):
                    found[name] = cite(p.url, b.text[:MAX_QUOTE])
    ordered = [n for n, _ in kinds if n in found]
    return fact(ordered, [found[n] for n in ordered]) if ordered else unavailable(missing)


def offers(site: list[SitePage]) -> dict[str, Any]:
    """Published discounts and promotions on its selling pages."""
    return _kinds(site, OFFER_KINDS, "no discount or promotion published on its selling pages",
                  _SELLING)  # fmt: skip


def terms(site: list[SitePage]) -> dict[str, Any]:
    """Guarantees and commercial terms its pages publish (articles left out)."""
    return _kinds(site, TERM_KINDS, "no guarantee or commercial terms published", _NOT_ARTICLES)


def recent_releases(site: list[SitePage], sitemap: list[tuple[str, datetime | None]],
                    now: datetime) -> dict[str, Any]:  # fmt: skip
    """Its changelog or release-note entries dated in the last ``RELEASE_DAYS`` days, newest
    first, from page dates and sitemap <lastmod>."""
    pages = {p.url: p for p in site}
    lastmod, _ = dated(sitemap)
    urls = [u for u in dict.fromkeys([u for u, _ in sitemap] + list(pages))
            if _RELEASES.search(urlsplit(u).path)]  # fmt: skip
    if not urls:
        return unavailable("no changelog or release notes found")
    when = {
        u: d
        for u in urls
        if (d := (pages[u].page.published_at if u in pages else None) or lastmod.get(u))
    }
    recent = sorted((u for u, d in when.items() if d >= now - timedelta(days=RELEASE_DAYS)),
                    key=lambda u: when[u], reverse=True)  # fmt: skip
    if not recent:
        return fact([], [cite(urls[0], urls[0])], "inferred",
                    f"a changelog exists; none of its {len(urls)} entries is dated in the last "
                    f"{RELEASE_DAYS} days ({len(when)} carry a date)")  # fmt: skip
    titles = [(pages[u].page.title if u in pages else None) or _slug_title(u) for u in recent]
    # Each title once: changelog pages often all carry "Release notes".
    titles = list(dict.fromkeys(titles))
    return fact(
        titles[:MAX_CITED],
        [cite(u, when[u].date().isoformat()) for u in recent[:MAX_CITED]],
        note=f"{len(recent)} release entries dated in the last {RELEASE_DAYS} days",
    )


def commercial(site: list[SitePage], sitemap: list[tuple[str, datetime | None]],
               now: datetime) -> dict[str, dict[str, Any]]:  # fmt: skip
    """Every fact of this module, by the pack facet it belongs to."""
    if not site:
        note = "none of its pages could be read"
        return {facet: {k: unavailable(note) for k in keys}
                for facet, keys in COMMERCIAL_FACTS.items()}  # fmt: skip
    return {
        "business": {**partnerships(site), "distribution": distribution(site)},
        "pricing": {"offers": offers(site), "terms": terms(site)},
        "product": {"recent_releases": recent_releases(site, sitemap, now)},
    }
