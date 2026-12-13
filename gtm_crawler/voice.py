"""Voice of Customer items (voc.py reads them): what customers say about a company, one
review or forum post each, kept per company domain and shared by every company that
has it as a competitor; an operator's import is private to the company it was made for.

Only permitted sources: the search provider's snippets (a review site robots.txt
forbids gives nothing more), review pages robots.txt lets us read, official feeds and
APIs, and reviews an operator imports (``gtm-market --import-reviews``: exported by
the company or from its own review-site account). Who wrote a review is never
stored. ``gtm-crawl --prune`` deletes reviews past their retention."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import Engine, and_, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from .config import Settings, VocSettings
from .db.models import Organization, VoiceItem
from .market.models import RetrievalStatus
from .marketing import youtube_videos
from .parse import BOILERPLATE_REGIONS, ParsedPage
from .parse.structured import parse_datetime
from .reputation import REVIEW_SOURCES, about
from .search import SearchError
from .social import MAX_FILE_BYTES, PostImportError, _domain
from .urls import InvalidUrl, registrable_domain, url_host

# One review or post: party_domain, source (the site it is on, a registrable domain, or
# "import"), origin (search | fetch | feed | import), url, posted_at, rating, scale,
# text, snippet (a search snippet: may be cut short); import_id and operator if imported.
Item = dict[str, Any]
MAX_TEXT = 4000
# Their API terms limit how long content may be kept (retention_days does not apply).
SHORT_SOURCES = ("youtube.com", "google.com")
_COLUMNS = ("party_domain", "source", "origin", "url", "posted_at", "rating", "scale", "text",
            "snippet", "import_id", "operator", "organization_id")  # fmt: skip


def text_hash(text: str) -> str:
    """The same words, whatever their case or spacing, are the same review."""
    return hashlib.sha256(" ".join(text.lower().split()).encode()).hexdigest()


def store_items(engine: Engine, items: list[Item]) -> int:
    """Store each review not stored yet for its company; the number added. Words found
    in public that an import already holds make that import's row public too."""
    rows = []
    for it in items:
        row = {k: it.get(k) for k in _COLUMNS}
        text = str(it["text"])[:MAX_TEXT]
        row.update(text=text, snippet=bool(it.get("snippet")), text_hash=text_hash(text))
        rows.append(row)
    added = 0
    with engine.begin() as conn:
        for row in rows:  # one at a time: a batch repeating a review would conflict with itself
            new = conn.execute(pg_insert(VoiceItem).values(**row)
                               .on_conflict_do_nothing(index_elements=["party_domain", "text_hash"])
                               .returning(VoiceItem.id)).scalar_one_or_none()  # fmt: skip
            added += new is not None
            if new is None and row["organization_id"] is None:  # now public: everyone's
                conn.execute(update(VoiceItem).where(
                    VoiceItem.party_domain == row["party_domain"],
                    VoiceItem.text_hash == row["text_hash"],
                    VoiceItem.organization_id.is_not(None)
                ).values(organization_id=None))  # fmt: skip
    return added


def load_items(engine: Engine, domains: list[str], limit: int,
               organization_id: int | None = None) -> dict[str, list[Item]]:  # fmt: skip
    """Per company domain with reviews: up to ``limit``, the latest retrieved first;
    what was collected in public and what was imported for ``organization_id`` (the
    company whose voice of customer this is), never another company's imports."""
    wanted = sorted({d.strip().lower() for d in domains if d.strip()})
    if not wanted:
        return {}
    names = (*_COLUMNS, "retrieved_at")
    public = VoiceItem.organization_id.is_(None)
    seen = public if organization_id is None else or_(
        public, VoiceItem.organization_id == organization_id)  # fmt: skip
    with engine.connect() as conn:
        rows = conn.execute(
            select(*(getattr(VoiceItem, k) for k in names))
            .where(VoiceItem.party_domain.in_(wanted), seen)
            .order_by(VoiceItem.retrieved_at.desc(), VoiceItem.id.desc())
        ).all()  # fmt: skip
    out: dict[str, list[Item]] = {}
    for r in rows:
        kept = out.setdefault(r.party_domain, [])
        if len(kept) < limit:
            kept.append(dict(r._mapping))
    return out


def prune_items(engine: Engine, days: int, short_days: int) -> int:
    """Delete reviews retrieved more than ``days`` ago (``short_days`` for SHORT_SOURCES);
    the number deleted."""
    now = datetime.now(UTC)
    short = VoiceItem.source.in_(SHORT_SOURCES)
    with engine.begin() as conn:
        result = conn.execute(delete(VoiceItem).where(or_(
            and_(~short, VoiceItem.retrieved_at < now - timedelta(days=days)),
            and_(short, VoiceItem.retrieved_at < now - timedelta(days=short_days)),
        )))  # fmt: skip
    return int(result.rowcount or 0)


# -- operator import ----------------------------------------------------------------


class ReviewImportError(PostImportError):
    """A review import file that cannot be stored (nothing of it is)."""


class ImportedReview(BaseModel):
    # A reviewer's name or any other column is dropped: only these are kept.
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    domain: str = Field(max_length=253)
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    source: str | None = Field(None, max_length=253)
    url: str | None = Field(None, max_length=2000)
    posted_at: date | None = None
    rating: float | None = Field(None, ge=0)
    scale: float | None = Field(None, gt=0)


def _rows(data: bytes, filename: str) -> list[Any]:
    if filename.lower().endswith(".csv"):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ReviewImportError(f"invalid import file: not UTF-8 ({exc})") from exc
        # Empty cells are absent values, not empty strings.
        return [{k: v for k, v in row.items() if k and v not in (None, "")}
                for row in csv.DictReader(io.StringIO(text))]  # fmt: skip
    try:
        parsed = json.loads(data)
    except ValueError as exc:
        raise ReviewImportError(f"invalid import file: {exc}") from exc
    rows = parsed.get("reviews") if isinstance(parsed, dict) else parsed
    if not isinstance(rows, list):
        raise ReviewImportError('invalid import file: a list of reviews or {"reviews": [...]}')
    return rows


def _source(r: ImportedReview) -> str:
    if r.source:
        return r.source.strip().lower()
    try:
        return registrable_domain(url_host(r.url)) if r.url else "import"
    except InvalidUrl:
        return "import"


def import_reviews(engine: Engine, data: bytes, filename: str, operator: str,
                   organization_id: int) -> dict[str, Any]:  # fmt: skip
    """Store one import file of reviews, CSV (by its name) or JSON, for the company
    ``organization_id`` (only its voice of customer shows them, whichever domains they
    are about): all of it or, on any error, none of it. Returns counts."""
    operator = operator.strip()
    if not operator:
        raise ReviewImportError("an import needs the operator's name")
    if len(data) > MAX_FILE_BYTES:
        raise ReviewImportError(f"import file over {MAX_FILE_BYTES // 1_000_000} MB")
    try:
        reviews = [ImportedReview.model_validate(r) for r in _rows(data, filename)]
    except ValidationError as exc:
        raise ReviewImportError(f"invalid import file: {exc}") from exc
    try:
        domains = [_domain(r.domain) for r in reviews]
    except PostImportError as exc:
        raise ReviewImportError(str(exc)) from exc
    with engine.connect() as conn:
        if conn.execute(select(Organization.id)
                        .where(Organization.id == organization_id)).scalar() is None:  # fmt: skip
            raise ReviewImportError(f"no company {organization_id}")
    import_id = f"imp_{hashlib.sha256(data).hexdigest()[:16]}"  # the same file is the same import
    items = [{"party_domain": d, "source": _source(r), "origin": "import", "url": r.url,
              "posted_at": datetime(r.posted_at.year, r.posted_at.month, r.posted_at.day,
                                    tzinfo=UTC) if r.posted_at else None,
              "rating": r.rating, "scale": r.scale, "text": r.text,
              "import_id": import_id, "operator": operator,
              "organization_id": organization_id}
             for d, r in zip(domains, reviews, strict=True)]  # fmt: skip
    return {"import_id": import_id, "reviews": len(items), "added": store_items(engine, items)}


# -- review snippets and review pages ------------------------------------------------

FORUMS = ("reddit.com", "quora.com", "news.ycombinator.com")
# A review or post is a passage of this many characters (shorter: a label or button;
# longer: a whole page run together).
MIN_PASSAGE, MAX_PASSAGE = 40, 2000
RESULTS_PER_QUERY = 10
# App-store listing pages: the developer's description and release notes, not reviews.
APP_LISTINGS = ("apps.apple.com", "play.google.com")


def queries(name: str, city: str | None = None) -> list[tuple[str, tuple[str, ...]]]:
    """The searches for what customers say about ``name``, each with the sites it is
    restricted to: review sites, review sites and forums, forums (with its city when
    known: a forum post about a local business names where it is)."""
    return [(f'"{name}" reviews', REVIEW_SOURCES),
            (f'"{name}" complaints', REVIEW_SOURCES + FORUMS),
            (f'"{name}" {city}' if city else f'"{name}"', FORUMS)]  # fmt: skip


_WORDS = re.compile(r"[a-z0-9]+")


def city_of(address: str | None) -> str | None:
    """The first part of an address ("Chennai, Tamil Nadu, India" -> "Chennai")."""
    head = (address or "").split(",")[0].strip()
    return head or None


def names_it(url: str, title: str | None, snippet: str | None, name: str, domain: str,
             city: str | None) -> bool:  # fmt: skip
    """Whether a forum post is about this company, not a phrase its name shares with
    ordinary language ("what you learn through games" is not Learn Through): it names
    the domain ("learnthrough.example", or "learnthrough" as a word), or the name with the
    company's city."""
    path = re.sub(r"[_\-/+]", " ", urlsplit(url).path.lower())
    text = f"{path} {title or ''} {snippet or ''}".lower()
    words = set(_WORDS.findall(text))
    if domain.lower() in text or domain.split(".")[0].lower() in words:
        return True
    name_words = _WORDS.findall(name.lower())
    named = (
        bool(name_words)
        and re.search(r"\b" + r"\W+".join(map(re.escape, name_words)) + r"\b", text) is not None
    )
    return named and city is not None and set(_WORDS.findall(city.lower())) <= words


def _fits(text: str) -> bool:
    return MIN_PASSAGE <= len(text) <= MAX_PASSAGE


# ponytail: shape rules for what on a review page is not a customer's words; per-site
# review-container selectors if vendor copy or reviewer lines still get through.
_REPLY = re.compile(r"^\s*(?:(?:response|reply|comment) from\b|(?:vendor|company|owner|"
                    r"business|seller) (?:response|reply)\b)", re.I)  # fmt: skip
_SIZE = re.compile(r"\(\s*\d[\d,]*\s*(?:-\s*\d[\d,]*|\+|or fewer)?\s*(?:emp\.|employees)\s*\)",
                   re.I)  # fmt: skip
_VERIFIED = re.compile(r"^\s*verified (?:user|reviewer|buyer|customer)\b", re.I)
_NAME_TITLE = re.compile(r"^[A-Z][\w'-]+ [A-Z][\w'.-]*, [A-Z]")
# A review site's own summary of its reviews ("Consumers find customer service ..."):
# about many customers, the words of none.
_SUMMARY = re.compile(r"^\s*(?:consumers|customers|reviewers|users|buyers|people)\s+(?:find|"
                      r"say|mention|report|praise|appreciate|complain|often|generally|"
                      r"describe|like|love)\b", re.I)  # fmt: skip
# A review site's count of its ratings ("rated 4.1 stars by 11 verified reviews").
_AGGREGATE = re.compile(r"\brated\s+\d(?:\.\d+)?\s*(?:stars?|/\s*\d|out of)", re.I)
REVIEWER_LINE = 160  # a reviewer's name, title and company size fit in this
# A review page whose address names the company reviewed (Trustpilot: /review/<domain>).
_REVIEWED = re.compile(r"/review/([a-z0-9.-]+\.[a-z]{2,})(?:[/?#]|$)", re.I)


def customer_text(text: str) -> bool:
    """Whether a passage or snippet may be a customer's words: not the vendor's reply
    to a review, not the site's summary of its reviews, not a line naming who wrote
    it (name, job title, company size)."""
    if _REPLY.search(text) or _SUMMARY.search(text) or _AGGREGATE.search(text):
        return False
    if len(text) > REVIEWER_LINE:
        return True
    ends = text.rstrip().endswith((".", "!", "?"))
    return not (_SIZE.search(text) or _VERIFIED.search(text)
                or (_NAME_TITLE.search(text) and not ends))  # fmt: skip


def passages(page: ParsedPage) -> list[str]:
    """A review-site or forum page's candidate reviews: its text blocks of review
    length outside navigation, headers, footers and sidebars, each once, without
    vendor replies or reviewer lines (``customer_text``). Other text that is not a
    customer's experience is told apart later (tagged neutral)."""
    seen: dict[str, None] = {}
    for b in page.blocks:
        text = b.text.strip()
        if b.region not in BOILERPLATE_REGIONS and _fits(text) and customer_text(text):
            seen.setdefault(text)
    return list(seen)


def reviews_another(url: str, domain: str) -> bool:
    """Whether a review page's address names a company other than ``domain``'s: its
    reviewed domain's name is not ``domain``'s, alone or as one word of a longer
    name (acme.co.nz and acme-running.com are Acme's; acmeparts.uk is not)."""
    m = _REVIEWED.search(urlsplit(url).path)
    if m is None:
        return False
    try:
        named = registrable_domain(m.group(1).lower()).split(".")[0]
    except InvalidUrl:
        return False
    return domain.split(".")[0] not in named.split("-")


def _core(text: str) -> str:
    """Text compared for containment: an ellipsis dropped, spaces and case folded."""
    return " ".join(text.replace("…", " ").replace("...", " ").split()).lower()


def _source_of(url: str) -> str:
    return registrable_domain(url_host(url))


def _item(domain: str, url: str, text: str, origin: str, snippet: bool) -> Item:
    return {"party_domain": domain, "source": _source_of(url), "origin": origin, "url": url,
            "posted_at": None, "rating": None, "scale": None, "text": text,
            "snippet": snippet}  # fmt: skip


async def search_items(search: Any, collector: Any, name: str, domain: str,
                       cfg: VocSettings, apps: list[str] | None = None,
                       city: str | None = None) -> tuple[list[Item], list[str]]:  # fmt: skip
    """What customers say about ``name`` on review sites and forums, and why anything
    is missing. Each result about it (not its own pages, not a comparison; on a forum,
    one that names it beyond a phrase, ``names_it``) gives its
    snippet; the first ``cfg.max_pages`` result pages are read: fetched when robots.txt
    allows, the search provider's copy when it allows but the site refused us, and
    nothing more (the snippet only) when robots.txt forbids or could not be checked.
    A page's overall rating is not a customer's, so no item carries one. An app-store
    listing is the developer's text: its link goes to ``apps`` (the App Store's
    reviews come from its feed), nothing of it is kept."""
    if search is None:
        return [], ["no search API key"]
    items: list[Item] = []
    notes: list[str] = []
    seen: set[str] = set()
    pages: list[str] = []

    def add(it: Item) -> None:
        key = text_hash(it["text"])
        if key not in seen and len(items) < cfg.max_items_per_party:
            seen.add(key)
            items.append(it)

    for query, include in queries(name, city):
        try:
            _, results = await search.search(query, RESULTS_PER_QUERY, include, family="voice")
        except SearchError as exc:
            notes.append(f"search failed: {exc}"[:300])
            continue
        for r in results:
            try:
                own = registrable_domain(url_host(r.url)) == domain
            except InvalidUrl:
                continue
            if own or not about(r.url, r.title, name, domain) or reviews_another(r.url, domain):
                continue
            forum = any(url_host(r.url) == f or url_host(r.url).endswith("." + f)
                        for f in FORUMS)  # fmt: skip
            if forum and not names_it(r.url, r.title, r.snippet, name, domain, city):
                continue
            if url_host(r.url) in APP_LISTINGS:
                if apps is not None and r.url not in apps:
                    apps.append(r.url)
                continue
            if r.snippet and _fits(r.snippet.strip()) and customer_text(r.snippet.strip()):
                add(_item(domain, r.url, r.snippet.strip(), "search", True))
            if r.url not in pages:
                pages.append(r.url)
    for url in pages[: cfg.max_pages]:
        got = await collector.collect(url, "voice")
        status = got.source.status
        # FAILED with nothing retrieved may have failed before robots.txt was read:
        # not known to be allowed, so no provider copy.
        checked = getattr(got.source, "retrieved_at", None) is not None
        read_page = got.page if status is RetrievalStatus.FETCHED else None
        if read_page is not None and _landed(read_page, domain):
            # A review site's outbound (tracking) link that ends on the party's own
            # pages: its marketing, not a review; nor is the result's snippet.
            notes.append(f"{url_host(url)}: leads to its own site ({domain}); not a review")
            items[:] = [it for it in items if it["url"] != url]
            continue
        if read_page is not None:
            texts = passages(read_page)
        elif status is RetrievalStatus.FAILED and checked and hasattr(search, "contents"):
            try:
                copy = await search.contents(url)
            except SearchError:
                copy = None
            texts = [t.strip() for t in (copy.text if copy else "").split("\n\n")
                     if _fits(t.strip()) and customer_text(t.strip())]  # fmt: skip
        elif status is RetrievalStatus.BLOCKED:  # robots.txt (or the network guard)
            notes.append(f"{url_host(url)}: robots.txt forbids reading it; snippet only")
            continue
        else:
            notes.append(f"{url_host(url)}: not read ({status}); snippet only")
            continue
        # A snippet is often a cut-off part of a passage read here: one review, not two.
        read = [_core(t) for t in texts]
        items[:] = [it for it in items if not (it["snippet"] and it["url"] == url
                                               and any(_core(it["text"]) in r for r in read))]
        for text in texts:
            add(_item(domain, url, text, "fetch", False))
    return items, list(dict.fromkeys(notes))  # one note per site and reason


def _landed(page: ParsedPage, domain: str) -> bool:
    """Whether a fetched page ended (after redirects) on ``domain``'s own site."""
    try:
        return registrable_domain(url_host(page.url)) == domain
    except InvalidUrl:
        return False


# -- official feeds ------------------------------------------------------------------
# Each returns (items, why none) and never raises for a network or HTTP error. A
# reviewer's or commenter's name is never read.

APP_STORE_RSS = "https://itunes.apple.com/rss/customerreviews/id={app}/sortby=mostrecent/json"
_APP_ID = re.compile(r"apps\.apple\.com/(?:[^?#]*/)?id(\d+)")
COMMENT_VIDEOS = 10  # the latest uploads whose comments are read
COMMENTS_PER_VIDEO = 20
_FEED_ERRORS = (httpx.HTTPError, ValueError, AttributeError, TypeError)


def app_id(urls: list[str]) -> str | None:
    """The App Store id of the first App Store app page among ``urls``."""
    for url in urls:
        if m := _APP_ID.search(url):
            return m.group(1)
    return None


def _label(entry: Any, key: str) -> str | None:
    node = entry.get(key) if isinstance(entry, dict) else None
    value = node.get("label") if isinstance(node, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _feed_item(domain: str, url: str, text: str, posted: Any, rating: Any) -> Item:
    stars = float(rating) if isinstance(rating, int | float) or str(rating).isdigit() else None
    return {**_item(domain, url, text[:MAX_TEXT], "feed", False),
            "posted_at": parse_datetime(posted) if isinstance(posted, str) else None,
            "rating": stars, "scale": 5.0 if stars is not None else None}  # fmt: skip


async def app_store_items(app: str, domain: str, cfg: VocSettings,
                          transport: httpx.AsyncBaseTransport | None = None
                          ) -> tuple[list[Item], str | None]:  # fmt: skip
    """The app's latest App Store reviews, from Apple's public customer-reviews feed."""
    try:
        async with httpx.AsyncClient(timeout=cfg.timeout, transport=transport,
                                     trust_env=False) as client:  # fmt: skip
            got = await client.get(APP_STORE_RSS.format(app=app))
            if got.status_code != 200:
                return [], f"the App Store feed answered {got.status_code}"
            entries = (got.json().get("feed") or {}).get("entry") or []
    except _FEED_ERRORS:
        return [], "the App Store feed could not be read"
    items = [{**_feed_item(domain, f"https://apps.apple.com/app/id{app}", text,
                           _label(e, "updated"), _label(e, "im:rating")),
              "source": "apps.apple.com"}
             for e in (entries if isinstance(entries, list) else [entries])
             if (text := _label(e, "content"))]  # fmt: skip
    # (an entry without content is the app itself, which the feed can list first)
    return items[: cfg.max_items_per_party], None if items else "no App Store reviews"


async def youtube_items(profile_url: str, domain: str, settings: Settings,
                        transport: httpx.AsyncBaseTransport | None = None
                        ) -> tuple[list[Item], str | None]:  # fmt: skip
    """Public comments on the channel's latest uploads, through the official YouTube Data
    API (commentThreads); a video with comments turned off is passed over."""
    videos = await youtube_videos(profile_url, settings.youtube, transport)
    if videos.get("status") != "found":
        return [], videos.get("note") or "no YouTube uploads"
    yt, cap = settings.youtube, settings.voc.max_items_per_party
    items: list[Item] = []
    refused: list[int] = []
    headers = {"x-goog-api-key": str(yt.api_key)}  # a header, never the URL
    try:
        async with httpx.AsyncClient(timeout=yt.timeout, transport=transport, trust_env=False,
                                     headers=headers) as client:  # fmt: skip
            for v in (videos.get("value") or [])[:COMMENT_VIDEOS]:
                video = str(v.get("url") or "")
                vid = video.partition("v=")[2]
                if not vid or len(items) >= cap:
                    continue
                got = await client.get(f"{yt.endpoint.rstrip('/')}/commentThreads", params={
                    "part": "snippet", "videoId": vid, "maxResults": COMMENTS_PER_VIDEO,
                    "textFormat": "plainText", "order": "time"})  # fmt: skip
                if got.status_code != 200:
                    refused.append(got.status_code)
                    continue
                for t in got.json().get("items") or []:
                    c = ((t.get("snippet") or {}).get("topLevelComment") or {}).get("snippet") or {}
                    text = str(c.get("textDisplay") or "").strip()
                    if text:
                        items.append(_feed_item(domain, f"{video}&lc={t.get('id')}", text,
                                                c.get("publishedAt"), None))  # fmt: skip
    except _FEED_ERRORS:
        if not items:
            return [], "the YouTube API could not be read"
    if items:
        return items[:cap], None
    return [], f"the YouTube API answered {refused[0]}" if refused else "no YouTube comments"


async def places_items(name: str, address: str, domain: str, cfg: VocSettings,
                       transport: httpx.AsyncBaseTransport | None = None
                       ) -> tuple[list[Item], str | None]:  # fmt: skip
    """A local business's Google reviews (at most five) through the official Places API,
    found by its name and address."""
    if not cfg.places_api_key:
        return [], "no Places API key (GTM__VOC__PLACES_API_KEY)"
    headers = {"X-Goog-Api-Key": str(cfg.places_api_key),
               "X-Goog-FieldMask": "places.reviews,places.googleMapsUri"}  # fmt: skip
    try:
        async with httpx.AsyncClient(timeout=cfg.timeout, transport=transport, trust_env=False,
                                     headers=headers) as client:  # fmt: skip
            got = await client.post(f"{cfg.places_endpoint.rstrip('/')}/places:searchText",
                                    json={"textQuery": f"{name} {address}"})  # fmt: skip
            if got.status_code != 200:
                return [], f"the Places API answered {got.status_code}"
            places = got.json().get("places") or []
    except _FEED_ERRORS:
        return [], "the Places API could not be read"
    if not places:
        return [], f"the Places API knows no place for {name} {address}"
    place = places[0]
    items = []
    for r in place.get("reviews") or []:
        text = str((r.get("text") or {}).get("text") or "").strip()
        if text:
            url = r.get("googleMapsUri") or place.get("googleMapsUri") or "https://maps.google.com/"
            items.append({**_feed_item(domain, url, text, r.get("publishTime"), r.get("rating")),
                          "source": "google.com"})  # fmt: skip
    return items, None if items else "no Google reviews"
