"""A competitor's marketing channels (analysis.py, spec E): what it posts where, how
often, what it promotes, its campaigns and how that changes. Public activity only:
its blog feed (fetched under robots.txt), its YouTube uploads (the official API), and
the posts a search provider holds for its LinkedIn, Instagram and Facebook profiles
(those sites are never fetched). Reach, engagement and spend are not public."""

from __future__ import annotations

import html
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import etree

from .commercial import OFFER_KINDS
from .compare import CONSUMER_TYPES, THEMES
from .config import Settings, YoutubeSettings
from .content import content_type
from .extract.llm import LlmError, PageReader
from .fetch.http import HttpFetcher
from .funnel import page_kind
from .identity import external_id
from .pack import SitePage, cite, fact, unavailable
from .parse.structured import parse_datetime
from .policy import PolicyEngine
from .profile import _json
from .robots import RobotsCache
from .search import SearchError
from .urls import InvalidUrl, registrable_domain, url_host

FEED_TYPES = frozenset({"application/rss+xml", "application/atom+xml", "application/rdf+xml",
                        "application/xml", "text/xml"})  # fmt: skip
_LINK_TAG = re.compile(rb"<link\b[^>]*>", re.I)
_FEED_TYPE = re.compile(rb"application/(?:rss|atom)\+xml", re.I)
_HREF = re.compile(rb"""href\s*=\s*["']([^"']+)""", re.I)
_TAGS = re.compile(r"<[^>]+>")
_DATES = ("pubDate", "published", "date", "updated", "issued")
MAX_TEXT = 300
MAX_CITED = 5
POSTS_DAYS = 365
CADENCE_MONTHS = 6


@dataclass
class Web:
    """One analysis job's guarded fetching of single pages off a rival's crawl (robots.txt
    always applies; links are never followed)."""

    fetcher: HttpFetcher
    policy: PolicyEngine

    @classmethod
    def open(cls, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> Web:
        fetcher = HttpFetcher(settings.fetch, settings.identity, settings.urls,
                              transport=transport)  # fmt: skip
        robots = RobotsCache(fetcher, settings.robots, settings.identity.product_token)
        return cls(fetcher, PolicyEngine(robots, lambda _url: True))

    async def aclose(self) -> None:
        await self.fetcher.aclose()


def _clean(text: str | None) -> str:
    """Feed text as plain words: markup and entities out, spaces folded, cut short."""
    return " ".join(html.unescape(_TAGS.sub(" ", text or "")).split())[:MAX_TEXT]


# Feeds that are not a blog: a shop's product catalogue (Shopify collections/products) and
# investor relations (an investor/ir host or path, SEC filings).
_NOT_A_BLOG = re.compile(
    r"//(?:investors?|ir)\.|/collections/|/products?(?:[/.?]|$)|investor|/ir/|sec[-_]?filings",
    re.I)  # fmt: skip


def feed_url(site: list[SitePage]) -> str | None:
    """The blog's RSS/Atom feed its pages announce (not a comments, catalogue or investor
    feed)."""
    for p in site:
        for tag in _LINK_TAG.findall(p.html):
            href = _HREF.search(tag)
            if _FEED_TYPE.search(tag) and href:
                url = urljoin(p.url, html.unescape(href.group(1).decode("utf-8", "replace")))
                if "comments" not in url.lower() and not _NOT_A_BLOG.search(url):
                    return url
    return None


def _local(el: Any) -> str:
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def _child(el: Any, *names: str) -> Any:
    return next((c for c in el if _local(c) in names), None)


def _when(text: str | None) -> date | None:
    """An RSS (RFC 822) or Atom (ISO 8601) date."""
    if not text or not text.strip():
        return None
    try:
        return parsedate_to_datetime(text.strip()).date()
    except (TypeError, ValueError, IndexError):
        parsed = parse_datetime(text)
        return parsed.date() if parsed else None


def parse_feed(body: bytes, base: str, channel: str = "Blog") -> list[dict[str, Any]]:
    """The posts of an RSS or Atom feed, newest as listed. Entities are never resolved
    and nothing is fetched (a feed is someone else's XML)."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False,
                             recover=True, huge_tree=False)  # fmt: skip
    try:
        root = etree.fromstring(body, parser)
    except etree.XMLSyntaxError:
        return []
    if root is None:
        return []
    out: list[dict[str, Any]] = []
    for el in root.iter():
        if _local(el) not in ("item", "entry"):
            continue
        link = _child(el, "link")
        href = (link.get("href") or link.text or "").strip() if link is not None else ""
        if not href:
            continue
        title = _child(el, "title")
        when = _when(next((c.text for c in el if _local(c) in _DATES), None))
        text = _child(el, "description", "summary", "content")
        out.append({
            "channel": channel, "url": urljoin(base, href),
            "title": _clean(title.text if title is not None else None) or None,
            "published": when.isoformat() if when else None,
            "text": _clean(text.text if text is not None else None),
            "categories": [c for c in (_clean(x.get("term") or x.text) for x in el
                                       if _local(x) == "category") if c],
        })  # fmt: skip
    return out


def cadence(posts: list[dict[str, Any]], now: datetime,
            months: int = CADENCE_MONTHS) -> list[list[Any]]:  # fmt: skip
    """Posts per calendar month for the last ``months`` months, oldest first."""
    keys = []
    y, m = now.year, now.month
    for _ in range(months):
        keys.append(f"{y:04d}-{m:02d}")
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    counts = dict.fromkeys(reversed(keys), 0)
    for p in posts:
        month = (p.get("published") or "")[:7]
        if month in counts:
            counts[month] += 1
    return [[k, n] for k, n in counts.items()]


def _recent(posts: list[dict[str, Any]], now: datetime, days: int) -> list[dict[str, Any]]:
    since = (now.date().toordinal() - days)
    return [p for p in posts
            if p.get("published") and date.fromisoformat(p["published"]).toordinal() >= since]


# Where blogs keep their feed when no page announces it: WordPress, static sites,
# Shopify ("news" is its default blog). Tried in order, each under robots.txt.
FEED_GUESSES = ("/feed", "/rss.xml", "/blog/rss.xml", "/blogs/news.atom")


async def blog_posts(site: list[SitePage], web: Web, now: datetime) -> dict[str, Any]:
    """The posts of the last year in its blog feed: the one its pages announce, else the
    first of the usual feed addresses that answers with posts."""
    announced = feed_url(site)
    if announced is None and not site:
        return unavailable("its pages announce no RSS/Atom feed")
    origin = "{0.scheme}://{0.netloc}".format(urlsplit(site[0].url)) if site else ""
    urls = [announced] if announced else [origin + g for g in FEED_GUESSES]
    why = "its pages announce no RSS/Atom feed and none is at the usual addresses"
    for url in urls:  # a guess that fails says nothing: the default reason stands
        decision = await web.policy.check(url, external=True)
        if not decision.allowed:
            if announced:
                why = f"its feed is refused ({decision.reason}: robots.txt or policy)"
            continue
        result = await web.fetcher.fetch(url, FEED_TYPES)
        if not result.ok or not result.body:
            if announced:
                why = f"its feed could not be read ({result.error or result.status})"
            continue
        posts = _recent(parse_feed(result.body, result.final_url), now, POSTS_DAYS)
        if not posts:
            if announced:
                why = "its feed holds no dated post from the last year"
            continue
        return fact(posts, [cite(p["url"], p["title"] or p["url"]) for p in posts[:MAX_CITED]],
                    note=f"from its feed {url}")
    return unavailable(why)


# A video's kind from its title, first match wins.
_VIDEO_KINDS = [
    ("webinar", r"webinar|live session|livestream|\blive\b"),
    ("demo", r"\bdemo\b|walkthrough|product tour|overview"),
    ("customer story", r"customer|case study|success story|testimonial"),
    ("tutorial", r"tutorial|how to|how-to|guide|tips|\blearn\b"),
    ("launch", r"introducing|launch|announcing|\bnew\b"),
]  # fmt: skip


def video_kind(title: str | None) -> str | None:
    t = (title or "").lower()
    return next((kind for kind, pattern in _VIDEO_KINDS if re.search(pattern, t)), None)


def _channel_query(profile_url: str) -> dict[str, str] | None:
    """The channels.list filter for a YouTube profile URL; None for a /c/ custom URL,
    which the API cannot look up."""
    ext = external_id(profile_url)
    if ext is None or ext.source_type != "youtube":
        return None
    kind, _, rest = ext.external_id.partition("/")
    if ext.external_id.startswith("@"):
        return {"forHandle": ext.external_id}
    if kind == "channel":
        return {"id": rest}
    if kind == "user":
        return {"forUsername": rest}
    if kind == "c":  # a custom URL the API cannot look up; it is usually also the handle
        return {"forHandle": f"@{rest}"}
    return None


def _count(value: Any) -> int | None:
    """A YouTube statistic (a digit string); None when hidden or absent."""
    return int(value) if isinstance(value, str) and value.isdigit() else None


async def youtube_videos(profile_url: str, settings: YoutubeSettings,
                         transport: httpx.AsyncBaseTransport | None = None
                         ) -> dict[str, Any]:  # fmt: skip
    """The channel's latest public uploads through the official YouTube Data API: title,
    date, description and public view count. The key goes in a header, never a URL."""
    if not settings.api_key:
        return unavailable("no YouTube API key (GTM__YOUTUBE__API_KEY)")
    query = _channel_query(profile_url)
    if query is None:
        return unavailable(f"{profile_url} is not a channel the YouTube API can look up")
    base = settings.endpoint.rstrip("/")
    headers = {"x-goog-api-key": str(settings.api_key)}
    try:
        async with httpx.AsyncClient(timeout=settings.timeout, transport=transport,
                                     headers=headers, trust_env=False) as client:  # fmt: skip
            got = await client.get(f"{base}/channels",
                                   params={"part": "contentDetails", **query})  # fmt: skip
            if got.status_code != 200:
                return unavailable(f"the YouTube API answered {got.status_code}")
            items = got.json().get("items") or []
            uploads = (((items[0] if items else {}).get("contentDetails") or {})
                       .get("relatedPlaylists") or {}).get("uploads")  # fmt: skip
            if not uploads:
                return unavailable(f"the YouTube API knows no channel at {profile_url}")
            got = await client.get(f"{base}/playlistItems", params={
                "part": "contentDetails", "playlistId": uploads,
                "maxResults": settings.max_videos})  # fmt: skip
            if got.status_code != 200:
                return unavailable(f"the YouTube API answered {got.status_code}")
            ids = [i["contentDetails"]["videoId"] for i in got.json().get("items") or []
                   if isinstance((i.get("contentDetails") or {}).get("videoId"), str)]  # fmt: skip
            if not ids:
                return unavailable("its YouTube channel has no public uploads")
            got = await client.get(f"{base}/videos",
                                   params={"part": "snippet,statistics", "id": ",".join(ids)})
            if got.status_code != 200:
                return unavailable(f"the YouTube API answered {got.status_code}")
            videos = got.json().get("items") or []
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return unavailable("the YouTube API could not be read")
    out: list[dict[str, Any]] = []
    for v in videos:
        snip = v.get("snippet") or {}
        stats = v.get("statistics") or {}
        when = parse_datetime(snip.get("publishedAt"))
        out.append({
            "channel": "YouTube", "url": f"https://www.youtube.com/watch?v={v.get('id')}",
            "title": _clean(snip.get("title")) or None,
            "published": when.date().isoformat() if when else None,
            "text": _clean(snip.get("description")),
            "views": _count(stats.get("viewCount")), "likes": _count(stats.get("likeCount")),
            "comments": _count(stats.get("commentCount")), "media": "video",
            "kind": video_kind(snip.get("title")),
        })  # fmt: skip
    if not out:
        return unavailable("its YouTube channel has no public uploads")
    return fact(out, [cite(v["url"], v["title"] or v["url"]) for v in out[:MAX_CITED]],
                note="from the YouTube Data API; views, likes and comments are public, "
                     "watch time is not")


# Social platforms read through the search provider's index (never fetched): the
# domains to search, and the path of a post by the profile ``{id}`` (its handle,
# regex-escaped). Instagram post paths carry no handle: a post counts when its title or
# excerpt names the handle.
_SOCIAL_SEARCH: dict[str, tuple[tuple[str, ...], str]] = {
    "LinkedIn": (("linkedin.com",), r"/posts/{id}_"),
    "Instagram": (("instagram.com",), r"(?:/{id})?/(?:p|reels?)/[^/]+"),
    "Facebook": (("facebook.com",), r"/{id}/(?:posts|videos|reels?|photos)/"),
    "X": (("x.com", "twitter.com"), r"/{id}/status/\d+"),
    "TikTok": (("tiktok.com",), r"/@{id}/video/\d+"),
}  # fmt: skip
SOCIAL_DAYS = 90
SOCIAL_RESULTS = 10
# Post ids that carry their creation time (search copies rarely carry a date): X and
# LinkedIn ids hold milliseconds in their top bits (X from its 2010 epoch), TikTok's
# seconds in its top 32.
_ID_DATES: list[tuple[re.Pattern[str], Callable[[int], float]]] = [
    (re.compile(r"/status/(\d{15,})"), lambda i: ((i >> 22) + 1288834974657) / 1000),
    (re.compile(r"activity[-:](\d{19})"), lambda i: (i >> 22) / 1000),
    (re.compile(r"/video/(\d{15,})"), lambda i: i >> 32),
]  # fmt: skip


def id_date(url: str, now: datetime) -> date | None:
    """When a post was made, read from its id in ``url`` (X, LinkedIn, TikTok); None
    when the url carries no such id or it reads as no plausible date."""
    for pattern, seconds in _ID_DATES:
        if m := pattern.search(url):
            when = datetime.fromtimestamp(seconds(int(m.group(1))), now.tzinfo).date()
            return when if date(2006, 1, 1) <= when <= now.date() else None
    return None


def _post_key(channel: str, url: str) -> tuple[str, str]:
    """One post however its url is written: no query, no trailing slash, and a slugged
    post's trailing id dropped (Facebook gives one post several)."""
    path = urlsplit(url).path.rstrip("/").lower()
    stripped = re.sub(r"/\d+$", "", path)
    return channel, stripped if "-" in stripped.rsplit("/", 1)[-1] else path


def _handle(platform: str, profile_url: str) -> str | None:
    ext = external_id(profile_url)
    if ext is None:
        return None
    handle = ext.external_id.rsplit("/", 1)[-1].lstrip("@")
    return handle if platform != "LinkedIn" or ext.external_id.startswith("company/") else None


def _own_post(platform: str, handle: str, url: str, words: str) -> bool:
    path = urlsplit(url).path.lower()
    pattern = _SOCIAL_SEARCH[platform][1].format(id=re.escape(handle.lower()))
    if not re.match(pattern + "$" if platform == "X" else pattern, path):
        return False
    return platform != "Instagram" or f"/{handle.lower()}/" in path or \
        handle.lower() in words.lower()  # fmt: skip


async def social_posts(name: str, profiles: dict[str, str], search: Any, now: datetime,
                       max_queries: int) -> dict[str, Any]:  # fmt: skip
    """The last 90 days' posts the search provider holds for the competitor's LinkedIn,
    Instagram, Facebook, X and TikTok profiles: one search per platform, results kept
    only when they are posts by that profile, each once. The platforms themselves are
    never fetched."""
    if search is None:
        return unavailable("no search provider configured")
    wanted = [(p, h) for p in _SOCIAL_SEARCH
              if p in profiles and (h := _handle(p, profiles[p]))][:max_queries]  # fmt: skip
    if not wanted:
        return unavailable("no LinkedIn, Instagram, Facebook, X or TikTok profile to search")
    since = date.fromordinal(now.date().toordinal() - SOCIAL_DAYS).isoformat()
    posts: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    failed = []
    for platform, handle in wanted:
        try:
            _, results = await search.search(f'"{name}"', SOCIAL_RESULTS,
                                             _SOCIAL_SEARCH[platform][0], (),
                                             start_published=since)  # fmt: skip
        except SearchError:
            failed.append(platform)
            continue
        for r in results:
            words = f"{r.title or ''} {r.snippet or ''}"
            key = _post_key(platform, r.url)
            if _own_post(platform, handle, r.url, words) and key not in seen:
                seen.add(key)
                given = parse_datetime(r.published)
                when = given.date() if given else id_date(r.url, now)
                posts.append({"channel": platform, "url": r.url, "title": _clean(r.title) or None,
                              "published": when.isoformat() if when else None,
                              "text": _clean(r.snippet)})  # fmt: skip
    if not posts:
        why = f"search failed for {', '.join(failed)}" if failed else \
            "the search index holds no recent post by its profiles"  # fmt: skip
        return unavailable(why)
    return fact(posts, [cite(p["url"], p["title"] or p["text"] or p["url"])
                        for p in posts[:MAX_CITED]],
                note="posts the search index holds for its profiles, last 90 days: partial "
                     "coverage; the platforms are never fetched")  # fmt: skip


def _strings(value: Any) -> list[str]:
    """The strings in a fact's value, nested lists flattened, in order, once each."""
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, list):
        return list(dict.fromkeys(s for v in value for s in _strings(v)))
    return []


def _value(pack: dict[str, Any], facet: str, key: str) -> Any:
    f = (pack.get(facet) or {}).get(key)
    return f.get("value") if isinstance(f, dict) and f.get("status") in ("found", "inferred") \
        else None  # fmt: skip


_TOOL_WORDS = re.compile(r"\b(?:software|tools?|platforms?|apps?|solutions?)$", re.I)


def _best(category: str, you: dict[str, Any]) -> str:
    """"best <category>" as the company's buyers would search it: "... tools" for a
    business buyer, the bare category for people, "... in <city>" for a shop people
    walk into (offline delivery, its headquarters' city). A list of categories ("a, b & c")
    is its first item, lowercased but for acronyms; nothing left gives ""."""
    first = re.split(r"[,;&]", category)[0]
    category = " ".join(w if w.isupper() else w.lower() for w in first.split())
    if not category:
        return ""
    if _value(you, "business", "customer_type") not in CONSUMER_TYPES:
        return f"best {category}" + ("" if _TOOL_WORDS.search(category) else " tools")
    city = next(iter(_strings(_value(you, "business", "headquarters"))), "").split(",")[0]
    local = _value(you, "business", "delivery") == "offline" and city
    return f"best {category} in {city}" if local else f"best {category}"


def buyer_queries(rivals: list[dict[str, Any]], n: int,
                  you: dict[str, Any] | None = None) -> list[str]:  # fmt: skip
    """What a buyer weighing the read competitors (``rivals``: name, pack) would search:
    "<rival> alternatives" and "best <its category>" (from its own profile, worded for
    the company's buyers: ``_best``), alternating so both kinds stay when ``n`` is small."""
    out: list[str] = []
    for r in rivals:
        out.append(f"{r['name']} alternatives")
        category = next(iter(_strings(_value(r["pack"], "business", "category"))), None)
        if category and (best := _best(category, you or {})):
            out.append(best)
    return list(dict.fromkeys(out))[:max(n, 0)]


async def share_of_search(queries: list[str], search: Any, parties: dict[str, str],
                          you_name: str | None = None) -> dict[str, Any]:  # fmt: skip
    """Which of the company and its competitors (``parties``: registrable domain -> name)
    show up in the top results of each buyer query: its own page ranking (``found``:
    place, 1-based), or named in a result's title or excerpt, as in a "best tools" list
    (``named``: places of the results naming it)."""
    if search is None:
        return unavailable("no search provider configured")
    if not queries:
        return unavailable("no competitor was read to build buyer searches from")
    def called(domain: str, name: str) -> str:
        """How results name a party: its name; the company ("you") by ``you_name``, else
        its domain's first label ("clay" for clay.com)."""
        return name if name != "you" else you_name or domain.split(".")[0]

    def pattern(name: str) -> re.Pattern[str]:
        # A capitalised name matches as written: "Clay" the company, not clay the material.
        flags = 0 if any(ch.isupper() for ch in name) else re.I
        return re.compile(rf"(?<![\w.]){re.escape(name)}(?!\w)", flags)

    names = {d: pattern(called(d, n)) for d, n in parties.items()}
    rows, cites, failed = [], [], 0
    for q in queries:
        try:
            _, results = await search.search(q, SOCIAL_RESULTS, (), (), family="share")
        except SearchError:
            failed += 1
            continue
        found: dict[str, int] = {}
        named: dict[str, list[int]] = {}
        # "Freckle alternatives" is about Freckle: its results name it by definition, so
        # the party a query names does not score on it.
        subject = {d for d, named_as in names.items() if named_as.search(q)}
        for r in results:
            try:
                domain = registrable_domain(url_host(r.url))
            except InvalidUrl:
                continue
            place = r.position + 1
            if domain in parties and domain not in found and domain not in subject:
                found[domain] = place
                cites.append(cite(r.url, f"{q} #{place}"))
            words = f"{r.title or ''} {r.snippet or ''}"
            for d, named_as in names.items():
                if d != domain and d not in subject and named_as.search(words):
                    named.setdefault(d, []).append(place)
                    cites.append(cite(r.url, f"{q} #{place} names {parties[d]}"))
        rows.append({"query": q, "found": found, "named": named})
    if not rows:
        return unavailable(f"all {failed} buyer searches failed")
    share = {d: sum(d in row["found"] or d in row["named"] for row in rows) for d in parties}
    share = dict(sorted(share.items(), key=lambda kv: -kv[1]))
    return fact({"queries": rows, "share": share, "parties": parties},
                cites[:MAX_CITED * 2], "inferred",
                f"top {SOCIAL_RESULTS} results of {len(rows)} buyer searches through the "
                "search provider, its own page or named in a result: a proxy for search "
                "visibility, not Google ranks")


async def collect(site: list[SitePage], profiles: dict[str, str], name: str, web: Web,
                  search: Any, settings: Settings, now: datetime,
                  transport: httpx.AsyncBaseTransport | None = None, *,
                  extra: list[dict[str, Any]] | None = None,
                  covered: set[str] | frozenset[str] = frozenset(), extra_note: str = ""
                  ) -> dict[str, Any]:  # fmt: skip
    """Every post collected for one competitor: its campaign pages, blog feed, YouTube
    uploads and social posts; the note says what each source gave or why not.
    ``extra``: posts read elsewhere (Instagram's API, an operator import), kept over a
    search copy of the same post; the platforms in ``covered`` are not searched."""
    sources = {"blog": await blog_posts(site, web, now)}
    if "YouTube" in profiles:
        sources["YouTube"] = await youtube_videos(profiles["YouTube"], settings.youtube,
                                                  transport)  # fmt: skip
    sources["social"] = await social_posts(name, {p: u for p, u in profiles.items()
                                                  if p not in covered}, search, now,
                                           settings.analysis.max_social_queries)  # fmt: skip
    items = site_items(site) + list(extra or [])
    seen = {_post_key(it["channel"], it["url"]) for it in extra or []}
    cites = [cite(it["url"], it["title"] or it["text"] or it["url"]) for it in items[:MAX_CITED]]
    for f in sources.values():
        items += [it for it in f["value"] or [] if _post_key(it["channel"], it["url"]) not in seen]
        cites += f["citations"]
    note = "; ".join([f"{k}: {f['note'] or 'read'}" for k, f in sources.items()]
                     + ([extra_note] if extra_note else []))  # fmt: skip
    return fact(items, cites, note=note) if items else unavailable(note)


# -- what each channel promotes ------------------------------------------------------

MAX_TAGGED = 60
MAX_LINE = 240
# Kinds of post (spec F), closed list.
CATEGORIES = ("Educational", "Product promotion", "Customer testimonial", "Case study",
              "Brand awareness", "Offer/discount", "Industry update", "Founder-led",
              "User-generated")  # fmt: skip
TAG_SYSTEM = """You read ONE company's marketing: each numbered line is one of its posts,
videos, ads or campaign pages, with the channel it is on. For each line say which of the
company's products it promotes, which customer segment it speaks to, which theme it
carries and what kind of post it is, each ONLY from its list below, or null when none
fits.
Products: {products}
Segments: {segments}
Themes: {themes}
Kinds: {categories}
Answer {{"tags": [{{"e": "e3", "product": "...", "segment": "...", "theme": "...",
"category": "..."}}]}}, one item per line you can tag; "category" is the kind. Use only
the lines. Answer with JSON only."""
_E = re.compile(r"^e(\d+)$")
_HASHTAG = re.compile(r"(?<![\w&])#([A-Za-z]\w{2,})")
CAMPAIGN_DAYS = 30
TOP = 5
MIN_SHARED_WORDS = 4


def site_items(site: list[SitePage]) -> list[dict[str, Any]]:
    """Its campaign pages: landing pages, resources (ebooks, webinars) and events."""
    out = []
    for p in site:
        kind = page_kind(p.url, p.page.title)
        if kind in ("landing", "resources") or content_type(p.url, None) in ("webinar", "event"):
            when = p.page.published_at
            out.append({"channel": "Website", "url": p.url, "title": _clean(p.page.title) or None,
                        "published": when.date().isoformat() if when else None,
                        "text": _clean(p.page.description)})  # fmt: skip
    return out


def ad_items(pack: dict[str, Any]) -> list[dict[str, Any]]:
    """Its imported ads (analysis.ads_fact) as items on the Ads channel."""
    f = (pack.get("ads") or {}).get("ads") or {}
    if f.get("status") != "found":
        return []
    return [{"channel": "Ads", "url": c["url"], "title": _clean(a.get("headline")) or None,
             "published": None, "text": _clean(a.get("body"))}
            for a, c in zip(f["value"], f["citations"], strict=False)]  # fmt: skip


def _pick(value: Any, options: list[str]) -> str | None:
    if not isinstance(value, str):
        return None
    return next((o for o in options if o.casefold() == value.strip().casefold()), None)


def tag_items(reader: PageReader, settings: Settings, items: list[dict[str, Any]],
              products: list[str], segments: list[str],
              themes: list[str] | None = None) -> dict[int, dict[str, Any]]:  # fmt: skip
    """Per item index: the product, segment and theme (``themes``: the company's list,
    compare.theme_list) the model reads in it, each from its closed list (anything else
    is dropped); asked once more on an unusable answer."""
    lines = [f"[e{i}] {it['channel']}: {it.get('title') or ''} - {it.get('text') or ''}"
             [:MAX_LINE] for i, it in enumerate(items[:MAX_TAGGED], start=1)]  # fmt: skip
    if not lines:
        return {}
    themes = themes or list(THEMES)
    system = TAG_SYSTEM.format(products=", ".join(products) or "(none known)",
                               segments=", ".join(segments) or "(none known)",
                               themes=", ".join(themes),
                               categories=", ".join(CATEGORIES))  # fmt: skip
    for _ in range(2):
        try:
            answer = reader.complete(system, "Lines:\n" + "\n".join(lines),
                                     settings.llm.profile_max_tokens,
                                     settings.llm.profile_reasoning_effort)  # fmt: skip
            data = _json(re.sub(r"<think>.*?</think>", "", answer, flags=re.S))
        except LlmError:
            return {}
        except ValueError:
            continue
        out: dict[int, dict[str, Any]] = {}
        for t in (data.get("tags") or []) if isinstance(data, dict) else []:
            m = _E.match(str(t.get("e") or "")) if isinstance(t, dict) else None
            i = int(m.group(1)) - 1 if m else -1
            if not 0 <= i < len(lines):
                continue
            tag = {"product": _pick(t.get("product"), products),
                   "segment": _pick(t.get("segment"), segments),
                   "theme": _pick(t.get("theme"), themes),
                   "category": _pick(t.get("category"), list(CATEGORIES))}  # fmt: skip
            if any(tag.values()):
                out[i] = tag
        if out:
            return out
    return {}


def offers_in(item: dict[str, Any]) -> list[str]:
    """The kinds of promotion an item's words announce (commercial.OFFER_KINDS)."""
    words = f"{item.get('title') or ''} {item.get('text') or ''}"
    return [kind for kind, pattern in OFFER_KINDS if re.search(pattern, words, re.I)]


def _top(values: list[str | None]) -> list[list[Any]]:
    return [[v, n] for v, n in Counter(v for v in values if v).most_common(TOP)]


def _day(item: dict[str, Any]) -> date | None:
    return date.fromisoformat(item["published"]) if item.get("published") else None


def _campaigns(items: list[dict[str, Any]], tags: dict[int, dict[str, Any]], since: int
               ) -> list[dict[str, Any]]:  # fmt: skip
    """A product, theme or hashtag carried by two or more items within 30 days (the
    busiest such window of each), most items first. Only items dated on or after the
    ordinal day ``since``: an older run is not a current campaign."""
    labels: dict[tuple[str, str], list[int]] = {}
    for i, it in enumerate(items):
        if (day := _day(it)) is None or day.toordinal() < since:
            continue
        tag = tags.get(i) or {}
        for kind in ("product", "theme"):
            if tag.get(kind):
                labels.setdefault((kind, tag[kind]), []).append(i)
        words = f"{it.get('title') or ''} {it.get('text') or ''}"
        for h in dict.fromkeys(m.lower() for m in _HASHTAG.findall(words)):
            labels.setdefault(("hashtag", f"#{h}"), []).append(i)
    out = []
    for (kind, name), idx in labels.items():
        days = {i: d for i in idx if (d := _day(items[i]))}
        idx.sort(key=lambda i: days[i])
        best: list[int] = []
        for a, first in enumerate(idx):
            window = [i for i in idx[a:]
                      if (days[i] - days[first]).days <= CAMPAIGN_DAYS]  # fmt: skip
            best = window if len(window) > len(best) else best
        if len(best) >= 2:
            out.append({"kind": kind, "name": name,
                        "channels": sorted({items[i]["channel"] for i in best}),
                        "from": days[best[0]].isoformat(), "to": days[best[-1]].isoformat(),
                        "items": len(best),
                        "citations": [cite(items[i]["url"], items[i].get("title") or name)
                                      for i in best[:3]]})  # fmt: skip
    return sorted(out, key=lambda c: (-c["items"], c["kind"], c["name"]))


def _norm(title: str | None) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", (title or "").casefold()).split())


def marketing(items: list[dict[str, Any]], tags: dict[int, dict[str, Any]],
              platforms: list[str], now: datetime) -> dict[str, Any]:  # fmt: skip
    """Per channel what was collected (how much, how often, what it promotes to whom),
    its campaigns and the posts it cross-posts. Pure."""
    since = now.date().toordinal() - SOCIAL_DAYS
    channels: dict[str, Any] = {}
    cites = []
    for ch in dict.fromkeys(it["channel"] for it in items):
        mine = [(i, it) for i, it in enumerate(items) if it["channel"] == ch]
        days = [d for _, it in mine if (d := _day(it))]
        channels[ch] = {
            "items": len(mine),
            "items_90d": sum(d.toordinal() >= since for d in days),
            # Search copies of social posts often carry no date: found, but not dated.
            "undated": len(mine) - len(days),
            "last_post": max(days).isoformat() if days else None,
            "cadence": cadence([it for _, it in mine], now),
            "kinds": _top([it.get("kind") for _, it in mine]),
            "products": _top([(tags.get(i) or {}).get("product") for i, _ in mine]),
            "segments": _top([(tags.get(i) or {}).get("segment") for i, _ in mine]),
            "themes": _top([(tags.get(i) or {}).get("theme") for i, _ in mine]),
            "offers": sorted({o for _, it in mine for o in offers_in(it)}),
        }  # fmt: skip
        cites += [cite(it["url"], it.get("title") or it["url"]) for _, it in mine[:2]]
    for p in platforms:
        channels.setdefault(p, {"items_90d": 0, "last_post": None,
                                "note": "linked; no post collected"})  # fmt: skip
    campaigns = _campaigns(items, tags, since)
    shared: dict[str, tuple[str, set[str]]] = {}
    for it in items:
        # A title of a few words ("Snov.io", "Rival on X") names the profile, not a post.
        if len(key := _norm(it.get("title")).split()) >= MIN_SHARED_WORDS:
            shared.setdefault(" ".join(key), (it["title"], set()))[1].add(it["channel"])
    crossed: list[dict[str, Any]] = [{"title": t, "channels": sorted(chs)}
                                     for t, chs in shared.values() if len(chs) >= 2]
    crossed_keys = {_norm(c["title"]) for c in crossed}

    def overall(what: str, missing: str) -> dict[str, Any]:
        """Its most promoted products, segments or themes over every channel."""
        idx = [i for i in tags if tags[i].get(what)]
        top = [n for n, _ in _top([tags[i][what] for i in idx])]
        return fact(top, [cite(items[i]["url"], items[i].get("title") or tags[i][what])
                          for i in idx[:MAX_CITED]], "inferred",
                    "the model's reading of its posts, from closed lists") if top \
            else unavailable(missing)  # fmt: skip

    offered = [(o, it) for it in items for o in offers_in(it)]
    return {
        "promoted": overall("product", "no post was read as promoting one of its products"),
        "segments": overall("segment", "no post was read as speaking to one of its segments"),
        "themes": overall("theme", "no post was read as carrying a listed theme"),
        "offers": fact(sorted({o for o, _ in offered}),
                       [cite(it["url"], it.get("title") or o) for o, it in offered][:MAX_CITED])
        if offered else unavailable("no discount or promotion in its posts"),
        "channels": fact(channels, cites[:MAX_CITED * 2]) if channels
        else unavailable("no channel or post found"),
        "campaigns": fact([{k: v for k, v in c.items() if k != "citations"} for c in campaigns],
                          [x for c in campaigns for x in c["citations"]][:MAX_CITED * 2],
                          "inferred", "a product, theme or hashtag on two or more posts "
                          f"within {CAMPAIGN_DAYS} days, in the last {SOCIAL_DAYS} days"
                          ) if campaigns  # fmt: skip
        else unavailable("no product, theme or hashtag recurs across its dated posts"),
        "distribution": fact(crossed, [cite(it["url"], it["title"]) for it in items
                                       if _norm(it.get("title")) in crossed_keys][:MAX_CITED],
                             "inferred", "the same title on two or more channels")
        if crossed else unavailable("no post found on two channels"),
    }  # fmt: skip


MARKETING_FACTS = ("promoted", "segments", "themes", "offers", "channels", "campaigns",
                   "distribution", "changes")  # fmt: skip
# Channels whose posts are social posts (for messaging consistency with the site).
SOCIAL_CHANNELS = frozenset({"LinkedIn", "Instagram", "Facebook", "X", "TikTok", "YouTube"})


def read_marketing(reader: PageReader | None, settings: Settings, pack: dict[str, Any],
                   previous: tuple[dict[str, Any], str] | None, now: datetime,
                   themes: list[str] | None = None
                   ) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]],
                              dict[int, dict[str, Any]]]:  # fmt: skip
    """One read competitor's ``marketing`` facet, into its pack, from the posts collected
    (``channels.posts``) and its imported ads; changes against its ``previous`` pack (and
    the date of that analysis). Returns the themes its social posts carry, each with the
    posts carrying it, and the items read with their tags (for social.read_social)."""
    items = (_value(pack, "channels", "posts") or []) + ad_items(pack)
    products = _strings(_value(pack, "business", "offerings"))
    segments = list(dict.fromkeys(
        _strings(_value(pack, "business", "industries"))
        + _strings(_value(pack, "business", "company_sizes"))
        + _strings(_value(pack, "business", "buyer_roles"))
        + _strings(_value(pack, "product", "target_users"))))  # fmt: skip
    tags = tag_items(reader, settings, items, products, segments, themes) \
        if reader and items else {}  # fmt: skip
    platforms = _strings(_value(pack, "channels", "platforms"))
    pack["marketing"] = marketing(items, tags, platforms, now)
    pack["marketing"]["changes"] = changes(previous[0] if previous else None, pack,
                                           previous[1] if previous else None)  # fmt: skip
    posted: dict[str, list[dict[str, Any]]] = {}
    for i, tag in tags.items():
        if tag.get("theme") and items[i]["channel"] in SOCIAL_CHANNELS:
            posted.setdefault(tag["theme"], []).append(
                cite(items[i]["url"], items[i].get("title") or tag["theme"]))
    return posted, items, tags


# -- change over time ----------------------------------------------------------------

def _names(pack: dict[str, Any], facet: str, key: str, field: str | None = None) -> set[str]:
    """The names a pack fact lists: strings, [name, n] pairs, or dicts' ``field``."""
    value = _value(pack, facet, key)
    out: set[str] = set()
    for v in value if isinstance(value, list) else []:
        name = v.get(field) if isinstance(v, dict) and field else v[0] if \
            isinstance(v, list) and v else v  # fmt: skip
        if isinstance(name, str):
            out.add(name)
    return out


def _promoted(pack: dict[str, Any], what: str) -> set[str]:
    """The products or themes (``what``) any of its channels promotes."""
    chans = _value(pack, "marketing", "channels")
    return {p[0] for c in (chans or {}).values() if isinstance(c, dict)
            for p in c.get(what) or [] if isinstance(p, list) and p}  # fmt: skip


def _offers(pack: dict[str, Any]) -> set[str]:
    chans = _value(pack, "marketing", "channels") or {}
    return _names(pack, "pricing", "offers") | {
        o for c in chans.values() if isinstance(c, dict) for o in c.get("offers") or []}


def changes(old: dict[str, Any] | None, new: dict[str, Any], when: str | None) -> dict[str, Any]:
    """What changed in the competitor's public marketing since the previous analysis's
    pack (``old``, made ``when``): channels, posting volume, offers, what it promotes,
    campaigns and campaign pages. Only what both reads could see is compared. Pure."""
    if old is None:
        return unavailable("first analysis of this competitor; changes show from the next run")
    v: dict[str, Any] = {}

    def diff(key: str, before: set[str], now: set[str]) -> None:
        if now - before:
            v[f"{key}_new" if key != "channels" else "channels_added"] = sorted(now - before)
        if before - now:
            v[f"{key}_ended" if key != "channels" else "channels_dropped"] = sorted(before - now)

    if _value(old, "channels", "platforms") is not None:
        diff("channels", _names(old, "channels", "platforms"), _names(new, "channels", "platforms"))
    fresh: list[str] = []
    # An analysis from before marketing was read (no facet) has nothing to compare its
    # posts with: everything would look new. Only its channels and site offers are.
    read_before = "marketing" in old
    if not read_before:
        diff("offers", _names(old, "pricing", "offers"), _names(new, "pricing", "offers"))
    else:
        before = _value(old, "marketing", "channels") or {}
        now = _value(new, "marketing", "channels") or {}
        v["cadence"] = [{"channel": ch, "before": b, "now": n} for ch in now
                        if ch in before and (b := before[ch].get("items_90d")) is not None
                        and (n := now[ch].get("items_90d")) is not None and b != n]  # fmt: skip
        diff("offers", _offers(old), _offers(new))
        for what in ("products", "themes"):
            added = _promoted(new, what) - _promoted(old, what)
            v[f"{what}_new"] = sorted(added) if before else []
        diff("campaigns", _names(old, "marketing", "campaigns", "name"),
             _names(new, "marketing", "campaigns", "name"))  # fmt: skip
        v.pop("campaigns_ended", None)  # a campaign that ended is just over, not news
        pages = {p["url"] for p in _value(old, "channels", "posts") or []
                 if p.get("channel") == "Website"}  # fmt: skip
        fresh = [p["url"] for p in _value(new, "channels", "posts") or []
                 if p.get("channel") == "Website" and p["url"] not in pages]  # fmt: skip
        if fresh:
            v["pages_new"] = fresh
    v = {k: x for k, x in v.items() if x}
    note = f"compared with the analysis of {when}" + ("" if v else "; nothing changed")
    if not read_before:
        note += "; that analysis did not read its marketing, so only channels and site " \
                "offers are compared"  # fmt: skip
    return fact(v, [cite(u, u) for u in fresh[:MAX_CITED]], "inferred", note)
