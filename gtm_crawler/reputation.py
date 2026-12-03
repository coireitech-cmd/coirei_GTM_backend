"""A competitor's public ratings and review counts (analysis.py): from its own pages'
structured data, review-site pages its crawl already fetched, then one search's
snippets. Only the rating, the count, where and when: what the reviews say is Voice of
Customer's, so no review text is kept."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from .pack import SitePage, cite, fact, unavailable
from .search import SearchError
from .urls import registrable_domain, url_host

REVIEW_SOURCES = ("g2.com", "capterra.com", "trustpilot.com", "trustradius.com", "getapp.com",
                  "play.google.com", "apps.apple.com")  # fmt: skip
_RATING = re.compile(r"(?<![\d.])(\d(?:\.\d{1,2})?)\s*(?:out of|/)\s*(5|10)(?![\d.])", re.I)
_STAR = re.compile(r"★\s*(\d\.\d)")
_COUNT = re.compile(r"(\d[\d,]*)\s+(?:verified\s+)?(?:reviews?|ratings?)\b", re.I)
NEAR = 60  # characters between a rating and its count


def _source(url: str) -> str:
    return registrable_domain(url_host(url))


def from_text(text: str, url: str) -> dict[str, Any] | None:
    """A rating ("4.6 out of 5", "4.6/5", "★ 4.6") and, close after it, a review count;
    None without a rating. The quote is only those words."""
    m = _RATING.search(text)
    if m:
        rating, scale = float(m.group(1)), float(m.group(2))
    elif star := _STAR.search(text):
        m, rating, scale = star, float(star.group(1)), 5.0
    else:
        return None
    if rating > scale:
        return None
    count, quote = None, m.group(0)
    c = _COUNT.search(text, m.end())
    if c and c.start() - m.end() <= NEAR:
        # Only the rating's and the count's own words: what lies between can be review text.
        count, quote = int(c.group(1).replace(",", "")), f"{m.group(0)} … {c.group(0)}"
    return {"rating": rating, "scale": scale, "count": count, "source": _source(url),
            "url": url, "quote": quote}  # fmt: skip


_COMPARISON = re.compile(r"alternative|(?:^|[/-])vs(?:[/-]|$)|compare|competitor", re.I)


def about(url: str, title: str | None, name: str, domain: str) -> bool:
    """Whether a review-site page or result is about this competitor: not a comparison
    or alternatives page (it rates others first), and its address or title names it."""
    path = urlsplit(url).path.lower()
    if _COMPARISON.search(path) or _COMPARISON.search(title or ""):
        return False
    keys = {re.sub(r"[^a-z0-9]", "", name.lower()), domain.split(".")[0].lower()} - {""}
    flat = re.sub(r"[^a-z0-9]", "", f"{path} {title or ''}".lower())
    return any(k in flat for k in keys)


def _number(value: Any) -> float | None:
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


def from_json_ld(site: list[SitePage]) -> list[dict[str, Any]]:
    """``aggregateRating`` in the pages' JSON-LD, one per page."""
    out = []
    for p in site:
        for node in p.page.json_ld_nodes:
            agg = node.data.get("aggregateRating")
            if not isinstance(agg, dict):
                continue
            rating = _number(agg.get("ratingValue"))
            if rating is None:
                continue
            count = _number(agg.get("reviewCount") or agg.get("ratingCount"))
            out.append({"rating": rating, "scale": _number(agg.get("bestRating")) or 5.0,
                        "count": int(count) if count is not None else None,
                        "source": _source(p.url), "url": p.url,
                        "quote": f"aggregateRating {agg.get('ratingValue')}"})  # fmt: skip
            break
    return out


async def reputation(site: list[SitePage], profile_pages: list[SitePage], provider: Any,
                     name: str, domain: str, now: datetime) -> dict[str, Any]:  # fmt: skip
    """The competitor's review-site ratings, one per source (the first found wins):
    review-site pages already fetched, then, when none was read, one search of the review
    sites; a failed search is not an error. A rating its own pages publish about itself
    is kept apart (``self_published``): no one checked it."""
    own = from_json_ld(site)
    profile_pages = [p for p in profile_pages if about(p.url, p.page.title, name, domain)]
    found = from_json_ld(profile_pages)
    found += [r for p in profile_pages
              if (r := from_text(p.page.cleaned_text, p.url)) is not None]  # fmt: skip
    if provider is not None and not any(r["source"] in REVIEW_SOURCES for r in found):
        try:
            _, results = await provider.search(f'"{name}" reviews', 5, REVIEW_SOURCES)
        except SearchError:
            results = []
        found += [r for res in results if res.snippet and _source(res.url) in REVIEW_SOURCES
                  and about(res.url, res.title, name, domain)
                  and (r := from_text(res.snippet, res.url)) is not None]  # fmt: skip
    ratings: dict[str, dict[str, Any]] = {}
    for r in found:
        ratings.setdefault(r["source"], r)
    as_of = now.date().isoformat()

    def shown(rs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{k: r[k] for k in ("rating", "scale", "count", "source")} | {"as_of": as_of}
                for r in rs]  # fmt: skip

    values = shown(list(ratings.values()))
    return {
        "ratings": fact(values, [cite(r["url"], r["quote"]) for r in ratings.values()])
        if values else unavailable("no rating on a review site found"),
        "self_published": fact(shown(own[:1]), [cite(r["url"], r["quote"]) for r in own[:1]],
                               note="published on its own site, not by a review site")
        if own else unavailable("its pages publish no rating of their own"),
        "review_text": unavailable("review content is analysed in Voice of Customer"),
    }  # fmt: skip
