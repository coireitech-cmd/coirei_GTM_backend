"""A competitor's marketing channels (marketing.py, spec E)."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any

import httpx

from gtm_crawler.config import LlmSettings, Secret, Settings, YoutubeSettings
from gtm_crawler.extract.llm import PageReader
from gtm_crawler.marketing import (
    Web,
    blog_posts,
    buyer_queries,
    cadence,
    changes,
    collect,
    feed_url,
    id_date,
    marketing,
    offers_in,
    parse_feed,
    share_of_search,
    social_posts,
    tag_items,
    youtube_videos,
)
from gtm_crawler.search import SearchError, SearchResult

from .helpers import IDENTITY, response
from .test_funnel import SITE, site_page

NOW = datetime(2026, 11, 18, tzinfo=UTC)
FEED_LINK = '<link rel="alternate" type="application/rss+xml" href="/feed.xml">'
RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Rival blog</title>
<item><title>Launching Rival AI agents</title><link>https://rival.example/blog/agents</link>
<pubDate>Mon, 02 Nov 2026 10:00:00 GMT</pubDate><category>Product</category>
<description>&lt;p&gt;Our new AI agents do outreach.&lt;/p&gt;</description></item>
<item><title>Rival for agencies</title><link>https://rival.example/blog/agencies</link>
<pubDate>Tue, 15 Sep 2026 10:00:00 GMT</pubDate></item>
<item><title>Old news</title><link>https://rival.example/blog/old</link>
<pubDate>Tue, 15 Sep 2024 10:00:00 GMT</pubDate></item>
</channel></rss>"""
ATOM = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>Atom post</title><link rel="alternate" href="/blog/atom-post"/>
<published>2026-10-01T00:00:00Z</published><category term="SEO"/>
<summary>About search.</summary></entry></feed>"""


def test_feed_url_is_the_pages_rss_link_resolved() -> None:
    assert feed_url([site_page("/", "", head=FEED_LINK)]) == f"{SITE}/feed.xml"


def test_a_comments_feed_is_not_the_blog() -> None:
    head = '<link rel="alternate" type="application/rss+xml" href="/comments/feed/">'
    assert feed_url([site_page("/", "", head=head)]) is None


def test_parse_rss_and_atom() -> None:
    rss = parse_feed(RSS, f"{SITE}/feed.xml")
    assert [(p["title"], p["published"]) for p in rss] == [
        ("Launching Rival AI agents", "2026-11-02"), ("Rival for agencies", "2026-09-15"),
        ("Old news", "2024-09-15")]  # fmt: skip
    assert rss[0]["text"] == "Our new AI agents do outreach."
    assert rss[0]["categories"] == ["Product"]
    atom = parse_feed(ATOM, f"{SITE}/feed.xml")
    assert atom == [{"channel": "Blog", "url": f"{SITE}/blog/atom-post", "title": "Atom post",
                     "published": "2026-10-01", "text": "About search.",
                     "categories": ["SEO"]}]  # fmt: skip


def test_hostile_or_broken_xml_reads_nothing_it_should_not() -> None:
    evil = b"""<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/hostname">]>
<rss><channel><item><title>a &x; b</title><link>https://rival.example/p</link></item>
</channel></rss>"""
    got = parse_feed(evil, f"{SITE}/feed.xml")
    assert all("hostname" not in (p["title"] or "") for p in got)
    assert parse_feed(b"not xml at all", f"{SITE}/feed.xml") == []


def test_cadence_counts_posts_per_month_for_six_months() -> None:
    posts = [{"published": "2026-11-02"}, {"published": "2026-11-10"}, {"published": "2026-09-15"},
             {"published": "2024-09-15"}, {"published": None}]  # fmt: skip
    assert cadence(posts, NOW) == [["2026-06", 0], ["2026-07", 0], ["2026-08", 0],
                                   ["2026-09", 1], ["2026-10", 0], ["2026-11", 2]]  # fmt: skip


def _blog(site: list[Any], handler: Any) -> list[dict[str, Any]]:
    """blog_posts for each of ``site``'s page lists, through one Web on ``handler``."""

    async def run() -> list[dict[str, Any]]:
        web = Web.open(replace(Settings(), identity=IDENTITY), httpx.MockTransport(handler))
        try:
            return [await blog_posts(pages, web, NOW) for pages in site]
        finally:
            await web.aclose()

    return asyncio.run(run())


def test_blog_posts_reads_the_feed_its_robots_allow() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return response(200, b"User-agent: *\nAllow: /\n")
        assert request.url.path == "/feed.xml"
        return response(200, RSS, **{"Content-Type": "application/rss+xml"})

    [got] = _blog([[site_page("/", "", head=FEED_LINK)]], handler)
    assert [p["title"] for p in got["value"]] == ["Launching Rival AI agents", "Rival for agencies"]
    assert got["citations"][0] == {"url": f"{SITE}/blog/agents",
                                   "quote": "Launching Rival AI agents"}  # fmt: skip


def test_blog_posts_respects_robots_and_absence() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return response(200, b"User-agent: *\nDisallow: /\n")

    refused, none = _blog([[site_page("/", "", head=FEED_LINK)], [site_page("/", "")]], handler)
    assert refused["status"] == "unavailable" and "robots" in refused["note"]
    assert none["status"] == "unavailable" and "no RSS" in none["note"]


def _youtube(url: str, handler: Any, key: str = "k") -> dict[str, Any]:
    settings = YoutubeSettings(api_key=Secret(key))
    return asyncio.run(youtube_videos(url, settings, httpx.MockTransport(handler)))


def test_youtube_uploads_from_the_official_api() -> None:
    asked: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        p, q = request.url.path, request.url.params
        if p.endswith("/channels"):
            assert q["forHandle"] == "@rival"
            return httpx.Response(200, json={"items": [{"contentDetails": {
                "relatedPlaylists": {"uploads": "UU1"}}}]})
        if p.endswith("/playlistItems"):
            assert q["playlistId"] == "UU1"
            return httpx.Response(200, json={"items": [{"contentDetails": {"videoId": "v1"}},
                                                       {"contentDetails": {"videoId": "v2"}}]})
        assert p.endswith("/videos") and q["id"] == "v1,v2"
        return httpx.Response(200, json={"items": [
            {"id": "v1", "snippet": {"title": "Rival product demo", "publishedAt":
             "2026-11-01T10:00:00Z", "description": "See the <b>agents</b>"},
             "statistics": {"viewCount": "1200", "likeCount": "30", "commentCount": "4"}},
            {"id": "v2", "snippet": {"title": "Webinar: outbound in 2026",
                                     "publishedAt": "2026-10-03T10:00:00Z"}, "statistics": {}},
        ]})  # fmt: skip

    got = _youtube("https://www.youtube.com/@Rival", handler)
    assert [(v["title"], v["published"], v["views"], v["kind"]) for v in got["value"]] == [
        ("Rival product demo", "2026-11-01", 1200, "demo"),
        ("Webinar: outbound in 2026", "2026-10-03", None, "webinar")]  # fmt: skip
    assert got["value"][0]["url"] == "https://www.youtube.com/watch?v=v1"
    assert (got["value"][0]["likes"], got["value"][0]["comments"]) == (30, 4)
    assert (got["value"][1]["likes"], got["value"][1]["comments"]) == (None, None)
    assert got["value"][0]["text"] == "See the agents"
    # The key travels in a header, never in a URL that could be logged.
    assert all("k" not in r.url.params.values() and r.headers["x-goog-api-key"] == "k"
               for r in asked)  # fmt: skip


def test_youtube_without_key_quota_or_channel_is_unavailable() -> None:
    def quota(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": {"errors": [{"reason": "quotaExceeded"}]}})

    def empty(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": []})

    no_key = _youtube("https://www.youtube.com/@rival", quota, key="")
    assert no_key["status"] == "unavailable" and "key" in no_key["note"]
    refused = _youtube("https://www.youtube.com/channel/UCx", quota)
    assert refused["status"] == "unavailable" and "403" in refused["note"]
    assert _youtube("https://www.youtube.com/@rival", empty)["status"] == "unavailable"
    assert _youtube("https://www.youtube.com/c/rival", empty)["status"] == "unavailable"


class Search:
    """A search provider answering by included domain; records what it was asked."""

    def __init__(self, answers: dict[str, list[SearchResult]], fail: bool = False) -> None:
        self.answers, self.fail, self.asked = answers, fail, []  # type: list[Any]

    async def search(self, query: str, n: int, include: tuple[str, ...] = (),
                     exclude: tuple[str, ...] = (), start_published: str | None = None,
                     **_: Any) -> tuple[str, list[SearchResult]]:  # fmt: skip
        self.asked.append((query, include, start_published))
        if self.fail:
            raise SearchError("down")
        return "fake", self.answers.get(include[0], [])


PROFILES = {"LinkedIn": "https://www.linkedin.com/company/rival-hq",
            "Instagram": "https://www.instagram.com/rival.app/",
            "Facebook": "https://www.facebook.com/rivalapp",
            "X": "https://x.com/rivalhq"}  # fmt: skip


def test_social_posts_keep_only_the_rivals_own_posts() -> None:
    r = SearchResult
    search = Search({
        "linkedin.com": [
            r("https://www.linkedin.com/posts/rival-hq_ai-agents-activity-1", "Rival on LinkedIn",
              "2026-11-05", 0, "Meet our AI agents. Book a demo."),
            r("https://www.linkedin.com/posts/someone-else_rival-activity-2", "x", "2026-11-05"),
            r("https://www.linkedin.com/company/rival-hq", "Rival | LinkedIn", None)],
        "instagram.com": [
            r("https://www.instagram.com/p/AbC/", "Rival (@rival.app) on Instagram", "2026-10-20",
              0, "Black Friday: 30% off annual plans"),
            r("https://www.instagram.com/p/Zzz/", "A fan post", "2026-10-20")],
        "facebook.com": [r("https://www.facebook.com/rivalapp/posts/123", "Rival", None)],
        "x.com": [r("https://x.com/rivalhq/status/9", "Rival on X", "2026-11-01T08:00:00Z")],
    })  # fmt: skip
    got = asyncio.run(social_posts("Rival", PROFILES, search, NOW, max_queries=4))
    assert [(p["channel"], p["url"], p["published"]) for p in got["value"]] == [
        ("LinkedIn", "https://www.linkedin.com/posts/rival-hq_ai-agents-activity-1", "2026-11-05"),
        ("Instagram", "https://www.instagram.com/p/AbC/", "2026-10-20"),
        ("Facebook", "https://www.facebook.com/rivalapp/posts/123", None),
        ("X", "https://x.com/rivalhq/status/9", "2026-11-01")]  # fmt: skip
    assert got["value"][0]["text"] == "Meet our AI agents. Book a demo."
    assert "partial" in got["note"]
    assert search.asked[0] == ('"Rival"', ("linkedin.com",), "2026-08-20")


def test_social_posts_budget_absence_and_failure() -> None:
    search = Search({})
    asyncio.run(social_posts("Rival", PROFILES, search, NOW, max_queries=2))
    assert [inc for _, inc, _ in search.asked] == [("linkedin.com",), ("instagram.com",)]
    none = asyncio.run(social_posts("Rival", PROFILES, search, NOW, max_queries=4))
    assert none["status"] == "unavailable"
    down = asyncio.run(social_posts("Rival", PROFILES, Search({}, fail=True), NOW, 4))
    assert down["status"] == "unavailable" and "search" in down["note"]
    assert asyncio.run(social_posts("Rival", {}, search, NOW, 4))["status"] == "unavailable"
    assert asyncio.run(social_posts("Rival", PROFILES, None, NOW, 4))["status"] == "unavailable"


def _f(value: Any) -> dict[str, Any]:
    return {"value": value, "citations": [{"url": f"{SITE}/", "quote": "q"}], "status": "found"}


YOU = {"business": {"category": _f("sales prospecting software"),
                    "industries": _f(["SaaS", "Agencies"])},
       "product": {"use_cases": _f([["lead enrichment", "outbound email"], ["CRM hygiene"]])}}


def test_buyer_queries_are_each_read_rivals_alternatives_and_category() -> None:
    rivals = [{"name": "ZoomInfo", "pack": {"business": {"category": _f("B2B contact data")}}},
              {"name": "Snov.io", "pack": {"business": {"category": _f("sales software")}}},
              {"name": "Ploid", "pack": {"business": {}}}]
    assert buyer_queries(rivals, 10) == [
        "ZoomInfo alternatives", "best B2B contact data tools", "Snov.io alternatives",
        "best sales software", "Ploid alternatives"]
    assert buyer_queries(rivals, 3) == buyer_queries(rivals, 10)[:3]
    assert buyer_queries([], 10) == []


def test_share_of_search_counts_who_shows_up_for_each_query() -> None:
    r = SearchResult
    search = Search({})
    answers = {"best sales prospecting software": [
        r("https://www.g2.com/categories/x", "G2", None, 0),
        r("https://blog.rival.com/best-tools", "Rival", None, 1),
        r("https://you.com/", "You", None, 2)],
        "sales prospecting software for SaaS": [r("https://rival.com/saas", "R", None, 0)]}

    async def by_query(query: str, n: int, *a: Any, **k: Any) -> tuple[str, list[Any]]:
        search.asked.append(query)
        return "fake", answers.get(query, [])

    search.search = by_query  # type: ignore[method-assign]
    got = asyncio.run(share_of_search(
        ["best sales prospecting software", "sales prospecting software for SaaS"], search,
        {"you.com": "You", "rival.com": "Rival", "other.com": "Other"}))  # fmt: skip
    assert got["value"]["share"] == {"rival.com": 2, "you.com": 1, "other.com": 0}
    assert got["value"]["queries"][0] == {"query": "best sales prospecting software",
                                          "found": {"rival.com": 2, "you.com": 3}, "named": {}}
    assert "not Google" in got["note"]
    assert asyncio.run(share_of_search([], search, {}))["status"] == "unavailable"
    assert asyncio.run(share_of_search(["q"], None, {}))["status"] == "unavailable"


def _post(channel: str, title: str, published: str | None, text: str = "",
          url: str | None = None) -> dict[str, Any]:  # fmt: skip
    return {"channel": channel, "url": url or f"{SITE}/{channel}/{title[:6]}", "title": title,
            "published": published, "text": text}


POSTS = [
    _post("Blog", "Launching Rival AI agents", "2026-11-02", "agents for #outbound"),
    _post("LinkedIn", "Launching Rival AI agents", "2026-11-03", "Book a demo #outbound",
          "https://www.linkedin.com/posts/rival-hq_a"),
    _post("YouTube", "Rival agents demo", "2026-11-10", "Black Friday: 30% off annual plans"),
    _post("Instagram", "Agency life", "2026-06-01", "For agencies"),
]


def model(answers: dict[str, dict[str, Any]], raw: str | None = None) -> PageReader:
    """A model tagging each line whose text holds a key with that key's answer."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body["messages"][0]["content"])
        lines = [x for x in body["messages"][1]["content"].splitlines() if x.startswith("[e")]
        tags = [{"e": x[1:].split("]")[0], **a} for x in lines
                for w, a in answers.items() if w in x]  # fmt: skip
        content = raw if raw is not None else json.dumps({"tags": tags})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    reader = PageReader(LlmSettings(base_url="http://localhost:11434/v1", model="m"),
                        httpx.MockTransport(handler))  # fmt: skip
    reader.seen = seen  # type: ignore[attr-defined]
    return reader


LLM = Settings(llm=LlmSettings(base_url="http://localhost:11434/v1", model="m"))


def test_tags_come_only_from_the_closed_lists() -> None:
    reader = model({"agents": {"product": "rival agents", "segment": "SaaS",
                               "theme": "AI automation", "category": "product PROMOTION"},
                    "Agency": {"product": "Made-up product", "segment": "Agencies",
                               "theme": "made-up theme", "category": "made-up kind"}})  # fmt: skip
    got = tag_items(reader, LLM, POSTS, ["Rival Agents"], ["SaaS", "Agencies"])
    assert got[0] == {"product": "Rival Agents", "segment": "SaaS", "theme": "AI automation",
                      "category": "Product promotion"}
    assert got[3] == {"product": None, "segment": "Agencies", "theme": None, "category": None}
    assert "Founder-led" in reader.seen[0]  # type: ignore[attr-defined]
    assert "Rival Agents" in reader.seen[0]  # type: ignore[attr-defined]


def test_a_tag_on_a_line_that_does_not_exist_or_an_unusable_answer_is_dropped() -> None:
    bad = model({}, raw=json.dumps({"tags": [{"e": "e99", "theme": "price"}]}))
    assert tag_items(bad, LLM, POSTS, [], []) == {}
    assert tag_items(model({}, raw="no json"), LLM, POSTS, [], []) == {}


def test_marketing_summarises_each_channel_campaigns_and_cross_posting() -> None:
    tags = {0: {"product": "Rival Agents", "segment": "SaaS", "theme": "AI automation"},
            1: {"product": "Rival Agents", "segment": None, "theme": "AI automation"},
            2: {"product": "Rival Agents", "segment": None, "theme": None}}
    got = marketing(POSTS, tags, ["Instagram", "LinkedIn", "TikTok", "YouTube"], NOW)
    ch = got["channels"]["value"]
    assert ch["LinkedIn"]["items_90d"] == 1 and ch["LinkedIn"]["last_post"] == "2026-11-03"
    assert ch["LinkedIn"]["products"] == [["Rival Agents", 1]]
    assert ch["YouTube"]["offers"] == ["limited-time offer", "percentage discount"]
    assert ch["Instagram"]["items_90d"] == 0  # only an old post
    assert ch["TikTok"] == {"items_90d": 0, "last_post": None, "note": "linked; no post collected"}
    names = {(c["kind"], c["name"]) for c in got["campaigns"]["value"]}
    assert ("product", "Rival Agents") in names and ("hashtag", "#outbound") in names
    agents = next(c for c in got["campaigns"]["value"] if c["name"] == "Rival Agents")
    assert agents["channels"] == ["Blog", "LinkedIn", "YouTube"]
    assert (agents["from"], agents["to"], agents["items"]) == ("2026-11-02", "2026-11-10", 3)
    assert got["distribution"]["value"] == [{"title": "Launching Rival AI agents",
                                             "channels": ["Blog", "LinkedIn"]}]  # fmt: skip
    assert got["promoted"]["value"] == ["Rival Agents"]
    assert got["themes"]["value"] == ["AI automation"]
    assert got["segments"]["value"] == ["SaaS"]
    assert got["offers"]["value"] == ["limited-time offer", "percentage discount"]


def test_marketing_with_nothing_collected_is_unavailable() -> None:
    got = marketing([], {}, [], NOW)
    assert all(f["status"] == "unavailable" for f in got.values())


def _pack(platforms: list[str], channels: dict[str, Any], offers: list[str],
          campaigns: list[str], pages: list[str]) -> dict[str, Any]:  # fmt: skip
    posts = [{"channel": "Website", "url": u, "title": u} for u in pages]
    return {"channels": {"platforms": _f(platforms), "posts": _f(posts)},
            "pricing": {"offers": _f(offers)},
            "marketing": {"channels": _f(channels),
                          "campaigns": _f([{"kind": "product", "name": n} for n in campaigns])}}


def test_changes_since_the_previous_analysis() -> None:
    old = _pack(["LinkedIn", "X"], {"LinkedIn": {"items_90d": 2, "products": [["A", 2]],
                                                 "themes": [["price", 1]], "offers": []}},
                ["promo code"], ["A"], [f"{SITE}/lp/old"])  # fmt: skip
    new = _pack(["LinkedIn", "TikTok"], {"LinkedIn": {"items_90d": 9, "products": [["B", 3]],
                                                      "themes": [["price", 2]],
                                                      "offers": ["limited-time offer"]}},
                ["limited-time offer"], ["B"], [f"{SITE}/lp/old", f"{SITE}/lp/new"])  # fmt: skip
    got = changes(old, new, "2026-11-01")
    v = got["value"]
    assert v["channels_added"] == ["TikTok"] and v["channels_dropped"] == ["X"]
    assert v["cadence"] == [{"channel": "LinkedIn", "before": 2, "now": 9}]
    assert v["offers_new"] == ["limited-time offer"] and v["offers_ended"] == ["promo code"]
    assert v["products_new"] == ["B"] and "themes_new" not in v
    assert v["campaigns_new"] == ["B"]
    assert v["pages_new"] == [f"{SITE}/lp/new"]
    assert "2026-11-01" in got["note"]
    assert got["citations"] == [{"url": f"{SITE}/lp/new", "quote": f"{SITE}/lp/new"}]
    same = changes(new, new, "2026-11-01")
    assert same["value"] == {} and "nothing changed" in same["note"]
    assert changes(None, new, None)["status"] == "unavailable"


def test_collect_joins_every_source_and_says_why_one_gave_nothing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return response(200, b"User-agent: *\nAllow: /\n")
        return response(200, RSS, **{"Content-Type": "application/rss+xml"})

    pages = [site_page("/", "", head=FEED_LINK), site_page("/lp/black-friday", "<h1>Deal</h1>")]
    search = Search({"linkedin.com": [SearchResult(
        "https://www.linkedin.com/posts/rival-hq_x", "Rival", "2026-11-04", 0, "hi")]})

    async def run() -> dict[str, Any]:
        settings = replace(Settings(), identity=IDENTITY)
        web = Web.open(settings, httpx.MockTransport(handler))
        try:
            return await collect(pages, PROFILES | {"YouTube": "https://youtube.com/@r"}, "Rival",
                                 web, search, settings, NOW)  # fmt: skip
        finally:
            await web.aclose()

    got = asyncio.run(run())
    assert [p["channel"] for p in got["value"]] == ["Website", "Blog", "Blog", "LinkedIn"]
    assert "YouTube: no YouTube API key" in got["note"]
    assert "blog: from its feed" in got["note"]


def test_changes_against_a_pack_from_before_marketing_was_read_claim_nothing_new() -> None:
    new = _pack(["LinkedIn"], {"LinkedIn": {"items_90d": 9, "products": [["B", 3]],
                                            "offers": ["limited-time offer"]}},
                ["promo code"], ["B"], [f"{SITE}/lp/new"])  # fmt: skip
    old = {"channels": {"platforms": _f(["LinkedIn", "X"])}, "pricing": {"offers": _f([])}}
    got = changes(old, new, "2026-11-16")
    assert got["value"] == {"channels_dropped": ["X"], "offers_new": ["promo code"]}
    assert "did not read its marketing" in got["note"]


def test_undated_posts_are_counted_and_a_bare_name_is_not_cross_posting() -> None:
    posts = [_post("X", "Snov.io", None, url="https://x.com/s/status/1"),
             _post("Facebook", "Snov.io", None, url="https://facebook.com/s/posts/1")]
    got = marketing(posts, {}, [], NOW)
    assert got["channels"]["value"]["X"]["undated"] == 1
    assert got["channels"]["value"]["X"]["items_90d"] == 0
    assert got["distribution"]["status"] == "unavailable"


def test_share_of_search_counts_a_party_named_in_a_best_tools_list() -> None:
    answers = [SearchResult("https://www.g2.com/best", "Best tools: Snov.io, Rival and more",
                            None, 0, "Compare Snov.io with Clay"),
               SearchResult("https://snov.io/", "Snov.io", None, 1)]
    search = Search({})

    async def any_query(*a: Any, **k: Any) -> tuple[str, list[Any]]:
        return "fake", answers

    search.search = any_query  # type: ignore[method-assign]
    got = asyncio.run(share_of_search(["q"], search, {"clay.com": "you", "snov.io": "Snov.io",
                                                       "rival.com": "Rival"}, "Clay"))
    row = got["value"]["queries"][0]
    assert row["found"] == {"snov.io": 2}
    assert row["named"] == {"snov.io": [1], "rival.com": [1], "clay.com": [1]}
    assert got["value"]["share"] == {"clay.com": 1, "snov.io": 1, "rival.com": 1}


def test_a_rival_does_not_score_on_its_own_alternatives_search() -> None:
    answers = [SearchResult("https://freckle.io/", "Freckle", None, 0),
               SearchResult("https://blog.example.com/x", "Freckle alternatives: Clay", None, 1)]
    search = Search({})

    async def any_query(*a: Any, **k: Any) -> tuple[str, list[Any]]:
        return "fake", answers

    search.search = any_query  # type: ignore[method-assign]
    got = asyncio.run(share_of_search(["Freckle alternatives"], search,
                                      {"clay.com": "you", "freckle.io": "Freckle"}, "Clay"))
    assert got["value"]["queries"][0] == {"query": "Freckle alternatives", "found": {},
                                          "named": {"clay.com": [2]}}  # fmt: skip
    assert got["value"]["share"] == {"clay.com": 1, "freckle.io": 0}


def test_post_dates_read_from_x_linkedin_and_tiktok_ids() -> None:
    assert id_date("https://x.com/snov_io/status/2120091388041920550", NOW) == date(2026, 11, 10)
    assert id_date("https://www.linkedin.com/posts/zoominfo_x-activity-7519405067679039488-Aq3X",
                   NOW) == date(2026, 10, 23)  # fmt: skip
    tiktok = (int(datetime(2026, 9, 1, tzinfo=UTC).timestamp()) << 32) + 123
    assert id_date(f"https://www.tiktok.com/@brand/video/{tiktok}", NOW) == date(2026, 9, 1)
    assert id_date("https://www.facebook.com/brand/posts/123", NOW) is None
    assert id_date("https://x.com/a/status/9" + "9" * 18, NOW) is None  # not a plausible date


def test_social_posts_dated_by_id_once_each_and_tiktok_searched() -> None:
    r = SearchResult
    fb = "https://www.facebook.com/rivalapp/posts/sales-navigator-does-the-targeting"
    tiktok = (int(datetime(2026, 10, 1, tzinfo=UTC).timestamp()) << 32) + 5
    search = Search({
        "x.com": [r("https://x.com/rivalhq/status/2120091388041920550", "Rival", None)],
        "facebook.com": [r(f"{fb}/1694172856054330", "Sales Navigator, then Rival", None),
                         r(f"{fb}/1694192959385653", "Sales Navigator added", None)],
        "tiktok.com": [r(f"https://www.tiktok.com/@rival/video/{tiktok}", "Rival", None)]})
    profiles = {**PROFILES, "TikTok": "https://www.tiktok.com/@rival"}
    got = asyncio.run(social_posts("Rival", profiles, search, NOW, max_queries=5))
    assert [(p["channel"], p["published"]) for p in got["value"]] == [
        ("Facebook", None), ("X", "2026-11-10"), ("TikTok", "2026-10-01")]


def test_buyer_queries_worded_for_business_people_and_local_shops() -> None:
    rivals = [{"name": "Bombas", "pack": {"business": {"category": _f("socks")}}}]
    shop = {"business": {"customer_type": _f("b2c"), "delivery": _f("offline"),
                         "headquarters": _f("San Francisco, California")}}
    brand = {"business": {"customer_type": _f("direct_to_consumer"), "delivery": _f("online")}}
    assert buyer_queries(rivals, 10, shop) == ["Bombas alternatives", "best socks in San Francisco"]
    assert buyer_queries(rivals, 10, brand) == ["Bombas alternatives", "best socks"]
    assert buyer_queries(rivals, 10) == ["Bombas alternatives", "best socks tools"]


def test_a_capitalised_name_is_not_found_in_a_common_word() -> None:
    answers = [SearchResult("https://pottery.example/", "Air-dry clay for kids", None, 0)]
    search = Search({})

    async def any_query(*a: Any, **k: Any) -> tuple[str, list[Any]]:
        return "fake", answers

    search.search = any_query  # type: ignore[method-assign]
    got = asyncio.run(share_of_search(["q"], search, {"clay.com": "you"}, "Clay"))
    assert got["value"]["share"] == {"clay.com": 0}


def test_blog_posts_find_a_feed_no_page_announces() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return response(200, b"User-agent: *\nAllow: /\n")
        if request.url.path == "/blogs/news.atom":
            return response(200, ATOM, **{"Content-Type": "application/atom+xml"})
        return response(404)

    [got] = _blog([[site_page("/", "")]], handler)
    assert got["note"] == f"from its feed {SITE}/blogs/news.atom"
    assert [p["title"] for p in got["value"]] == ["Atom post"]


def test_a_custom_youtube_url_is_tried_as_a_handle() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["forHandle"] == "@rival"
        return httpx.Response(200, json={"items": []})

    assert _youtube("https://www.youtube.com/c/rival", handler)["status"] == "unavailable"


def test_consumer_offers_are_read_from_posts() -> None:
    post = _post("Instagram", "Free shipping this weekend", "2026-11-10",
                 "Buy one get one on socks. Summer sale ends Sunday. Join our rewards club.")
    assert offers_in(post) == ["free shipping", "bundle or multi-buy", "seasonal sale",
                               "loyalty or referral reward"]


def test_collect_takes_api_and_imported_posts_first_and_skips_their_search() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return response(404, b"")

    search = Search({"linkedin.com": [SearchResult(
        "https://www.linkedin.com/posts/rival-hq_x", "Rival", "2026-11-04", 0, "snippet")]})
    extra = [{"channel": "LinkedIn", "url": "https://www.linkedin.com/posts/rival-hq_x/",
              "title": None, "published": "2026-11-04", "text": "imported", "likes": 9},
             {"channel": "Instagram", "url": "https://www.instagram.com/p/A/", "title": None,
              "published": "2026-11-01", "text": "from the API", "likes": 3}]  # fmt: skip

    async def run() -> dict[str, Any]:
        settings = replace(Settings(), identity=IDENTITY)
        web = Web.open(settings, httpx.MockTransport(handler))
        try:
            return await collect([], PROFILES, "Rival", web, search, settings, NOW,
                                 extra=extra, covered={"Instagram"})  # fmt: skip
        finally:
            await web.aclose()

    got = asyncio.run(run())
    social = [p for p in got["value"] if p["channel"] in ("LinkedIn", "Instagram")]
    # The search copy of the imported post is the same post: the import, with metrics, wins.
    assert [(p["channel"], p["text"]) for p in social] == [
        ("LinkedIn", "imported"), ("Instagram", "from the API")]
    assert all("instagram.com" not in asked[1] for asked in search.asked)


def test_a_catalogue_or_investor_feed_is_not_the_blog() -> None:
    def link(href: str) -> list[Any]:
        return [site_page("/", "", head=f'<link rel="alternate" type="application/rss+xml" '
                                        f'href="{href}">')]  # fmt: skip

    for bad in ("https://investors.nike.com/news-events/press-releases/rss",
                "https://ir.rival.example/rss", "/investor-relations/feed",
                "/collections/all-products.atom", "/products.atom"):
        assert feed_url(link(bad)) is None, bad
    assert feed_url(link("/blog/feed")) == f"{SITE}/blog/feed"


def test_campaigns_come_only_from_the_last_90_days() -> None:
    def post(day: str, n: int) -> dict[str, Any]:
        return {"channel": "Blog", "url": f"{SITE}/p{n}", "title": f"Post {n}", "published": day,
                "text": "#rothys"}  # fmt: skip

    old = [post("2025-01-17", 1), post("2025-01-20", 2)]
    assert marketing(old, {}, [], NOW)["campaigns"]["status"] == "unavailable"
    fresh = [post("2026-10-17", 3), post("2026-10-20", 4)]
    got = marketing(old + fresh, {}, [], NOW)["campaigns"]["value"]
    assert [(c["name"], c["items"]) for c in got] == [("#rothys", 2)]
    assert got[0]["from"] == "2026-10-17"


def test_buyer_queries_use_the_first_item_of_a_category_list() -> None:
    def q(category: str, you: dict[str, Any] | None = None) -> list[str]:
        return buyer_queries([{"name": "X", "pack": {"business": {"category": _f(category)}}}],
                             10, you)[1:]  # fmt: skip

    brand = {"business": {"customer_type": _f("b2c"), "delivery": _f("online")}}
    assert q("Athletic footwear, apparel, equipment, and accessories", brand) \
        == ["best athletic footwear"]  # fmt: skip
    assert q("Fashion & lifestyle", brand) == ["best fashion"]
    assert q("CRM software; sales tools") == ["best CRM software"]
    assert q(" , ") == []


GROUP = "group discount (student, military, nonprofit or startup)"


def test_offers_are_read_from_the_words_that_announce_them() -> None:
    def kinds(text: str) -> list[str]:
        return offers_in(_post("Web", "", "2026-11-10", text))

    # A second-pair saving is not an annual plan; a billing period next to one is.
    assert kinds("Add a second pair in any color and save 20%") == []
    assert kinds("Mix & match, save 20% on your second pair") == ["bundle or multi-buy"]
    assert kinds("Monthly Annual ∙ Save 10%") == ["annual or volume discount"]
    assert kinds("Yearly SAVE 18%") == ["annual or volume discount"]
    # A footer link to a student discount is not a startup or nonprofit programme.
    assert kinds("Shipping and Delivery Returns Student Discount Terms") == [GROUP]
    assert kinds("Military discount for veterans") == [GROUP]
    # "first Order" in a contract is not a first-order discount; a welcome saving is.
    assert kinds("as set forth in Customer's first Order, and continuing for the billing "
                 "period Customer selects") == []
    assert kinds("Join & save 10% on your first order.") == ["first-order discount"]
    # Telling customers to offer free shipping is not offering it.
    assert kinds("Always offer free shipping over $75. Sign off as the team.") == []
    assert kinds("You've qualified for free shipping!") == ["free shipping"]
