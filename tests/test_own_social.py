"""The company's own connected accounts (own_social.py, spec F)."""

import asyncio
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import Engine

from gtm_crawler.config import Settings
from gtm_crawler.connect import store, stored
from gtm_crawler.db.store import ensure_organization
from gtm_crawler.own_social import own_social
from gtm_crawler.social import social

from .test_connect import S

NOW = datetime(2026, 11, 19, tzinfo=UTC)
SETTINGS = replace(Settings(), integrations=S)


def _org(engine: Engine, *accounts: tuple[str, str, dict[str, Any]]) -> int:
    with engine.begin() as conn:
        org = ensure_organization(conn, f"own{uuid.uuid4().hex[:8]}.com")
    for provider, kind, extra in accounts:
        store(engine, S, org, provider, [{"account_kind": kind, "account_id": extra["id"],
                                          "account_name": extra.get("name", "Acme"),
                                          "token": extra.get("token", "tok"), "refresh": None,
                                          "expires_at": None, "scopes": ["s"]}])  # fmt: skip
    return org


def _read(engine: Engine, org: int, handler: Any) -> dict[str, Any]:
    return asyncio.run(own_social(engine, SETTINGS, org, NOW, httpx.MockTransport(handler)))


IG_MEDIA = {"data": [
    {"id": "m1", "caption": "Launch day #acme Book a demo", "media_type": "VIDEO",
     "media_product_type": "REELS", "permalink": "https://www.instagram.com/reel/M1/",
     "timestamp": "2026-11-10T09:00:00+0000", "like_count": 300, "comments_count": 20},
    {"id": "m2", "caption": "Tips", "media_type": "IMAGE", "media_product_type": "FEED",
     "permalink": "https://www.instagram.com/p/M2/", "timestamp": "2026-11-01T09:00:00+0000",
     "like_count": 100, "comments_count": 4},
    {"id": "m3", "caption": "Old", "media_type": "IMAGE",
     "permalink": "https://www.instagram.com/p/M3/", "timestamp": "2026-01-01T09:00:00+0000"},
]}  # fmt: skip


def instagram(request: httpx.Request) -> httpx.Response:
    assert request.headers["authorization"] == "Bearer tok"
    path, q = request.url.path, request.url.params
    if path.endswith("/ig1"):
        return httpx.Response(200, json={"username": "acme", "followers_count": 9000})
    if path.endswith("/ig1/media"):
        return httpx.Response(200, json=IG_MEDIA)
    if path.endswith("/ig1/insights"):
        return httpx.Response(200, json={"data": [{"name": "follower_demographics",
                              "total_value": {"breakdowns": [{"results": [
                                  {"dimension_values": ["25-34"], "value": 4000},
                                  {"dimension_values": ["18-24"], "value": 3000}]}]}}]})
    assert path.endswith("/insights")
    metrics = q["metric"].split(",")
    if "views" in metrics:  # retired for this media: the whole request is refused
        return httpx.Response(400, json={"error": {"message": "invalid metric views"}})
    values = {"reach": {"m1": 5000, "m2": 1200}[path.split("/")[-2]], "saved": 40,
              "shares": 12, "total_interactions": 400}  # fmt: skip
    return httpx.Response(200, json={"data": [{"name": m, "values": [{"value": values[m]}]}
                                              for m in metrics]})  # fmt: skip


def test_own_instagram_posts_public_and_private_metrics(engine: Engine) -> None:
    org = _org(engine, ("meta", "instagram", {"id": "ig1", "name": "@acme"}))
    got = _read(engine, org, instagram)
    reel, image = got["items"]  # the January post is older than 90 days
    assert (reel["likes"], reel["comments"], reel["media"]) == (300, 20, "reel")
    assert reel["private"] == {"reach": 5000, "saves": 40, "shares": 12, "interactions": 400}
    assert got["accounts"]["Instagram"] == {"url": "https://www.instagram.com/acme/",
                                            "source": "connected", "name": "@acme",
                                            "followers": 9000}  # fmt: skip
    ig = got["private"]["value"]["Instagram"]
    assert ig["metrics"]["reach"] == {"median": 3100, "posts": 2}
    assert ig["audience"]["age"][0] == ["25-34", 4000]
    assert any("no longer gives views" in n for n in got["notes"])
    # The "you" column's public side is built like a competitor's; private stays apart.
    you = social(got["items"], {}, got["accounts"], NOW)
    assert you["engagement"]["value"]["Instagram"]["median"] == 212  # of 320 and 104
    assert "reach" not in str(you["engagement"]) and "private" not in str(you["top_posts"])


def test_own_facebook_page_reactions_comments_shares(engine: Engine) -> None:
    org = _org(engine, ("meta", "facebook_page", {"id": "p1"}))

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/p1"):
            return httpx.Response(200, json={"link": "https://facebook.com/acme",
                                             "followers_count": 1500})
        if path.endswith("/p1/posts"):
            return httpx.Response(200, json={"data": [{
                "id": "p1_1", "message": "Sale #acme shop now",
                "created_time": "2026-11-12T10:00:00+0000",
                "permalink_url": "https://www.facebook.com/acme/posts/1",
                "attachments": {"data": [{"media_type": "photo"}]},
                "reactions": {"summary": {"total_count": 50}},
                "comments": {"summary": {"total_count": 5}}, "shares": {"count": 3}}]})
        return httpx.Response(200, json={"data": [
            {"name": "post_impressions_unique", "values": [{"value": 2000}]},
            {"name": "post_clicks", "values": [{"value": 80}]}]})

    (post,) = _read(engine, org, handler)["items"]
    assert (post["likes"], post["comments"], post["shares"], post["media"]) == (50, 5, 3, "image")
    assert post["private"] == {"reach": 2000, "clicks": 80}
    assert post["cta"] == ["Shop now"]


def test_a_refused_token_marks_nothing_read_and_says_reconnect(engine: Engine) -> None:
    org = _org(engine, ("meta", "instagram", {"id": "ig1"}))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"code": 190}})

    got = _read(engine, org, handler)
    assert got["items"] == [] and got["private"]["status"] == "unavailable"
    assert "reconnect" in got["notes"][0]
    (row,) = stored(engine, org)
    assert row.status == "expired"  # the API lists it so the user reconnects


def test_competitors_are_asked_about_as_the_connected_instagram_account(engine: Engine) -> None:
    from gtm_crawler.analysis import _connected_instagram

    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a token that does not expire is not refreshed")

    org = _org(engine, ("meta", "facebook_page", {"id": "p1", "token": "page"}),
               ("meta", "instagram", {"id": "ig1", "token": "ig-tok"}))
    got = asyncio.run(_connected_instagram(engine, SETTINGS, org, httpx.MockTransport(never)))
    assert got == ("ig-tok", "ig1")
    assert asyncio.run(_connected_instagram(engine, SETTINGS, _org(engine), None)) is None
    assert asyncio.run(_connected_instagram(engine, Settings(), org, None)) is None  # no key


def test_the_api_shows_a_companys_connected_social_data_on_demand(
    engine: Engine, monkeypatch: Any
) -> None:
    from fastapi.testclient import TestClient

    from gtm_crawler import api as api_module

    real = api_module.own_social

    async def via_fake(*args: Any) -> dict[str, Any]:
        return await real(*args, transport=httpx.MockTransport(instagram))

    monkeypatch.setattr(api_module, "own_social", via_fake)
    org = _org(engine, ("meta", "instagram", {"id": "ig1", "name": "@acme"}))
    client = TestClient(api_module.create_app(SETTINGS, engine))
    got = client.get(f"/v1/companies/{org}/social")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["accounts"]["value"]["Instagram"]["followers"] == 9000
    assert body["engagement"]["value"]["Instagram"]["median"] == 212
    assert [p["url"] for p in body["posts"]] == ["https://www.instagram.com/reel/M1/",
                                                 "https://www.instagram.com/p/M2/"]
    assert body["private"]["value"]["Instagram"]["metrics"]["reach"]["median"] == 3100
    assert "tok" not in got.text  # no token ever leaves
    assert client.get("/v1/companies/999999999/social").status_code == 404


def test_nothing_connected_is_said(engine: Engine) -> None:
    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("nothing to ask")

    got = _read(engine, _org(engine), never)
    assert got["items"] == [] and "no social account connected" in got["private"]["note"]


def test_an_ad_account_is_not_a_social_account(engine: Engine) -> None:
    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("ad accounts are read by meta_ads.py")

    org = _org(engine, ("meta", "meta_ad_account", {"id": "act_11"}))
    got = _read(engine, org, never)
    assert got["items"] == [] and "no social account connected" in got["private"]["note"]


def test_own_youtube_public_stats_and_analytics(engine: Engine) -> None:
    org = _org(engine, ("google", "youtube", {"id": "UC1"}))

    def handler(request: httpx.Request) -> httpx.Response:
        path, q = request.url.path, request.url.params
        if path.endswith("/channels"):
            return httpx.Response(200, json={"items": [{
                "contentDetails": {"relatedPlaylists": {"uploads": "UU1"}},
                "statistics": {"subscriberCount": "1200"}}]})
        if path.endswith("/playlistItems"):
            return httpx.Response(200, json={"items": [{"contentDetails": {"videoId": "v1"}},
                                                       {"contentDetails": {"videoId": "v0"}}]})
        if path.endswith("/videos"):
            return httpx.Response(200, json={"items": [
                {"id": "v1", "snippet": {"title": "Product demo", "description": "Book a demo",
                                         "publishedAt": "2026-11-01T10:00:00Z"},
                 "statistics": {"viewCount": "900", "likeCount": "40", "commentCount": "6"}},
                {"id": "v0", "snippet": {"title": "Old", "publishedAt": "2025-01-01T00:00:00Z"},
                 "statistics": {}}]})  # fmt: skip
        assert request.url.host == "youtubeanalytics.googleapis.com"
        assert q["ids"] == "channel==UC1"
        if q["dimensions"] == "video":
            assert q["filters"] == "video==v1"
            return httpx.Response(200, json={
                "columnHeaders": [{"name": n} for n in ("video", "views",
                                  "estimatedMinutesWatched", "likes", "comments", "shares",
                                  "subscribersGained")],
                "rows": [["v1", 900, 3100, 40, 6, 9, 12]]})  # fmt: skip
        return httpx.Response(200, json={"rows": [["age25-34", "female", 31.5]]})

    got = _read(engine, org, handler)
    (video,) = got["items"]
    assert (video["views"], video["likes"], video["comments"], video["kind"]) == (
        900, 40, 6, "demo")
    assert video["private"] == {"watch_minutes": 3100, "shares": 9, "subscribers_gained": 12}
    yt = got["private"]["value"]["YouTube"]
    assert yt["followers"] == 1200 and yt["audience"]["age_gender"] == [["age25-34 female",
                                                                          31.5]]
    assert got["accounts"]["YouTube"]["url"] == "https://www.youtube.com/channel/UC1"


def test_own_youtube_without_analytics_scope_keeps_public_stats(engine: Engine) -> None:
    org = _org(engine, ("google", "youtube", {"id": "UC1"}))

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "youtubeanalytics.googleapis.com":
            return httpx.Response(403, json={"error": {"message": "insufficient scope"}})
        if path.endswith("/channels"):
            return httpx.Response(200, json={"items": [{"contentDetails": {
                "relatedPlaylists": {"uploads": "UU1"}}, "statistics": {
                "hiddenSubscriberCount": True}}]})
        if path.endswith("/playlistItems"):
            return httpx.Response(200, json={"items": [{"contentDetails": {"videoId": "v1"}}]})
        return httpx.Response(200, json={"items": [{"id": "v1", "snippet": {
            "title": "Tips", "publishedAt": "2026-11-01T10:00:00Z"},
            "statistics": {"viewCount": "10"}}]})

    got = _read(engine, org, handler)
    assert got["items"][0]["views"] == 10 and got["items"][0]["private"] == {}
    assert got["private"]["value"]["YouTube"]["followers"] is None  # hidden by the owner
    assert any("YouTube Analytics" in n for n in got["notes"])


def test_own_linkedin_page_posts_and_statistics(engine: Engine) -> None:
    org = _org(engine, ("linkedin", "linkedin_page", {"id": "123"}))
    published = int(datetime(2026, 11, 5, tzinfo=UTC).timestamp() * 1000)
    old = int(datetime(2025, 1, 5, tzinfo=UTC).timestamp() * 1000)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["linkedin-version"] == "202411"
        path = request.url.path
        if path.endswith("/rest/posts"):
            assert request.url.params["author"] == "urn:li:organization:123"
            return httpx.Response(200, json={"elements": [
                {"id": "urn:li:share:1", "commentary": "We are hiring #jobs",
                 "publishedAt": published,
                 "content": {"media": {"id": "urn:li:image:abc"}}},
                {"id": "urn:li:ugcPost:2", "commentary": "Old", "publishedAt": old}]})
        if "organizationalEntityShareStatistics" in path:
            assert "shares=List(urn%3Ali%3Ashare%3A1)" in str(request.url)
            return httpx.Response(200, json={"elements": [{"share": "urn:li:share:1",
                "totalShareStatistics": {"likeCount": 30, "commentCount": 4, "shareCount": 2,
                                         "impressionCount": 2500, "clickCount": 60,
                                         "uniqueImpressionsCount": 1800}}]})  # fmt: skip
        assert "networkSizes" in path
        return httpx.Response(200, json={"firstDegreeSize": 4321})

    got = _read(engine, org, handler)
    (post,) = got["items"]
    assert post["url"] == "https://www.linkedin.com/feed/update/urn:li:share:1/"
    assert (post["likes"], post["comments"], post["shares"], post["media"]) == (30, 4, 2, "image")
    assert post["private"] == {"impressions": 2500, "reach": 1800, "clicks": 60}
    assert got["accounts"]["LinkedIn"]["followers"] == 4321


def test_own_linkedin_without_partner_approval_says_so(engine: Engine) -> None:
    org = _org(engine, ("linkedin", "linkedin_page", {"id": "123"}))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "Not enough permissions"})

    got = _read(engine, org, handler)
    assert got["items"] == [] and "403" in got["notes"][0]
