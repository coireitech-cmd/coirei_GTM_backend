"""How a competitor grows without paid ads (analysis.py, spec H): what content it
publishes, how often, about what, and where it distributes it; rules only, from its
sitemap and the pages its crawl stored. Its traffic and rankings are not public."""

from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import unquote, urlsplit

from .funnel import forms, page_kind
from .identity import external_id
from .pack import SitePage, cite, fact, unavailable
from .parse.structured import structured_urls

CONTENT_TYPES = ("blog", "guide", "whitepaper", "report", "webinar", "event", "case_study",
                 "demo_video", "podcast", "video")  # fmt: skip
# First match wins: a customer story under /blog/ is a case study.
_TYPE_PATTERNS = [
    ("case_study", r"case-stud|/customers?/[^/]+|customer-stor|success-stor"),
    ("webinar", r"webinar"),
    ("event", r"/events?/[^/]+"),
    ("whitepaper", r"white-?paper"),
    ("report", r"/reports?/[^/]+|-report(?:/|$|-)"),
    ("podcast", r"podcast"),
    ("demo_video", r"demo-video|product-tour|/demos?/[^/]+"),
    ("video", r"/videos?/[^/]+"),
    ("guide", r"/guides?/[^/]+|-guide(?:/|$|-)|/how-to"),
    ("blog", r"/blog/[^/]+|/news/[^/]+|/articles?/[^/]+|/posts?/[^/]+|/insights?/[^/]+"),
]  # fmt: skip
TOPIC_STOPWORDS = frozenset(
    "a an and are as at be best by can do for from get guide how in into is it its new "
    "of on or our the this to top vs what when why with you your will we us more most "
    "about all any blog post ways way tips need make use using".split()
)
_WORD = re.compile(r"[a-z][a-z0-9]+")
_SEO = re.compile(r"(?:^|[/-])vs(?:[/-]|$)|alternative|/use-cases?/|/for-[a-z]|/industr(?:y|ies)/")
_FEED = re.compile(rb"<link[^>]+application/(?:rss|atom)\+xml", re.I)
_MEDIA = {"youtube.com": "YouTube", "podcasts.apple.com": "Apple Podcasts",
          "open.spotify.com": "Spotify", "vimeo.com": "Vimeo"}  # fmt: skip
# identity.external_id source type -> the channel's name.
SOCIAL = {"linkedin": "LinkedIn", "instagram": "Instagram", "facebook": "Facebook",
          "youtube": "YouTube", "x": "X", "tiktok": "TikTok"}  # fmt: skip
# Public archives of past newsletters; recorded, never fetched.
_ARCHIVE = re.compile(r"(?:^|\.)(?:campaign-archive\.com|substack\.com|beehiiv\.com|"
                      r"buttondown\.(?:email|com)|mailchi\.mp)$")  # fmt: skip
MAX_CITED = 5
# ponytail: a fixed share; per-site date spread if real sitemaps defeat it.
MIN_STAMPED, STAMPED_SHARE = 10, 0.25


def content_type(url: str, title: str | None) -> str | None:
    """What kind of content a URL is (``CONTENT_TYPES``); None if it is not content."""
    path = urlsplit(url).path.lower()
    return next((kind for kind, pattern in _TYPE_PATTERNS if re.search(pattern, path)), None)


def _words(text: str, exclude: frozenset[str]) -> list[str | None]:
    """Lower-case words; a stopword is None so it breaks a pair."""
    return [w if w not in TOPIC_STOPWORDS and w not in exclude else None
            for w in _WORD.findall(text.lower())]  # fmt: skip


def topics(titles: list[str], top: int = 10, exclude: frozenset[str] = frozenset()
           ) -> list[tuple[str, int]]:  # fmt: skip
    """Words and two-word phrases that recur (in at least two titles), most frequent first;
    a word is left out when a phrase holding it recurs as often."""
    counts: Counter[str] = Counter()
    for title in titles:
        words = _words(title, exclude)
        seen = {w for w in words if w}
        seen |= {f"{a} {b}" for a, b in zip(words, words[1:], strict=False) if a and b}
        counts.update(seen)
    recurring = {t: n for t, n in counts.items() if n >= 2}
    phrases = [t for t in recurring if " " in t]

    def covered(word: str, n: int) -> bool:
        return any(word in p.split() and recurring[p] == n for p in phrases)

    kept = {t: n for t, n in recurring.items() if " " in t or not covered(t, n)}
    return sorted(kept.items(), key=lambda tn: (-tn[1], " " not in tn[0], tn[0]))[:top]


def _slug_title(url: str) -> str:
    return unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]).replace("-", " ")


def dated(sitemap: list[tuple[str, datetime | None]]
          ) -> tuple[dict[str, datetime], tuple[date, int] | None]:  # fmt: skip
    """The sitemap's <lastmod> per URL, less a build stamp: a sitemap that stamps one date
    on most of its URLs (rebuilt, not edited) says when it was generated, not when each
    page was published, so those dates are not used. Also the stamp and how many URLs
    carried it, if one was dropped."""
    lastmod = {u: d for u, d in sitemap if d is not None}
    days = Counter(d.date() for d in lastmod.values())
    stamp, stamped = days.most_common(1)[0] if days else (None, 0)
    if stamp is not None and stamped >= MIN_STAMPED and stamped / len(lastmod) >= STAMPED_SHARE:
        return {u: d for u, d in lastmod.items() if d.date() != stamp}, (stamp, stamped)
    return lastmod, None


def content(site: list[SitePage], sitemap: list[tuple[str, datetime | None]],
            now: datetime) -> dict[str, Any]:  # fmt: skip
    """The competitor's content as its sitemap and pages show it."""
    pages = {p.url: p for p in site}
    urls = list(dict.fromkeys([u for u, _ in sitemap] + list(pages)))
    lastmod, bulk = dated(sitemap)
    typed = {u: t for u in urls if (t := content_type(u, None))}

    by_type = Counter(typed.values())
    examples = [cite(u, t) for t in by_type for u in [x for x, k in typed.items() if k == t][:2]]
    dates: dict[str, datetime] = {}
    for u in typed:
        page = pages.get(u)
        when = (page.page.published_at if page else None) or lastmod.get(u)
        if when is not None:
            dates[u] = when
    titles = [(pages[u].page.title if u in pages else None) or _slug_title(u) for u in typed]
    host = next(((urlsplit(u).hostname or "").removeprefix("www.") for u in urls), "")
    # Its own name in any form ("snov", "io", "snovio" for snov.io) is not a topic.
    own_words = frozenset({*host.split("."), host.replace(".", "")} - {""})
    found_topics = topics(titles, exclude=own_words)
    seo = [u for u in urls if _SEO.search(urlsplit(u).path.lower())
           or page_kind(u, None) == "comparison"]  # fmt: skip
    note = "from page dates and sitemap lastmod"
    if bulk:
        stamp, stamped = bulk
        note += (f"; {stamped} sitemap URLs carry the same date ({stamp}), the sitemap's "
                 "build date, so those dates are not used")  # fmt: skip

    def since(days: int) -> dict[str, Any]:
        recent = [u for u, d in dates.items() if d >= now - timedelta(days=days)]
        if not recent:  # an absence, read from a sample: say how big
            return fact(0, [], "inferred", f"none dated in the last {days} days; "
                        f"{len(dates)} of {len(typed)} content URLs carry a date")  # fmt: skip
        return fact(len(recent), [cite(u, dates[u].date().isoformat()) for u in recent[:MAX_CITED]],
                    note=note)  # fmt: skip

    newest = max(dates.items(), key=lambda ud: ud[1]) if dates else None
    recent = sum(d >= now - timedelta(days=90) for d in dates.values()) if dates else None
    own = next((url_label(u) for u in urls), "")
    return {
        "seo_summary": _seo_summary(seo, by_type, recent, found_topics, own),
        "by_type": fact(dict(by_type), examples) if by_type
        else unavailable("no blog, resources or other content found"),
        "published_90d": since(90) if dates else unavailable("its content carries no dates"),
        "published_365d": since(365) if dates else unavailable("its content carries no dates"),
        "last_published": fact(newest[1].date().isoformat(), [cite(newest[0], newest[0])],
                               note=note) if newest
        else unavailable("its content carries no dates"),
        "topics": fact([[t, n] for t, n in found_topics], [cite(u, u) for u in list(typed)[:3]])
        if found_topics else unavailable("no topic recurs in its content titles"),
        "seo_pages": fact(seo, [cite(u, u) for u in seo[:MAX_CITED]]) if seo
        else unavailable("no comparison, alternative or use-case pages"),
        "distribution": _distribution(site),
        "traffic": unavailable("competitor traffic and keyword rankings are not public; "
                               "third-party estimates are not used"),
    }  # fmt: skip


_COMPARES = re.compile(r"(?:^|[/-])vs(?:[/-]|$)|alternative|compare")
_VS = re.compile(r"-vs-|^vs-|-vs$")
# Words around a rival's name in a comparison page's address.
_FILLER = frozenset("best top alternative alternatives to for compare comparison comparisons "
                    "review reviews vs versus and the of in gtm teams team tools tool software "
                    "competitors competitor cheaper free guide".split())  # fmt: skip
_USE_CASE = re.compile(r"/use-cases?/|/for-[a-z]|/industr(?:y|ies)/|/solutions/")
MAX_NAMED = 4


def url_label(url: str) -> str:
    """The first label of a URL's site: "rival" for https://www.rival.example/x."""
    return (urlsplit(url).hostname or "").removeprefix("www.").split(".")[0]


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _seo_summary(seo: list[str], by_type: Counter[str], recent: int | None,
                 found_topics: list[tuple[str, int]], own: str) -> dict[str, Any]:  # fmt: skip
    """A few sentences on how the competitor goes after search traffic: whom its
    comparison pages target, its use-case pages, how much it publishes and on what.
    A reading of its public pages, so an inference; rankings are not public."""
    named: list[str] = []
    comparisons = 0
    for u in seo:
        path = urlsplit(u).path.lower()
        if not _COMPARES.search(path):
            continue
        comparisons += 1
        # "/rival-vs-hubspot", "/vs/apollo", "/clay-alternative": the names either side.
        last = path.rstrip("/").rsplit("/", 1)[-1]
        for side in _VS.split(last):
            # "best-clay-alternative-for-gtm-teams-2026" -> "clay"
            words = [w for w in side.split("-") if w and w not in _FILLER and not w.isdigit()]
            name = " ".join(words).title()
            if name and " ".join(words) != own and name not in named:
                named.append(name)
    use_cases = sum(bool(_USE_CASE.search(urlsplit(u).path.lower())) for u in seo)
    sentences = []
    if comparisons:
        vs = f" (vs {', '.join(named[:MAX_NAMED])})" if named else ""
        sentences.append(
            f"Targets competitor searches with "
            f"{_plural(comparisons, 'comparison page')}{vs}"
            + (f" and {_plural(use_cases, 'use-case page')}." if use_cases else ".")
        )
    elif use_cases:
        sentences.append(f"Targets buyer searches with {_plural(use_cases, 'use-case page')}.")
    kinds = [k.replace("_", " ") for k, _ in by_type.most_common(2)]
    if recent is not None and kinds:
        sentences.append(
            f"Publishes {_plural(recent, 'post')} in the last 90 days, mostly "
            f"{' and '.join(kinds)}."
        )
    elif kinds:
        sentences.append(f"Content is mostly {' and '.join(kinds)} (undated).")
    if found_topics:
        sentences.append("Recurring topics: " + ", ".join(t for t, _ in found_topics[:3]) + ".")
    if not sentences:
        return unavailable("no comparison pages, use-case pages or content found")
    return fact(
        " ".join(sentences),
        [cite(u, u) for u in seo[:3]],
        "inferred",
        "a reading of its public pages; rankings and traffic are not public",
    )


def _distribution(site: list[SitePage]) -> dict[str, Any]:
    found: dict[str, dict[str, Any]] = {}
    for p in site:
        if "RSS feed" not in found and _FEED.search(p.html):
            found["RSS feed"] = cite(p.url, "RSS/Atom feed link")
        if "newsletter" not in found:
            letter = next((f for f in forms(p.html, p.url) if f["purpose"] == "newsletter"), None)
            if letter:
                found["newsletter"] = cite(p.url, letter["quote"])
        for link in p.page.links:
            host = (urlsplit(link.url).hostname or "").removeprefix("www.")
            name = _MEDIA.get(host) or ("newsletter archive" if _ARCHIVE.search(host) else None)
            if name and name not in found:
                found[name] = cite(p.url, link.url)
    if not found:
        return unavailable("no feed, newsletter or video/podcast channel linked")
    return fact(list(found), list(found.values()))


def channels(site: list[SitePage]) -> dict[str, Any]:
    """The social profiles the competitor's own pages link to (links and JSON-LD sameAs;
    share buttons and posts are not profiles). ``posts`` is filled by marketing.py."""
    found: dict[str, tuple[str, dict[str, Any]]] = {}
    for p in site:
        urls = [link.url for link in p.page.links] + structured_urls(p.page.json_ld_nodes)
        for url in urls:
            ext = external_id(url)
            name = SOCIAL.get(ext.source_type) if ext else None
            if name and name not in found:
                found[name] = (url, cite(p.url, url))
    names = sorted(found)
    cites = [found[n][1] for n in names]
    none = "its pages link to no social profiles"
    return {
        "platforms": fact(names, cites) if names else unavailable(none),
        "profiles": fact({n: found[n][0] for n in names}, cites) if names else unavailable(none),
        "posts": unavailable("no posts collected"),
    }  # fmt: skip
