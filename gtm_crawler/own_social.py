"""The company's own social accounts, read through the connections its users made
(connect.py, spec F): its posts of the last 90 days with their public metrics (for the
"you" column next to competitors) and their private ones (reach, saves, shares,
impressions, watch time, audience), which only the account owner can see and which
are never compared with a competitor's.

Each provider's metric names live in one constant: Meta retires metrics often, so a
metric the API refuses is left out (and said so), never fatal."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy import Engine
from starlette.concurrency import run_in_threadpool

from .config import Settings
from .connect import linkedin_headers, mark, stored, token_for
from .marketing import SOCIAL_DAYS, _clean, _count, video_kind
from .pack import cite, fact, unavailable
from .parse.structured import parse_datetime
from .social import cta, hashtags, ig_item

log = logging.getLogger(__name__)

MAX_POSTS = 50
MAX_INSIGHT_POSTS = 25
IG_POST_METRICS = ("reach", "saved", "shares", "views", "total_interactions")
IG_BREAKDOWNS = ("age", "gender", "country")
FB_POST_METRICS = ("post_impressions_unique", "post_clicks")
YT_METRICS = ("views", "estimatedMinutesWatched", "likes", "comments", "shares",
              "subscribersGained")  # fmt: skip
# Of YT_METRICS, those only the owner sees (views, likes, comments are public).
YT_PRIVATE = ("estimatedMinutesWatched", "shares", "subscribersGained")
# Private metrics as the "you" column names them.
PRIVATE_NAMES = {"reach": "reach", "saved": "saves", "shares": "shares", "views": "views",
                 "total_interactions": "interactions", "post_impressions_unique": "reach",
                 "post_clicks": "clicks", "estimatedMinutesWatched": "watch_minutes",
                 "subscribersGained": "subscribers_gained", "impressionCount": "impressions",
                 "clickCount": "clicks", "shareCount": "shares"}  # fmt: skip
SOURCE = "your connected account"
KIND_CHANNEL = {"instagram": "Instagram", "facebook_page": "Facebook", "youtube": "YouTube",
                "linkedin_page": "LinkedIn"}  # fmt: skip


class Unreadable(Exception):
    def __init__(self, message: str, refused: bool = False) -> None:
        super().__init__(message)
        self.refused = refused  # the token itself was refused: the user reconnects


async def _json(client: httpx.AsyncClient, url: str, token: str,
                params: dict[str, Any] | None = None,
                headers: dict[str, str] | None = None) -> Any:  # fmt: skip
    got = await client.get(url, params=params,
                           headers={"Authorization": f"Bearer {token}", **(headers or {})})
    if got.status_code == 401:
        raise Unreadable("the token was refused (401): reconnect the account", refused=True)
    if got.status_code != 200:
        raise Unreadable(f"{url.split('?')[0]} answered {got.status_code}")
    return got.json()


def _since(now: datetime) -> datetime:
    return now - timedelta(days=SOCIAL_DAYS)


async def _insights(client: httpx.AsyncClient, url: str, token: str, metrics: tuple[str, ...],
                    refused: set[str], **params: Any) -> dict[str, int]:  # fmt: skip
    """The metrics an insights edge gives, asked one by one once one is refused (a
    retired or unsupported metric must not lose the others)."""
    wanted = [m for m in metrics if m not in refused]
    if not wanted:
        return {}
    try:
        data = await _json(client, url, token, {"metric": ",".join(wanted), **params})
    except Unreadable:
        if len(wanted) == 1:
            refused.add(wanted[0])
            return {}
        out: dict[str, int] = {}
        for m in wanted:
            out |= await _insights(client, url, token, (m,), refused, **params)
        return out
    out = {}
    for d in (data or {}).get("data") or []:
        value = (d.get("total_value") or {}).get("value")
        if value is None and d.get("values"):
            value = d["values"][-1].get("value")
        if isinstance(value, int):
            out[d.get("name")] = value
    return out


async def instagram(settings: Settings, row: Any, token: str, client: httpx.AsyncClient,
                    now: datetime) -> dict[str, Any]:  # fmt: skip
    base = f"https://graph.facebook.com/{settings.integrations.graph_version}"
    me = await _json(client, f"{base}/{row.account_id}", token,
                     {"fields": "username,followers_count,media_count"})  # fmt: skip
    media = await _json(client, f"{base}/{row.account_id}/media", token, {
        "fields": "id,caption,media_type,media_product_type,permalink,timestamp,like_count,"
                  "comments_count", "limit": MAX_POSTS})  # fmt: skip
    since = _since(now)
    items: list[dict[str, Any]] = []
    refused: set[str] = set()
    for m in (media or {}).get("data") or []:
        when = parse_datetime(m.get("timestamp"))
        if not m.get("permalink") or (when and when < since):
            continue
        item = ig_item(m, f"{SOURCE} (Instagram Graph API)")
        if len(items) < MAX_INSIGHT_POSTS and m.get("id"):
            got = await _insights(client, f"{base}/{m['id']}/insights", token, IG_POST_METRICS,
                                  refused)  # fmt: skip
            item["private"] = {PRIVATE_NAMES[k]: v for k, v in got.items()}
        items.append(item)
    audience: dict[str, Any] = {}
    for b in IG_BREAKDOWNS:
        try:
            data = await _json(client, f"{base}/{row.account_id}/insights", token, {
                "metric": "follower_demographics", "period": "lifetime",
                "metric_type": "total_value", "breakdown": b})  # fmt: skip
        except Unreadable:
            continue  # under 100 followers, Instagram gives no demographics
        for d in (data or {}).get("data") or []:
            for br in ((d.get("total_value") or {}).get("breakdowns") or [])[:1]:
                audience[b] = sorted(([r["dimension_values"][0], r["value"]]
                                      for r in br.get("results") or []
                                      if r.get("dimension_values")),
                                     key=lambda x: -x[1])[:5]  # fmt: skip
    username = (me or {}).get("username")
    return {"items": items, "url": f"https://www.instagram.com/{username}/" if username else None,
            "followers": (me or {}).get("followers_count"), "audience": audience,
            "refused": sorted(refused)}  # fmt: skip


def _fb_media(post: dict[str, Any]) -> str | None:
    kind = str((((post.get("attachments") or {}).get("data") or [{}])[0]).get("media_type")
               or "").lower()  # fmt: skip
    return {"photo": "image", "video": "video", "album": "carousel", "link": "text"}.get(kind)


async def facebook(settings: Settings, row: Any, token: str, client: httpx.AsyncClient,
                   now: datetime) -> dict[str, Any]:  # fmt: skip
    base = f"https://graph.facebook.com/{settings.integrations.graph_version}"
    page = await _json(client, f"{base}/{row.account_id}", token,
                       {"fields": "name,link,followers_count"})  # fmt: skip
    posts = await _json(client, f"{base}/{row.account_id}/posts", token, {
        "fields": "id,message,created_time,permalink_url,attachments{media_type},"
                  "reactions.summary(total_count).limit(0),"
                  "comments.summary(total_count).limit(0),shares",
        "since": int(_since(now).timestamp()), "limit": MAX_POSTS})  # fmt: skip
    items: list[dict[str, Any]] = []
    refused: set[str] = set()
    for p in (posts or {}).get("data") or []:
        if not p.get("permalink_url"):
            continue
        when = parse_datetime(p.get("created_time"))
        message = p.get("message") or ""
        item = {
            "channel": "Facebook", "url": p["permalink_url"], "title": None,
            "published": when.date().isoformat() if when else None, "text": _clean(message),
            "media": _fb_media(p),
            "likes": ((p.get("reactions") or {}).get("summary") or {}).get("total_count"),
            "comments": ((p.get("comments") or {}).get("summary") or {}).get("total_count"),
            "shares": (p.get("shares") or {}).get("count", 0),
            "views": None, "hashtags": hashtags(message), "cta": cta(message),
            "metrics_source": f"{SOURCE} (Facebook Graph API)",
        }  # fmt: skip
        if len(items) < MAX_INSIGHT_POSTS and p.get("id"):
            got = await _insights(client, f"{base}/{p['id']}/insights", token, FB_POST_METRICS,
                                  refused)  # fmt: skip
            item["private"] = {PRIVATE_NAMES[k]: v for k, v in got.items()}
        items.append(item)
    return {"items": items, "url": (page or {}).get("link"),
            "followers": (page or {}).get("followers_count"), "audience": {},
            "refused": sorted(refused)}  # fmt: skip


YT = "https://www.googleapis.com/youtube/v3"
YT_ANALYTICS = "https://youtubeanalytics.googleapis.com/v2/reports"
LI = "https://api.linkedin.com/rest"


async def youtube(settings: Settings, row: Any, token: str, client: httpx.AsyncClient,
                  now: datetime) -> dict[str, Any]:  # fmt: skip
    """The channel's uploads of the last 90 days (public views, likes, comments) and,
    from YouTube Analytics, each one's watch time, shares and subscribers gained, and
    its viewers by age and gender."""
    channel = await _json(client, f"{YT}/channels", token,
                          {"part": "contentDetails,statistics", "id": row.account_id})
    items0 = ((channel or {}).get("items") or [{}])[0]
    uploads = ((items0.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads")
    stats = items0.get("statistics") or {}
    subs = None if stats.get("hiddenSubscriberCount") else _count(stats.get("subscriberCount"))
    if not uploads:
        raise Unreadable("the channel has no uploads playlist")
    listed = await _json(client, f"{YT}/playlistItems", token,
                         {"part": "contentDetails", "playlistId": uploads, "maxResults": 50})
    ids = [i["contentDetails"]["videoId"] for i in (listed or {}).get("items") or []
           if (i.get("contentDetails") or {}).get("videoId")]  # fmt: skip
    videos = await _json(client, f"{YT}/videos", token,
                         {"part": "snippet,statistics", "id": ",".join(ids)}) if ids else {}
    since = _since(now)
    items: list[dict[str, Any]] = []
    for v in (videos or {}).get("items") or []:
        snip, st = v.get("snippet") or {}, v.get("statistics") or {}
        when = parse_datetime(snip.get("publishedAt"))
        if when is None or when < since:
            continue
        words = f"{snip.get('title') or ''} {snip.get('description') or ''}"
        items.append({
            "channel": "YouTube", "url": f"https://www.youtube.com/watch?v={v.get('id')}",
            "title": _clean(snip.get("title")) or None, "published": when.date().isoformat(),
            "text": _clean(snip.get("description")), "media": "video",
            "views": _count(st.get("viewCount")), "likes": _count(st.get("likeCount")),
            "comments": _count(st.get("commentCount")), "hashtags": hashtags(words),
            "cta": cta(words), "metrics_source": f"{SOURCE} (YouTube Data API)", "private": {},
            "kind": video_kind(snip.get("title")), "_id": v.get("id"),
        })  # fmt: skip
    refused: set[str] = set()
    period = {"ids": f"channel=={row.account_id}", "startDate": since.date().isoformat(),
              "endDate": now.date().isoformat()}  # fmt: skip
    if items:
        try:
            report = await _json(client, YT_ANALYTICS, token, {
                **period, "metrics": ",".join(YT_METRICS), "dimensions": "video",
                "filters": "video==" + ",".join(i["_id"] for i in items),
                "maxResults": 50})  # fmt: skip
            names = [h["name"] for h in (report or {}).get("columnHeaders") or []]
            by_id = {r[0]: dict(zip(names, r, strict=False))
                     for r in (report or {}).get("rows") or []}  # fmt: skip
            for it in items:
                got = by_id.get(it["_id"]) or {}
                it["private"] = {PRIVATE_NAMES[m]: got[m] for m in YT_PRIVATE
                                 if isinstance(got.get(m), int | float)}  # fmt: skip
        except Unreadable:
            refused.add("YouTube Analytics (per video)")
    audience: dict[str, Any] = {}
    try:
        report = await _json(client, YT_ANALYTICS, token, {
            **period, "metrics": "viewerPercentage", "dimensions": "ageGroup,gender",
            "sort": "-viewerPercentage"})  # fmt: skip
        audience["age_gender"] = [[f"{r[0]} {r[1]}", r[2]]
                                  for r in ((report or {}).get("rows") or [])[:5]]
    except Unreadable:
        refused.add("YouTube Analytics (audience)")
    for it in items:
        it.pop("_id", None)
    return {"items": items, "url": f"https://www.youtube.com/channel/{row.account_id}",
            "followers": subs, "audience": audience, "refused": sorted(refused)}


def _li_url(urn: str) -> str:
    return f"https://www.linkedin.com/feed/update/{urn}/"


def _li_media(post: dict[str, Any]) -> str | None:
    content = post.get("content") or {}
    if "multiImage" in content or "carousel" in content:
        return "carousel"
    media = str((content.get("media") or {}).get("id") or "")
    return "video" if ":video:" in media else "image" if ":image:" in media else \
        "text" if not content else None  # fmt: skip


async def linkedin(settings: Settings, row: Any, token: str, client: httpx.AsyncClient,
                   now: datetime) -> dict[str, Any]:  # fmt: skip
    """The company page's posts of the last 90 days with their likes, comments and
    reposts, and (private) impressions, unique impressions and clicks; its followers.
    Needs LinkedIn's Community Management API approval for the app."""
    h = linkedin_headers(settings.integrations)
    org = f"urn:li:organization:{row.account_id}"
    posts = await _json(client, f"{LI}/posts", token,
                        {"q": "author", "author": org, "count": 50, "sortBy": "LAST_MODIFIED"},
                        h)  # fmt: skip
    since_ms = _since(now).timestamp() * 1000
    items: list[dict[str, Any]] = []
    for p in (posts or {}).get("elements") or []:
        urn, at = p.get("id"), p.get("publishedAt")
        if not urn or not isinstance(at, int) or at < since_ms:
            continue
        text = p.get("commentary") or ""
        items.append({
            "channel": "LinkedIn", "url": _li_url(urn), "title": None,
            "published": datetime.fromtimestamp(at / 1000, UTC).date().isoformat(),
            "text": _clean(text), "media": _li_media(p), "likes": None, "comments": None,
            "shares": None, "views": None, "hashtags": hashtags(text), "cta": cta(text),
            "metrics_source": f"{SOURCE} (LinkedIn API)", "private": {}, "_urn": urn,
        })  # fmt: skip
    refused: set[str] = set()
    if items:
        lists = {k: ",".join(quote(i["_urn"], safe="") for i in items
                             if f":{k}:" in i["_urn"]) for k in ("share", "ugcPost")}
        query = "&".join([f"q=organizationalEntity&organizationalEntity={quote(org, safe='')}"]
                         + [f"{k}s=List({v})" for k, v in lists.items() if v])  # fmt: skip
        try:
            stats = await _json(client, f"{LI}/organizationalEntityShareStatistics?{query}",
                                token, headers=h)  # fmt: skip
            by_urn = {e.get("share") or e.get("ugcPost"): e.get("totalShareStatistics") or {}
                      for e in (stats or {}).get("elements") or []}  # fmt: skip
            for it in items:
                s = by_urn.get(it["_urn"]) or {}
                it["likes"], it["comments"] = s.get("likeCount"), s.get("commentCount")
                it["shares"] = s.get("shareCount")
                it["private"] = {k: s[m] for m, k in (("impressionCount", "impressions"),
                                                      ("uniqueImpressionsCount", "reach"),
                                                      ("clickCount", "clicks"))
                                 if isinstance(s.get(m), int)}  # fmt: skip
        except Unreadable:
            refused.add("post statistics")
    followers = None
    try:
        size = await _json(client, f"{LI}/networkSizes/{quote(org, safe='')}", token,
                           {"edgeType": "COMPANY_FOLLOWED_BY_MEMBER"}, h)  # fmt: skip
        followers = (size or {}).get("firstDegreeSize")
    except Unreadable:
        refused.add("follower count")
    for it in items:
        it.pop("_urn", None)
    return {"items": items, "url": f"https://www.linkedin.com/company/{row.account_id}/",
            "followers": followers if isinstance(followers, int) else None, "audience": {},
            "refused": sorted(refused)}


READERS = {"instagram": instagram, "facebook_page": facebook, "youtube": youtube,
           "linkedin_page": linkedin}  # fmt: skip


def _private(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Per private metric, its median per post and the posts it was read for."""
    names = sorted({k for it in items for k in it.get("private") or {}})
    out = {}
    for name in names:
        values = [it["private"][name] for it in items
                  if isinstance((it.get("private") or {}).get(name), int)]  # fmt: skip
        out[name] = {"median": round(median(values), 1), "posts": len(values)}
    return out


async def own_social(engine: Engine, settings: Settings, organization_id: int, now: datetime,
                     transport: httpx.AsyncBaseTransport | None = None
                     ) -> dict[str, Any]:  # fmt: skip
    """The company's connected accounts read: ``items`` (spec-E items with public
    metrics and a ``private`` block), ``accounts`` (platform -> url, source, followers),
    ``private`` (a fact: per platform, private metric medians, followers, audience) and
    ``notes`` (what could not be read)."""
    if not settings.integrations.encryption_key:
        return {"items": [], "accounts": {}, "notes": [],
                "private": unavailable("account connections are not configured "
                                       "(integrations.encryption_key)")}  # fmt: skip
    rows = [r for r in await run_in_threadpool(stored, engine, organization_id)
            if r.account_kind in KIND_CHANNEL]  # ad accounts: meta_ads.py
    items: list[dict[str, Any]] = []
    accounts: dict[str, dict[str, Any]] = {}
    private: dict[str, Any] = {}
    notes: list[str] = []
    if not rows:
        return {"items": [], "accounts": {}, "notes": [],
                "private": unavailable("no social account connected (connect one under "
                                       "integrations)")}  # fmt: skip
    async with httpx.AsyncClient(timeout=settings.integrations.timeout, transport=transport,
                                 trust_env=False) as client:  # fmt: skip
        for row in rows:
            channel = KIND_CHANNEL[row.account_kind]
            reader = READERS.get(row.account_kind)
            if reader is None:
                notes.append(f"{channel} {row.account_name}: not read yet")
                continue
            token = await token_for(engine, settings.integrations, row, client)
            if token is None:
                notes.append(f"{channel} {row.account_name}: reconnect the account")
                continue
            try:
                got = await reader(settings, row, token, client, now)
            except (Unreadable, httpx.HTTPError, ValueError) as exc:
                log.warning("own_social.unreadable", extra={"connection_id": row.id,
                                                            "kind": row.account_kind})
                if isinstance(exc, Unreadable) and exc.refused:
                    await run_in_threadpool(mark, engine, row.id, "expired")
                notes.append(f"{channel} {row.account_name}: {exc}")
                continue
            items += got["items"]
            accounts[channel] = {"url": got["url"] or "", "source": "connected",
                                 "name": row.account_name,
                                 **({"followers": got["followers"]}
                                    if isinstance(got["followers"], int) else {})}
            private[channel] = {"metrics": _private(got["items"]),
                                "followers": got["followers"], "audience": got["audience"],
                                "posts": len(got["items"])}  # fmt: skip
            if got["refused"]:
                notes.append(f"{channel}: the API no longer gives {', '.join(got['refused'])}")
    cites = [cite(it["url"], it.get("text") or it["url"]) for it in items[:10]]
    return {"items": items, "accounts": accounts, "notes": notes,
            "private": fact(private, cites, note="private to your accounts (only you can see "
                            "these): never compared with a competitor's")
            if private else unavailable("; ".join(notes) or "no connected account read")}
