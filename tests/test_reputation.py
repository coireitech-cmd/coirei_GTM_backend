"""A competitor's public ratings and review counts (reputation.py); never review text."""

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from gtm_crawler.reputation import from_json_ld, from_text, reputation
from gtm_crawler.search import SearchError, SearchResult, normalize_results

from .test_funnel import site_page

NOW = datetime(2026, 11, 14, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "want"),
    [("Rated 4.6 out of 5 from 1,234 reviews", (4.6, 5.0, 1234)),
     ("4.5/5 (89)", (4.5, 5.0, None)),
     ("5 stars for teamwork", None)],
)  # fmt: skip
def test_from_text(text: str, want: tuple[float, float, int | None] | None) -> None:
    got = from_text(text, "https://www.g2.com/products/rival/reviews")
    if want is None:
        assert got is None
    else:
        assert got is not None
        assert (got["rating"], got["scale"], got["count"]) == want
        assert got["source"] == "g2.com"


def test_from_json_ld_reads_aggregate_rating() -> None:
    data = {"@context": "https://schema.org", "@type": "SoftwareApplication", "name": "Rival",
            "aggregateRating": {"@type": "AggregateRating", "ratingValue": "4.8",
                                "reviewCount": "320"}}  # fmt: skip
    script = f'<script type="application/ld+json">{json.dumps(data)}</script>'
    page = site_page("/", "<p>Rival</p>", head=script)
    got = from_json_ld([page])
    assert [(r["rating"], r["scale"], r["count"], r["source"]) for r in got] == [
        (4.8, 5.0, 320, "rival.example")
    ]


class Provider:
    def __init__(self, snippet: str | None = None, fail: bool = False) -> None:
        self.snippet, self.fail = snippet, fail
        self.asked: list[tuple[str, tuple[str, ...]]] = []

    async def search(self, query: str, num_results: int, include_domains: tuple[str, ...] = (),
                     *_: Any, **__: Any) -> tuple[str, list[SearchResult]]:  # fmt: skip
        self.asked.append((query, include_domains))
        if self.fail:
            raise SearchError("down")
        url = "https://www.g2.com/products/rival/reviews"
        return "tavily", [SearchResult(url, "Rival Reviews", None, 0, self.snippet)]


def test_reputation_falls_back_to_search_snippets_then_unavailable() -> None:
    found = asyncio.run(reputation([], [], Provider("4.7 out of 5 stars · 812 reviews"),
                                   "Rival", "rival.example", NOW))  # fmt: skip
    first = found["ratings"]["value"][0]
    assert (first["rating"], first["count"], first["source"]) == (4.7, 812, "g2.com")
    assert first["as_of"] == "2026-11-14"
    assert found["ratings"]["citations"][0]["url"] == "https://www.g2.com/products/rival/reviews"
    down = asyncio.run(reputation([], [], Provider(fail=True), "Rival", "rival.example", NOW))
    assert down["ratings"]["status"] == "unavailable"
    none = asyncio.run(reputation([], [], None, "Rival", "rival.example", NOW))
    assert none["ratings"]["status"] == "unavailable"


def test_reputation_reads_review_pages_the_crawl_fetched_before_searching() -> None:
    g2 = site_page("/x", "<p>Rival is rated 4.4 out of 5 based on 90 reviews.</p>")
    g2 = type(g2)("https://www.g2.com/products/rival/reviews", g2.page, g2.html, None, None, None)
    provider = Provider("4.9 out of 5 · 5 reviews")
    found = asyncio.run(reputation([], [g2], provider, "Rival", "rival.example", NOW))
    assert [(r["rating"], r["source"]) for r in found["ratings"]["value"]] == [(4.4, "g2.com")]
    assert provider.asked == []  # a review site was already read: no search


def test_reputation_never_keeps_review_text() -> None:
    found = asyncio.run(reputation([], [], Provider("4.7 out of 5 · 812 reviews. “Great tool,” "
                                                    "says a user."), "Rival", "rival.example",
                                   NOW))  # fmt: skip
    assert found["review_text"]["status"] == "unavailable"
    assert "Voice of Customer" in found["review_text"]["note"]
    assert all("Great tool" not in c["quote"] for c in found["ratings"]["citations"])


def test_reputation_ignores_another_products_rating() -> None:
    # A G2 alternatives page the crawl fetched lists another product's score first.
    alt = site_page("/x", "<p>Initech 4.7 out of 5 (1,203 reviews)</p>")
    alt = type(alt)("https://www.g2.com/products/rival/competitors/alternatives", alt.page,
                    alt.html, None, None, None)  # fmt: skip

    class Other(Provider):
        async def search(self, *_: Any, **__: Any) -> tuple[str, list[SearchResult]]:
            return "tavily", [
                SearchResult("https://www.g2.com/compare/rival-vs-initech", "Rival vs Initech",
                             None, 0, "Initech 4.8 out of 5 · 900 reviews"),
                SearchResult("https://www.g2.com/products/initech/reviews", "Initech Reviews",
                             None, 1, "4.6 out of 5 · 300 reviews"),
            ]  # fmt: skip

    found = asyncio.run(reputation([], [alt], Other(), "Rival", "rival.example", NOW))
    assert found["ratings"]["status"] == "unavailable"


def test_a_rating_quote_never_carries_the_words_between_rating_and_count() -> None:
    got = from_text('4.5 out of 5 "support is awful" 120 reviews', "https://g2.com/p/rival")
    assert got is not None and got["count"] == 120
    assert "awful" not in got["quote"]


def test_a_rating_on_its_own_site_is_self_published_not_a_review_site_rating() -> None:
    data = {"@context": "https://schema.org", "@type": "Product", "name": "Rival",
            "aggregateRating": {"ratingValue": "4.9", "reviewCount": "6100"}}  # fmt: skip
    script = f'<script type="application/ld+json">{json.dumps(data)}</script>'
    own = site_page("/", "<p>Rival</p>", head=script)
    found = asyncio.run(reputation([own], [], None, "Rival", "rival.example", NOW))
    assert found["ratings"]["status"] == "unavailable"
    assert found["self_published"]["value"][0]["rating"] == 4.9
    assert "its own site" in found["self_published"]["note"]


def test_search_results_carry_the_providers_snippet() -> None:
    got = normalize_results([("https://a.example/", "A", None, "4.5 out of 5"),
                             ("https://b.example/", "B", None)])  # fmt: skip
    assert [r.snippet for r in got] == ["4.5 out of 5", None]
