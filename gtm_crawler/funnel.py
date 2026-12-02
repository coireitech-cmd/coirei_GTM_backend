"""How a competitor's website turns visitors into enquiries (analysis.py, spec D), and
the trust signals it shows; rules only, over the pages its crawl stored.

Nothing is submitted or followed: forms are read from the HTML, booking tools from
the links. Speed and mobile readiness are what our crawler observed, not a lab test.
"""

from __future__ import annotations

import re
from statistics import median
from typing import Any
from urllib.parse import urlsplit

from lxml import html as lxml_html

from .pack import SitePage, cite, fact, unavailable

__all__ = ["SitePage", "forms", "funnel", "homepage", "page_kind", "trust_signals", "url_label",
           "vs_sides"]  # fmt: skip

PAGE_KINDS = ("home", "product", "pricing", "landing", "contact", "demo", "signup",
              "resources", "case_study", "comparison", "blog")  # fmt: skip
# First match wins: "contact-sales" is a demo request, "/blog/x-vs-y" a comparison.
_KIND_PATTERNS = [
    ("comparison", r"(?:^|[/-])vs(?:[/-]|$)|alternative"),
    ("pricing", r"pricing|/plans?(?:/|$)|/price"),
    ("demo", r"demo|book-a-call|schedule|talk-to-sales|contact-sales"),
    ("signup", r"sign-?up|register|get-started|free-trial|/trial|/start"),
    ("contact", r"/contact"),
    ("case_study", r"case-stud|/customers?/|customer-stor|success-stor"),
    ("blog", r"/blog|/news|/articles?/"),
    ("resources", r"resource|ebook|e-book|whitepaper|guide|webinar|download|library"),
    ("landing", r"/lp/|/landing|/go/"),
    ("product", r"/products?(?:/|$)|/features?|/platform|/solutions?"),
]  # fmt: skip
_VS = re.compile(r"-vs-|^vs-|-vs$")
# Words around a rival's name in a comparison page's address.
_FILLER = frozenset("best top alternative alternatives to for compare comparison comparisons "
                    "review reviews vs versus and the of in gtm teams team tools tool software "
                    "competitors competitor cheaper free guide".split())  # fmt: skip
_CTA = re.compile(r"\b(start|try|get started|book|request|schedule|sign ?up|join|buy|"
                  r"subscribe|download|contact|talk to|demo|trial)\b", re.I)  # fmt: skip
_TRIAL = re.compile(r"free trial|try (?:it )?(?:for )?free|start (?:your )?free|\btrial\b", re.I)
_DEMO = re.compile(r"\bdemo\b", re.I)
_MAGNET = re.compile(r"\b(download|e-?book|whitepaper|report|template|guide|checklist)\b", re.I)
BOOKING_HOSTS = ("calendly.com", "meetings.hubspot.com", "chilipiper.com", "savvycal.com",
                 "cal.com")  # fmt: skip
_PURPOSES = [
    ("demo", r"\bdemo\b"),
    ("download", r"download|e-?book|whitepaper|report|guide"),
    ("signup", r"sign ?up|register|get started|create (?:an )?account|trial"),
    ("newsletter", r"newsletter|subscribe"),
    ("contact", r"contact|message|enquir|inquir|get in touch"),
]  # fmt: skip
_HIDDEN = {"hidden", "submit", "button", "image", "reset"}
MAX_CTAS = 5
FUNNEL_FACTS = ("page_kinds", "primary_ctas", "forms", "lead_magnets", "booking_tools",
                "free_trial", "demo", "journey", "homepage", "mobile_ready", "speed")  # fmt: skip
# What a home page section is for, from its heading; first match wins, else "features".
_SECTION_KINDS = [
    ("testimonials", r"testimonial|what (?:our )?(?:customers|users|clients) say|\breviews?\b"),
    ("logos", r"trusted by|used by|loved by|\bcustomers\b|(?:companies|teams) (?:use|rely)"),
    ("case_studies", r"case stud|customer stor|success stor"),
    ("how_it_works", r"how (?:it|\w+) works|\bsteps?\b|get started in"),
    ("integrations", r"integrat|connects? (?:with|to)|works with"),
    ("pricing", r"pricing|\bplans?\b"),
    ("security", r"security|secure|complian|\bsoc ?2\b|gdpr|privacy"),
    ("faq", r"\bfaqs?\b|frequently asked|questions"),
    ("cta", r"get started|ready to|start (?:your|for|today)|try .{0,20}free|book a demo|sign up"),
]  # fmt: skip
MAX_SECTIONS = 15


def url_label(url: str) -> str:
    """The first label of a URL's site: "rival" for https://www.rival.example/x."""
    return (urlsplit(url).hostname or "").removeprefix("www.").split(".")[0]


def vs_sides(path: str, own: str) -> list[list[str]] | None:
    """The names either side of "vs" in a page's address, fillers dropped ("rival-vs-
    hubspot" -> [["rival"], ["hubspot"]]); None when ``own`` (the site's own name) is on
    neither side: "crm-vs-erp" explains two ideas, it does not compare a rival."""
    last = path.rstrip("/").rsplit("/", 1)[-1]
    # "best-clay-alternative-for-gtm-teams-2026" -> "clay"
    sides = [[w for w in side.split("-") if w and w not in _FILLER and not w.isdigit()]
             for side in _VS.split(last)]  # fmt: skip
    return None if len(sides) > 1 and not any(own in words for words in sides) else sides


def page_kind(url: str, title: str | None) -> str | None:
    """What a page of the site is for, from its URL path (else its title); None if
    nothing says."""
    parts = urlsplit(url)
    if parts.path in ("", "/"):
        return "home"
    own = url_label(url)
    for text in (parts.path.lower(), (title or "").lower().replace(" ", "-")):
        for kind, pattern in _KIND_PATTERNS:
            if re.search(pattern, text) and not (kind == "comparison"
                                                 and vs_sides(text, own) is None):
                return kind
    return None


def forms(html: bytes, url: str) -> list[dict[str, Any]]:
    """The forms on a page: what each is for, how many fields a visitor fills in, and
    its submit button's words. Search forms are left out."""
    try:
        doc = lxml_html.fromstring(html)
    except (ValueError, lxml_html.etree.ParserError):
        return []
    out = []
    for form in doc.iter("form"):
        inputs = [i for i in form.iter("input") if (i.get("type") or "text").lower()
                  not in _HIDDEN]  # fmt: skip
        if any((i.get("type") or "").lower() == "search" for i in inputs):
            continue
        fields = len(inputs) + sum(1 for _ in form.iter("select", "textarea"))
        if not fields:
            continue
        buttons = [b.text_content().strip() for b in form.iter("button")]
        buttons += [i.get("value", "").strip() for i in form.iter("input")
                    if (i.get("type") or "").lower() == "submit"]  # fmt: skip
        words = " ".join([form.text_content(), form.get("action") or "",
                          *(i.get("name") or "" for i in inputs)]).lower()  # fmt: skip
        purpose = next((p for p, pattern in _PURPOSES if re.search(pattern, words)), None)
        if purpose is None:
            emails = [i for i in inputs if (i.get("type") or "").lower() == "email"]
            purpose = "newsletter" if fields == 1 and emails else "other"
        out.append({"url": url, "purpose": purpose, "fields": fields,
                    "quote": next((b for b in buttons if b), "")})  # fmt: skip
    return out


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _same_site(a: str, b: str) -> bool:
    return _host(a).removeprefix("www.") == _host(b).removeprefix("www.")


def funnel(site: list[SitePage]) -> dict[str, Any]:
    """The competitor's funnel as its pages show it; every fact cites the page and the
    words it rests on, or is unavailable."""
    if not site:
        note = "none of its pages could be read"
        return {k: unavailable(note) for k in FUNNEL_FACTS}
    kinds: dict[str, list[str]] = {}
    for p in site:
        kind = page_kind(p.url, p.page.title)
        if kind:
            kinds.setdefault(kind, []).append(p.url)
    page_forms = {p.url: forms(p.html, p.url) for p in site}
    all_forms = [f for fs in page_forms.values() for f in fs]
    links = [(p, link) for p in site for link in p.page.links]

    ctas: dict[str, list[str]] = {}
    cta_cites: list[dict[str, Any]] = []
    for p, link in links:
        text = link.text.strip()
        kind = page_kind(p.url, p.page.title) or "other"
        if text and len(text.split()) <= 5 and _CTA.search(text):
            seen = ctas.setdefault(kind, [])
            if text not in seen and len(seen) < MAX_CTAS:
                seen.append(text)
                cta_cites.append(cite(p.url, text))

    def first(pattern: re.Pattern[str], what: str) -> dict[str, Any]:
        for p, link in links:
            if pattern.search(link.text):
                return fact(True, [cite(p.url, link.text.strip())])
        for f in all_forms:
            if pattern.search(f["quote"]):
                return fact(True, [cite(f["url"], f["quote"])])
        return unavailable(f"no {what} offered on its pages")

    booking = sorted({h for _, link in links for h in BOOKING_HOSTS
                      if _host(link.url) == h or _host(link.url).endswith("." + h)})  # fmt: skip
    booking_cites = [cite(p.url, link.text.strip() or link.url) for p, link in links
                     if any(_host(link.url).endswith(h) for h in booking)]  # fmt: skip
    magnets = [cite(p.url, link.text.strip()) for p, link in links
               if _MAGNET.search(link.text)]  # fmt: skip
    magnets += [cite(f["url"], f["quote"]) for f in all_forms if f["purpose"] == "download"]

    durations = [p.duration_ms for p in site if p.duration_ms is not None]
    sizes = [p.size for p in site if p.size is not None]
    viewport = [p for p in site if p.page.meta.get("viewport")]
    return {
        "page_kinds": fact(kinds, [cite(u, k) for k, us in kinds.items() for u in us])
        if kinds else unavailable("no page's purpose could be told from its address"),
        "primary_ctas": fact(ctas, cta_cites) if ctas else unavailable("no calls to action"),
        "forms": fact(all_forms, [cite(f["url"], f["quote"]) for f in all_forms])
        if all_forms else unavailable("no forms on the pages read"),
        "lead_magnets": fact([m["quote"] for m in magnets], magnets)
        if magnets else unavailable("no downloadable resources on the pages read"),
        "booking_tools": fact(booking, booking_cites)
        if booking else unavailable("no booking tool linked"),
        "free_trial": first(_TRIAL, "free trial"),
        "demo": first(_DEMO, "demo"),
        "journey": _journey(site, page_forms),
        "homepage": homepage(site),
        "mobile_ready": fact(bool(viewport), [cite(p.url, "viewport") for p in viewport[:1]],
                             note="observed: a viewport meta tag"),
        "speed": fact({"median_ms": round(median(durations)) if durations else None,
                       "median_kb": round(median(sizes) / 1024) if sizes else None},
                      [], note="observed by our crawler, not a lab test")
        if durations or sizes else unavailable("not measured"),
    }  # fmt: skip


def homepage(site: list[SitePage]) -> dict[str, Any]:
    """The home page's sections in order, each its heading and what it is for: hero,
    logos, features, testimonials, pricing, FAQ, closing call to action... Menus and
    footers are left out."""
    home = next((p for p in site if page_kind(p.url, None) == "home"), None)
    if home is None:
        return unavailable("its home page was not read")
    sections: list[dict[str, str]] = []
    for b in home.page.blocks:
        if b.heading_level not in (1, 2) or b.region in ("nav", "footer", "header", "aside"):
            continue
        heading = " ".join(b.text.split())[:120]
        if not heading:
            continue
        if b.heading_level == 1 and not any(x["kind"] == "hero" for x in sections):
            kind = "hero"
        else:
            kind = next((k for k, pattern in _SECTION_KINDS
                         if re.search(pattern, heading, re.I)), "features")  # fmt: skip
        sections.append({"kind": kind, "heading": heading})
    if not sections:
        return unavailable("its home page has no section headings")
    return fact(sections[:MAX_SECTIONS],
                [cite(home.url, x["heading"]) for x in sections[:MAX_SECTIONS]])  # fmt: skip


def _journey(site: list[SitePage], page_forms: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Home page, where its first call to action leads, and what that page's form is for."""
    home = next((p for p in site if page_kind(p.url, None) == "home"), None)
    if home is None:
        return unavailable("its home page was not read")
    for link in home.page.links:
        text = link.text.strip()
        if not (_CTA.search(text) and _same_site(link.url, home.url)):
            continue
        steps = ["home", page_kind(link.url, None) or "other"]
        target = page_forms.get(link.url) or []
        if target:
            steps.append(target[0]["purpose"])
        return fact(steps, [cite(home.url, text)])
    return unavailable("no call to action on its home page leads into its site")


_CERTS = [("SOC 2", r"\bSOC ?2\b"), ("ISO 27001", r"\bISO[ /-]?27001\b"), ("GDPR", r"\bGDPR\b"),
          ("HIPAA", r"\bHIPAA\b"), ("PCI DSS", r"\bPCI[ -]?DSS\b")]  # fmt: skip
_LOGOS = re.compile(r"\b(trusted by|used by|loved by|customers include|chosen by)\b", re.I)
_AWARDS = re.compile(r"\b(award|winner|high performer|leader in|best [\w ]{0,30}20\d\d)\b",
                     re.I)  # fmt: skip
_QUOTED = re.compile(r"^\s*[“\"]")
MAX_TESTIMONIALS = 5


def trust_signals(site: list[SitePage]) -> dict[str, Any]:
    """Customer logos, certifications, testimonials and awards the pages show."""
    blocks = [(p.url, b) for p in site for b in p.page.blocks]
    certs: dict[str, dict[str, Any]] = {}
    for url, b in blocks:
        for name, pattern in _CERTS:
            if name not in certs and re.search(pattern, b.text):
                certs[name] = cite(url, b.text)
    ordered = [n for n, _ in _CERTS if n in certs]

    def matching(pattern: re.Pattern[str]) -> list[dict[str, Any]]:
        return [cite(url, b.text) for url, b in blocks if pattern.search(b.text)]

    logos = matching(_LOGOS)
    awards = matching(_AWARDS)
    said = [(url, b) for url, b in blocks if b.tag == "blockquote" or _QUOTED.match(b.text)]
    quotes = [cite(url, b.text) for url, b in said if len(b.text) >= 30][:MAX_TESTIMONIALS]
    return {
        "logos": fact([c["quote"] for c in logos], logos) if logos
        else unavailable("no customer logos or counts named"),
        "certifications": fact(ordered, [certs[n] for n in ordered]) if ordered
        else unavailable("no security or compliance certifications named"),
        "testimonials": fact([c["quote"] for c in quotes], quotes) if quotes
        else unavailable("no testimonials on the pages read"),
        "awards": fact([c["quote"] for c in awards], awards) if awards
        else unavailable("no awards named"),
    }  # fmt: skip
