"""A competitor's social media (analysis.py, spec F): its official accounts, what it
posts where and how often, what kind of post (closed categories), captions, hashtags,
calls to action, media, public engagement, its most-engaged posts and how that changes.

Only permitted public sources: Instagram Business Discovery (the official Graph API,
for professional accounts), the YouTube Data API, the search provider's copies of
posts (marketing.social_posts), and posts an operator imports (captured by hand or
exported from a licensed listening tool: ``gtm-market --import-posts``). The
platforms are never scraped. What is not public (reach, impressions, saves,
demographics, account Insights) is said to be unavailable, never estimated."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from datetime import date, datetime
from statistics import median
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import Engine, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from .config import InstagramSettings
from .content import SOCIAL
from .db.models import SocialCapture
from .identity import external_id
from .marketing import (
    CATEGORIES,
    SOCIAL_CHANNELS,
    SOCIAL_DAYS,
    _clean,
    _day,
    _post_key,
    _top,
    _value,
)
from .pack import cite, fact, unavailable
from .parse.structured import parse_datetime
from .urls import InvalidUrl, registrable_domain, url_host

Platform = Literal["LinkedIn", "Instagram", "Facebook", "X", "TikTok", "YouTube"]
Media = Literal["image", "video", "reel", "carousel", "text"]
# The sites a platform's posts live on.
HOSTS: dict[str, tuple[str, ...]] = {
    "LinkedIn": ("linkedin.com",), "Instagram": ("instagram.com",),
    "Facebook": ("facebook.com", "fb.com"), "X": ("x.com", "twitter.com"),
    "TikTok": ("tiktok.com",), "YouTube": ("youtube.com", "youtu.be"),
}  # fmt: skip
METRICS = ("likes", "comments", "shares", "views")
# Private to the account owner: never public for a competitor.
PRIVATE_METRICS = ("impressions", "reach", "saves", "shares", "audience demographics",
                   "account Insights")  # fmt: skip
_PRIVATE_WHY = {
    "shares": "shares: not public on Instagram, Facebook or LinkedIn; shown only where "
              "the API (YouTube) or an import supplies them",
}  # fmt: skip
TOP_POSTS = 3
MIN_SHIFT, MIN_FREQUENCY, MIN_ENGAGEMENT = 15, 0.5, 0.25
SOCIAL_FACTS = ("accounts", "activity", "categories", "engagement", "top_posts",
                "unavailable", "changes")  # fmt: skip

# Calls to action, closed list, first pattern of each label.
_CTAS = [
    ("Book a demo", r"\b(?:book|request|get|schedule) (?:a |your )?(?:free )?demo\b"),
    ("Free trial", r"\bfree trial\b|\btry (?:it )?(?:for )?free\b|\bstart (?:your )?trial\b"),
    ("Sign up", r"\bsign up\b|\bregister\b|\bjoin (?:now|us|free)\b"),
    ("Shop now", r"\bshop now\b|\bbuy now\b|\border now\b|\bshop (?:the|our)\b"),
    ("Learn more", r"\blearn more\b|\bread more\b|\bfind out more\b"),
    ("Link in bio", r"\blink in (?:our |the )?bio\b"),
    ("Message us", r"\bdm (?:us|me)\b|\bsend (?:us )?a (?:dm|message)\b|\bmessage us\b"),
    ("Download", r"\bdownload\b"),
    ("Contact us", r"\bcontact us\b|\bcall us\b|\bget in touch\b"),
    ("Watch", r"\bwatch (?:now|here|the full)\b"),
]  # fmt: skip
_HASHTAG = re.compile(r"(?<![\w&])#([A-Za-z]\w+)")
_HANDLE = re.compile(r"[A-Za-z0-9._]{1,30}")
_URL_MEDIA = [
    (re.compile(r"/reels?/"), "reel"),
    (re.compile(r"/videos?/|/watch\b|/shorts/|^/live/"), "video"),
    (re.compile(r"/photos?/"), "image"),
]  # fmt: skip
_IG_MEDIA = {"IMAGE": "image", "VIDEO": "video", "CAROUSEL_ALBUM": "carousel"}


def cta(text: str | None) -> list[str]:
    """The calls to action a post's words carry (``_CTAS``), in list order, once each."""
    t = (text or "").lower()
    return [label for label, pattern in _CTAS if re.search(pattern, t)]


def hashtags(text: str | None) -> list[str]:
    return list(dict.fromkeys(f"#{h.lower()}" for h in _HASHTAG.findall(text or "")))


def engagement(item: dict[str, Any]) -> int | None:
    """Public interactions with a post (likes + comments + shares); None when none of
    them is known. Views measure reach, not engagement."""
    known = [item[m] for m in ("likes", "comments", "shares") if isinstance(item.get(m), int)]
    return sum(known) if known else None


def media_of(platform: str, url: str) -> str | None:
    """A post's media read from its URL (a reel, a video, a photo); None when the URL
    does not say (an Instagram /p/ post is an image or a carousel)."""
    if platform in ("YouTube", "TikTok"):
        return "video"
    path = urlsplit(url).path.lower()
    return next((m for pattern, m in _URL_MEDIA if pattern.search(path)), None)


def merge_profiles(site: dict[str, str], imported: dict[str, str],
                   user: dict[str, str]) -> dict[str, dict[str, Any]]:  # fmt: skip
    """Each platform's profile and where it came from: the user's word over an import,
    an import over what the competitor's own pages link to."""
    out: dict[str, dict[str, Any]] = {}
    for source, profiles in (("site", site), ("import", imported), ("user", user)):
        for platform, url in profiles.items():
            out[platform] = {"url": url, "source": source}
    return out


def profile_platform(url: str) -> str | None:
    """The platform (``Platform``) a profile URL is on, or None when it is no profile."""
    ext = external_id(url)
    return SOCIAL.get(ext.source_type) if ext else None


def _post_host_ok(platform: str, url: str) -> bool:
    try:
        return urlsplit(url).scheme in ("http", "https") and \
            registrable_domain(url_host(url)) in HOSTS[platform]  # fmt: skip
    except InvalidUrl:
        return False


# -- Instagram Business Discovery ----------------------------------------------------

IG_FIELDS = ("caption,media_type,media_product_type,permalink,timestamp,like_count,"
             "comments_count")  # fmt: skip


def ig_item(m: dict[str, Any], source: str) -> dict[str, Any]:
    """One Graph API media object as a collected item."""
    caption = m.get("caption") or ""
    when = parse_datetime(m.get("timestamp"))
    kind = "reel" if m.get("media_product_type") == "REELS" else _IG_MEDIA.get(
        m.get("media_type") or "")  # fmt: skip
    return {
        "channel": "Instagram", "url": m.get("permalink") or "", "title": None,
        "published": when.date().isoformat() if when else None, "text": _clean(caption),
        "media": kind, "likes": m.get("like_count") if isinstance(m.get("like_count"), int)
        else None,
        "comments": m.get("comments_count") if isinstance(m.get("comments_count"), int)
        else None,
        "hashtags": hashtags(caption), "cta": cta(caption), "metrics_source": source,
    }  # fmt: skip


async def instagram_posts(handle: str, settings: InstagramSettings,
                          transport: httpx.AsyncBaseTransport | None = None, *,
                          token: str | None = None, user_id: str | None = None
                          ) -> tuple[dict[str, Any], int | None]:  # fmt: skip
    """A competitor professional account's latest posts with their public likes and
    comments, and its follower count, through Instagram Business Discovery: asked as
    the professional account ``user_id`` (else ``instagram.ig_user_id``) with
    ``token`` (else ``instagram.access_token``), which travels in a header."""
    token = token or str(settings.access_token)
    user_id = user_id or settings.ig_user_id
    if not token:
        return unavailable("no Instagram token (connect an Instagram account or set "
                           "GTM__INSTAGRAM__ACCESS_TOKEN)"), None  # fmt: skip
    if not user_id:
        return unavailable("no Instagram account to ask as (instagram.ig_user_id)"), None
    if not _HANDLE.fullmatch(handle):
        return unavailable(f"{handle!r} is not an Instagram handle"), None
    fields = (f"business_discovery.username({handle}){{followers_count,media_count,"
              f"media.limit({settings.max_posts}){{{IG_FIELDS}}}}}")  # fmt: skip
    url = f"{settings.endpoint.rstrip('/')}/{settings.api_version}/{user_id}"
    try:
        async with httpx.AsyncClient(timeout=settings.timeout, transport=transport,
                                     trust_env=False) as client:  # fmt: skip
            got = await client.get(url, params={"fields": fields},
                                   headers={"Authorization": f"Bearer {token}"})  # fmt: skip
        body = got.json()
    except (httpx.HTTPError, ValueError):
        return unavailable("the Instagram Graph API could not be read"), None
    if got.status_code != 200 or not isinstance(body, dict):
        message = str(((body or {}).get("error") or {}).get("message") or "")[:120] \
            if isinstance(body, dict) else ""  # fmt: skip
        return unavailable(f"the Instagram Graph API answered {got.status_code} ({message}): "
                           "Business Discovery reads only professional (business or "
                           "creator) accounts"), None  # fmt: skip
    found = body.get("business_discovery") or {}
    media = (found.get("media") or {}).get("data") or []
    items = [ig_item(m, "Instagram Business Discovery (Graph API)") for m in media
             if isinstance(m, dict) and m.get("permalink")]  # fmt: skip
    followers = found.get("followers_count")
    followers = followers if isinstance(followers, int) else None
    if not items:
        return unavailable(f"@{handle} has no public posts on Instagram"), followers
    return fact(items, [cite(i["url"], i["text"][:100] or i["url"]) for i in items[:5]],
                note=f"Instagram Business Discovery: its latest {len(items)} posts with "
                     "public likes and comments; reach, saves and shares are private"
                ), followers  # fmt: skip


# -- the social facet ----------------------------------------------------------------


def _tags_of(it: dict[str, Any]) -> list[str]:
    return it["hashtags"] if "hashtags" in it else \
        hashtags(f"{it.get('title') or ''} {it.get('text') or ''}")  # fmt: skip


def _ctas_of(it: dict[str, Any]) -> list[str]:
    return it["cta"] if "cta" in it else cta(f"{it.get('title') or ''} {it.get('text') or ''}")


def _source(channel: str, it: dict[str, Any]) -> str:
    if it.get("metrics_source"):
        return str(it["metrics_source"])
    return "YouTube Data API" if channel == "YouTube" else "search snippets"


def social(items: list[dict[str, Any]], tags: dict[int, dict[str, Any]],
           accounts: dict[str, dict[str, Any]], now: datetime) -> dict[str, Any]:  # fmt: skip
    """The ``social`` facet from the posts collected (``items``, social channels only
    count), the model's tags of them (``tags``: index -> category, theme) and its
    ``accounts`` (platform -> url, source, followers). Platforms are never mixed: a
    like on Instagram is not a like on YouTube. Pure; ``changes`` is set later."""
    since = now.date().toordinal() - SOCIAL_DAYS
    by: dict[str, list[int]] = {}
    for i, it in enumerate(items):
        if it["channel"] in SOCIAL_CHANNELS:
            by.setdefault(it["channel"], []).append(i)
    activity: dict[str, Any] = {}
    scores: dict[str, Any] = {}
    top: dict[str, Any] = {}
    snippet_only: list[str] = []
    cites = []
    for ch, ids in by.items():
        mine = [items[i] for i in ids]
        days = [d for it in mine if (d := _day(it))]
        recent = sum(d.toordinal() >= since for d in days)
        activity[ch] = {
            "posts_90d": recent, "per_week": round(recent / (SOCIAL_DAYS / 7), 1),
            "last_post": max(days).isoformat() if days else None,
            "undated": len(mine) - len(days),
            "media": _top([it.get("media") or media_of(ch, it["url"]) for it in mine]),
            "categories": _top([(tags.get(i) or {}).get("category") for i in ids]),
            "themes": _top([(tags.get(i) or {}).get("theme") for i in ids]),
            "hashtags": _top([h for it in mine for h in _tags_of(it)]),
            "ctas": _top([c for it in mine for c in _ctas_of(it)]),
        }  # fmt: skip
        cites += [cite(it["url"], it.get("title") or it.get("text") or it["url"])
                  for it in mine[:2]]  # fmt: skip
        metrics = sorted({m for it in mine for m in METRICS if isinstance(it.get(m), int)})
        if not metrics:
            snippet_only.append(ch)
            continue
        scored = sorted(((e, i) for i in ids if (e := engagement(items[i])) is not None),
                        key=lambda x: -x[0])  # fmt: skip
        scores[ch] = {"median": round(median(e for e, _ in scored), 1) if scored else None,
                      "posts": len(scored), "metrics": metrics,
                      "source": sorted({_source(ch, it) for it in mine})}  # fmt: skip
        ranked: list[tuple[int | None, int]] = list(scored) or [(None, i) for i in sorted(
            ids, key=lambda i: -(items[i].get("views") or 0))]  # fmt: skip
        top[ch] = [{
            "url": items[i]["url"], "text": (items[i].get("title") or items[i].get("text")
                                             or "")[:160],
            "published": items[i].get("published"),
            "media": items[i].get("media") or media_of(ch, items[i]["url"]),
            "category": (tags.get(i) or {}).get("category"),
            **{m: items[i].get(m) for m in METRICS}, "engagement": e,
        } for e, i in ranked[:TOP_POSTS]]  # fmt: skip
    for platform in accounts:
        activity.setdefault(platform, {"posts_90d": 0, "note": "linked; no post collected"})
    mix = Counter(c for ids in by.values() for i in ids
                  if (c := (tags.get(i) or {}).get("category")))  # fmt: skip
    gone = [_PRIVATE_WHY.get(m, f"{m}: private to the account owner; not public for a "
                                f"competitor") for m in PRIVATE_METRICS]  # fmt: skip
    gone += [f"{ch}: no public engagement metric through permitted access (its posts were "
             "read from search snippets)" for ch in snippet_only]  # fmt: skip
    top_cites = [cite(p["url"], p["text"] or p["url"]) for posts in top.values() for p in posts]
    return {
        "accounts": fact(accounts, [cite(a["url"], f"{p} profile ({a['source']})")
                                    for p, a in accounts.items()])
        if accounts else unavailable("no social account linked from its site, given or "
                                     "imported"),
        "activity": fact(activity, cites[:10]) if activity
        else unavailable("no social account or post found"),
        "categories": fact([[c, n] for c, n in mix.most_common()], cites[:10], "inferred",
                           "the model's reading of each post, from a closed list")
        if mix else unavailable("no post was read as one of the categories"),
        "engagement": fact(scores, top_cites[:10], note="median public interactions (likes "
                           "+ comments + shares) per post, per platform: never compare "
                           "across platforms") if scores
        else unavailable("no public engagement metric collected (search snippets carry "
                         "none)"),
        "top_posts": fact(top, top_cites[:10]) if top
        else unavailable("no post with a public metric collected"),
        "unavailable": fact(gone, [], note="what permitted public access cannot show"),
        "changes": unavailable("not compared yet"),
    }  # fmt: skip


def read_social(pack: dict[str, Any], items: list[dict[str, Any]],
                tags: dict[int, dict[str, Any]], previous: tuple[dict[str, Any], str] | None,
                now: datetime) -> None:  # fmt: skip
    """One read competitor's ``social`` facet, into its pack, from the items and tags
    marketing.read_marketing read, its accounts (``channels.accounts``), and changes
    against its ``previous`` pack (and the date of that analysis)."""
    accounts = _value(pack, "channels", "accounts") or {}
    pack["social"] = social(items, tags, accounts, now)
    pack["social"]["changes"] = social_changes(previous[0] if previous else None, pack,
                                               previous[1] if previous else None)  # fmt: skip


def _share(mix: Any) -> dict[str, float]:
    pairs = [p for p in mix or [] if isinstance(p, list) and len(p) == 2]
    total = sum(n for _, n in pairs) or 1
    return {c: n * 100 / total for c, n in pairs}


def _moved(before: Any, now: Any, at_least: float) -> bool:
    if not isinstance(before, int | float) or not isinstance(now, int | float):
        return False
    return now > 0 if before == 0 else abs(now - before) / before >= at_least


def social_changes(old: dict[str, Any] | None, new: dict[str, Any],
                   when: str | None) -> dict[str, Any]:  # fmt: skip
    """What changed in its social media since the previous analysis's pack (``old``,
    made ``when``): accounts, posting frequency (±50%), the mix of post categories (15
    points or more), new hashtags and median engagement (±25%, per platform). Pure."""
    if old is None:
        return unavailable("first analysis of this competitor; changes show from the next run")
    if "social" not in old:
        return unavailable("the previous analysis did not read its social media; changes "
                           "show from the next run")  # fmt: skip
    v: dict[str, Any] = {}
    before = set(_value(old, "social", "accounts") or {})
    now = set(_value(new, "social", "accounts") or {})
    v["accounts_added"], v["accounts_dropped"] = sorted(now - before), sorted(before - now)
    a_old = _value(old, "social", "activity") or {}
    a_new = _value(new, "social", "activity") or {}
    v["frequency"] = [{"platform": ch, "before": a_old[ch]["per_week"],
                       "now": a_new[ch]["per_week"]} for ch in a_new
                      if ch in a_old and _moved(a_old[ch].get("per_week"),
                                                a_new[ch].get("per_week"), MIN_FREQUENCY)]
    s_old = _share(_value(old, "social", "categories"))
    s_new = _share(_value(new, "social", "categories"))
    if s_old and s_new:
        v["categories"] = [{"category": c, "before": round(s_old.get(c, 0)),
                            "now": round(s_new.get(c, 0))}
                           for c in CATEGORIES
                           if abs(s_new.get(c, 0) - s_old.get(c, 0)) >= MIN_SHIFT]  # fmt: skip
    tags_old = {h[0] for a in a_old.values() for h in a.get("hashtags") or []}
    tags_new = {h[0] for a in a_new.values() for h in a.get("hashtags") or []}
    v["hashtags_new"] = sorted(tags_new - tags_old) if tags_old else []
    e_old = _value(old, "social", "engagement") or {}
    e_new = _value(new, "social", "engagement") or {}
    v["engagement"] = [{"platform": ch, "before": e_old[ch]["median"],
                        "now": e_new[ch]["median"]} for ch in e_new
                       if ch in e_old and _moved(e_old[ch].get("median"),
                                                 e_new[ch].get("median"), MIN_ENGAGEMENT)]
    v = {k: x for k, x in v.items() if x}
    return fact(v, [], "inferred",
                f"compared with the analysis of {when}" + ("" if v else "; nothing changed"))


# -- operator import -----------------------------------------------------------------

MAX_FILE_BYTES = 5_000_000


class PostImportError(ValueError):
    """An import file that cannot be stored (nothing of it is)."""


class ImportedPost(BaseModel):
    model_config = ConfigDict(extra="forbid")
    platform: Platform
    url: str = Field(max_length=2000)
    published: date | None = None
    caption: str = Field("", max_length=5000)
    media: Media | None = None
    likes: int | None = Field(None, ge=0)
    comments: int | None = Field(None, ge=0)
    shares: int | None = Field(None, ge=0)
    views: int | None = Field(None, ge=0)
    # The licensed tool the metrics were exported from, if any.
    source_tool: str | None = Field(None, max_length=100)

    @model_validator(mode="after")
    def _on_its_platform(self) -> ImportedPost:
        if not _post_host_ok(self.platform, self.url):
            raise ValueError(f"{self.url} is not a {self.platform} post")
        return self


class ImportedCompetitor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain: str = Field(max_length=253)
    profiles: dict[Platform, str] = Field(default_factory=dict)
    posts: list[ImportedPost] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="after")
    def _profiles_on_their_platform(self) -> ImportedCompetitor:
        for platform, url in self.profiles.items():
            if profile_platform(url) != platform:
                raise ValueError(f"{url} is not a {platform} profile")
        return self


class PostImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    captured_at: AwareDatetime
    competitors: list[ImportedCompetitor] = Field(max_length=500)


def _domain(raw: str) -> str:
    text = raw.strip().lower()
    try:
        return registrable_domain(url_host(text if "//" in text else f"https://{text}"))
    except InvalidUrl as exc:
        raise PostImportError(f"not a domain: {raw!r}") from exc


def import_posts(engine: Engine, data: bytes, operator: str) -> dict[str, Any]:
    """Store one import file (all of it or, on any error, none of it). Returns counts."""
    operator = operator.strip()
    if not operator:
        raise PostImportError("an import needs the operator's name")
    if len(data) > MAX_FILE_BYTES:
        raise PostImportError(f"import file over {MAX_FILE_BYTES // 1_000_000} MB")
    try:
        parsed = PostImport.model_validate_json(data)
    except ValidationError as exc:
        raise PostImportError(f"invalid import file: {exc}") from exc
    import_id = f"imp_{hashlib.sha256(data).hexdigest()[:16]}"  # the same file is the same import
    rows: list[dict[str, Any]] = [{"domain": _domain(c.domain), "import_id": import_id,
                                   "operator": operator,
             "captured_at": parsed.captured_at, "profiles": c.profiles,
             "posts": [p.model_dump(mode="json") for p in c.posts]}
            for c in parsed.competitors]  # fmt: skip
    added = 0
    with engine.begin() as conn:
        for row in rows:
            new = conn.execute(pg_insert(SocialCapture).values(**row)
                               .on_conflict_do_nothing(index_elements=["domain", "import_id"])
                               .returning(SocialCapture.id)).scalar_one_or_none()  # fmt: skip
            added += new is not None
    return {"import_id": import_id, "competitors": len(rows),
            "posts": sum(len(r["posts"]) for r in rows), "added": added}  # fmt: skip


def _imported(p: dict[str, Any], operator: str) -> dict[str, Any]:
    caption = p.get("caption") or ""
    by = ", ".join(x for x in (p.get("source_tool"), operator) if x)
    return {"channel": p["platform"], "url": p["url"], "title": None,
            "published": p.get("published"), "text": _clean(caption), "media": p.get("media"),
            **{m: p.get(m) for m in METRICS}, "hashtags": hashtags(caption),
            "cta": cta(caption), "metrics_source": f"operator import ({by})"}  # fmt: skip


def load_captures(engine: Engine, domains: list[str]) -> dict[str, dict[str, Any]]:
    """Per competitor domain with an import: its profiles (the latest import naming a
    platform wins) and its posts (each once, as its latest capture shows it)."""
    wanted = sorted({registrable_domain(d.strip().lower()) for d in domains if d.strip()})
    if not wanted:
        return {}
    with engine.connect() as conn:
        rows = conn.execute(
            select(SocialCapture.domain, SocialCapture.operator, SocialCapture.profiles,
                   SocialCapture.posts)
            .where(SocialCapture.domain.in_(wanted))
            .order_by(SocialCapture.captured_at, SocialCapture.id)
        ).all()  # fmt: skip
    out: dict[str, dict[str, Any]] = {}
    latest: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
    for r in rows:
        cap = out.setdefault(r.domain, {"profiles": {}, "posts": []})
        cap["profiles"].update(r.profiles)
        for p in r.posts:
            latest.setdefault(r.domain, {})[_post_key(p["platform"], p["url"])] = \
                _imported(p, r.operator)  # fmt: skip
    for domain, posts in latest.items():
        out[domain]["posts"] = list(posts.values())
    return out
