"""A competitor's social media (social.py, spec F)."""

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine

from gtm_crawler.config import InstagramSettings, Secret
from gtm_crawler.social import (
    PRIVATE_METRICS,
    PostImportError,
    cta,
    engagement,
    hashtags,
    import_posts,
    instagram_posts,
    load_captures,
    media_of,
    merge_profiles,
    social,
    social_changes,
)

NOW = datetime(2026, 11, 19, tzinfo=UTC)


# -- enrichment ----------------------------------------------------------------------


def test_cta_reads_the_closed_list_once_each() -> None:
    assert cta("Book a demo today! Or start your free trial. Book a DEMO.") == [
        "Book a demo", "Free trial"]  # fmt: skip
    assert cta("Link in bio for 20% off - shop now") == ["Shop now", "Link in bio"]
    assert cta("Nothing to do here") == []


def test_hashtags_lowercase_once_each() -> None:
    assert hashtags("New #AI agents #outbound #ai & co #1") == ["#ai", "#outbound"]


def test_engagement_sums_public_metrics_or_is_none() -> None:
    assert engagement({"likes": 10, "comments": 2}) == 12
    assert engagement({"likes": 10, "comments": None, "shares": 3}) == 13
    assert engagement({"views": 900}) is None  # views are reach, not engagement
    assert engagement({}) is None


def test_media_from_the_post_url_when_nothing_better() -> None:
    assert media_of("Instagram", "https://www.instagram.com/reel/abc/") == "reel"
    assert media_of("Instagram", "https://www.instagram.com/p/abc/") is None  # image or carousel
    assert media_of("Facebook", "https://www.facebook.com/rival/videos/1/") == "video"
    assert media_of("TikTok", "https://www.tiktok.com/@rival/video/123") == "video"
    assert media_of("YouTube", "https://www.youtube.com/watch?v=x") == "video"
    assert media_of("LinkedIn", "https://www.linkedin.com/posts/rival_a") is None


def test_profiles_the_user_gave_win_over_import_and_site() -> None:
    got = merge_profiles(site={"LinkedIn": "https://linkedin.com/company/a",
                               "X": "https://x.com/a"},
                         imported={"X": "https://x.com/a_import",
                                   "Instagram": "https://instagram.com/a_i"},
                         user={"X": "https://x.com/a_user"})  # fmt: skip
    assert got == {
        "LinkedIn": {"url": "https://linkedin.com/company/a", "source": "site"},
        "X": {"url": "https://x.com/a_user", "source": "user"},
        "Instagram": {"url": "https://instagram.com/a_i", "source": "import"},
    }


# -- Instagram Business Discovery ----------------------------------------------------

IG = InstagramSettings(ig_user_id="1789", access_token=Secret("tok"), max_posts=10)
DISCOVERY = {"business_discovery": {"followers_count": 5400, "media_count": 310, "media": {
    "data": [
        {"id": "1", "caption": "New AI agents are here #launch Book a demo",
         "media_type": "VIDEO", "media_product_type": "REELS",
         "permalink": "https://www.instagram.com/reel/AAA/",
         "timestamp": "2026-11-10T09:00:00+0000", "like_count": 120, "comments_count": 8},
        {"id": "2", "caption": "Three tips for outbound", "media_type": "CAROUSEL_ALBUM",
         "media_product_type": "FEED", "permalink": "https://www.instagram.com/p/BBB/",
         "timestamp": "2026-10-01T09:00:00+0000", "comments_count": 3},
    ]}}, "id": "1789"}  # fmt: skip


def _ig(handler: Any, handle: str = "rival.app",
        settings: InstagramSettings = IG) -> tuple[dict[str, Any], int | None]:  # fmt: skip
    return asyncio.run(instagram_posts(handle, settings, httpx.MockTransport(handler)))


def test_instagram_business_discovery_reads_posts_and_metrics() -> None:
    asked: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json=DISCOVERY)

    got, followers = _ig(handler)
    assert followers == 5400
    first, second = got["value"]
    assert (first["channel"], first["url"], first["published"], first["media"]) == (
        "Instagram", "https://www.instagram.com/reel/AAA/", "2026-11-10", "reel")
    assert (first["likes"], first["comments"], first["hashtags"], first["cta"]) == (
        120, 8, ["#launch"], ["Book a demo"])  # fmt: skip
    # Likes hidden by the account: unknown, not zero.
    assert (second["media"], second["likes"], second["comments"]) == ("carousel", None, 3)
    (request,) = asked
    assert request.url.path == "/v21.0/1789"
    assert "business_discovery.username(rival.app)" in request.url.params["fields"]
    # The token travels in a header, never in a URL that could be logged.
    assert request.headers["authorization"] == "Bearer tok"
    assert "tok" not in str(request.url)


def test_instagram_unavailable_without_token_bad_handle_or_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "Invalid user id",
                                                   "error_subcode": 2207013}})  # fmt: skip

    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must not be asked")

    off, _ = _ig(never, settings=InstagramSettings())
    assert off["status"] == "unavailable" and "token" in off["note"]
    # A handle is spliced into the fields expression: anything but a handle is refused.
    odd, _ = _ig(never, handle="a){id},x(")
    assert odd["status"] == "unavailable"
    refused, followers = _ig(refuse)
    assert refused["status"] == "unavailable" and "professional" in refused["note"]
    assert followers is None


# -- the social facet ----------------------------------------------------------------


def _item(channel: str, published: str | None, **kw: Any) -> dict[str, Any]:
    url = kw.pop("url", f"https://{channel.lower()}.com/p/{uuid.uuid4().hex[:6]}")
    return {"channel": channel, "url": url, "title": kw.pop("title", None),
            "published": published, "text": kw.pop("text", ""), **kw}  # fmt: skip


ITEMS = [
    _item("Instagram", "2026-11-10", likes=120, comments=8, media="reel",
          text="#launch Book a demo"),
    _item("Instagram", "2026-11-01", likes=40, comments=2, media="image", text="#launch tips"),
    _item("Instagram", "2026-10-20", likes=None, comments=1, media="carousel"),
    _item("Instagram", "2026-10-02", likes=900, comments=50, media="reel"),
    _item("LinkedIn", "2026-11-12", text="Our founder on AI #ai"),
    _item("LinkedIn", None, text="Customer story: Acme"),
    _item("Blog", "2026-11-11", text="not social"),
    _item("YouTube", "2026-11-05", views=1000, likes=50, comments=5, media="video"),
]  # fmt: skip
TAGS = {0: {"category": "Product promotion", "theme": "AI automation"},
        1: {"category": "Educational"}, 3: {"category": "Product promotion"},
        4: {"category": "Founder-led", "theme": "AI automation"},
        5: {"category": "Customer testimonial"}, 6: {"category": "Educational"}}  # fmt: skip
ACCOUNTS: dict[str, dict[str, Any]] = {
    "Instagram": {"url": "https://instagram.com/rival.app", "source": "site", "followers": 5400},
            "LinkedIn": {"url": "https://linkedin.com/company/rival", "source": "user"},
            "TikTok": {"url": "https://tiktok.com/@rival", "source": "import"}}  # fmt: skip


def test_social_facet_per_platform_never_mixing_platforms() -> None:
    got = social(ITEMS, TAGS, ACCOUNTS, NOW)
    assert got["accounts"]["value"]["TikTok"]["source"] == "import"
    act = got["activity"]["value"]
    assert "Blog" not in act  # only social channels
    ig = act["Instagram"]
    assert (ig["posts_90d"], ig["per_week"], ig["last_post"]) == (4, 0.3, "2026-11-10")
    assert ig["media"] == [["reel", 2], ["image", 1], ["carousel", 1]]
    assert ig["hashtags"] == [["#launch", 2]]
    assert ig["ctas"] == [["Book a demo", 1]]
    assert act["LinkedIn"]["undated"] == 1
    assert act["TikTok"] == {"posts_90d": 0, "note": "linked; no post collected"}
    eng = got["engagement"]["value"]
    assert eng["Instagram"]["median"] == 85  # 1, 42, 128, 950
    assert eng["Instagram"]["metrics"] == ["comments", "likes"]
    assert eng["YouTube"]["metrics"] == ["comments", "likes", "views"]
    assert "LinkedIn" not in eng
    top = got["top_posts"]["value"]
    assert [p["engagement"] for p in top["Instagram"]] == [950, 128, 42]
    assert top["YouTube"][0]["views"] == 1000
    mix = got["categories"]["value"]
    assert mix[0] == ["Product promotion", 2]
    assert ["Educational", 1] in mix  # the blog post is not counted
    gone = got["unavailable"]["value"]
    assert all(m in " ".join(gone) for m in ("reach", "impressions", "saves", "demographics"))
    assert any(g.startswith("LinkedIn:") for g in gone)  # snippets carry no metrics
    assert all(any(g.startswith(m) for g in gone) for m in PRIVATE_METRICS)


def test_social_without_posts_or_accounts_is_unavailable_but_says_what_is_private() -> None:
    got = social([], {}, {}, NOW)
    assert got["accounts"]["status"] == "unavailable"
    assert got["activity"]["status"] == "unavailable"
    assert got["unavailable"]["status"] == "found"


def test_social_changes_against_the_previous_facet() -> None:
    before = {"social": social(ITEMS[1:2] + ITEMS[4:5], {0: {"category": "Educational"}},
                               {"Instagram": ACCOUNTS["Instagram"],
                                "X": {"url": "https://x.com/r", "source": "site"}}, NOW)}
    now = {"social": social(ITEMS, TAGS, ACCOUNTS, NOW)}
    got = social_changes(before, now, "2026-10-19")["value"]
    assert got["accounts_added"] == ["LinkedIn", "TikTok"]
    assert got["accounts_dropped"] == ["X"]
    assert {"platform": "Instagram", "before": 0.1, "now": 0.3} in got["frequency"]
    shifted = {c["category"]: c for c in got["categories"]}
    assert shifted["Product promotion"]["now"] > shifted["Product promotion"]["before"]
    assert got["engagement"][0]["platform"] == "Instagram"
    first = social_changes(None, now, None)
    assert first["status"] == "unavailable"
    unread = social_changes({"marketing": {}}, now, "2026-10-19")
    assert unread["status"] == "unavailable" and "social" in unread["note"]


# -- operator import -----------------------------------------------------------------


def _file(domain: str, *posts: dict[str, Any], captured: str = "2026-11-18T10:00:00Z",
          profiles: dict[str, str] | None = None) -> bytes:  # fmt: skip
    return json.dumps({"captured_at": captured, "competitors": [{
        "domain": domain, "profiles": profiles or {}, "posts": list(posts)}]}).encode()


def _post(url: str, **kw: Any) -> dict[str, Any]:
    return {"platform": "LinkedIn", "url": url, "published": "2026-11-10",
            "caption": "Book a demo #ai", "media": "image", **kw}  # fmt: skip


@pytest.mark.parametrize("bad", [
    {"platform": "Myspace"},
    {"url": "https://evil.example/posts/x"},  # not that platform's site
    {"likes": -1},
    {"extra": 1},
])  # fmt: skip
def test_import_refuses_what_is_not_exact(engine: Engine, bad: dict[str, Any]) -> None:
    domain = f"r{uuid.uuid4().hex[:8]}.com"
    data = _file(domain, {**_post("https://www.linkedin.com/posts/r_1"), **bad})
    with pytest.raises(PostImportError):
        import_posts(engine, data, operator="Asha")
    assert load_captures(engine, [domain]) == {}


def test_import_refuses_a_profile_of_another_platform(engine: Engine) -> None:
    data = _file("rival.com", profiles={"Instagram": "https://x.com/rival"})
    with pytest.raises(PostImportError):
        import_posts(engine, data, operator="Asha")


def test_import_stores_latest_metrics_per_post(engine: Engine) -> None:
    domain = f"r{uuid.uuid4().hex[:8]}.com"
    url = f"https://www.linkedin.com/posts/{domain[:9]}_1"
    first = _file(domain, _post(url, likes=10, comments=1),
                  profiles={"LinkedIn": f"https://www.linkedin.com/company/{domain[:9]}"})
    got = import_posts(engine, first, operator="Asha")
    assert got["posts"] == 1 and got["added"] == 1
    assert import_posts(engine, first, operator="Asha")["added"] == 0  # same file, same import
    later = _file(domain, _post(url, likes=25, comments=4, source_tool="Brandwatch"),
                  captured="2026-11-19T10:00:00Z")
    import_posts(engine, later, operator="Ravi")
    cap = load_captures(engine, [domain.upper()])[domain]
    assert cap["profiles"] == {"LinkedIn": f"https://www.linkedin.com/company/{domain[:9]}"}
    (post,) = cap["posts"]
    assert (post["likes"], post["comments"], post["channel"]) == (25, 4, "LinkedIn")
    assert (post["hashtags"], post["cta"]) == (["#ai"], ["Book a demo"])
    assert "Brandwatch" in post["metrics_source"] and "Ravi" in post["metrics_source"]


def test_analysis_reads_instagram_through_the_api_after_imports() -> None:
    from dataclasses import replace

    from gtm_crawler.analysis import _social_posts
    from gtm_crawler.config import Settings
    from gtm_crawler.marketing import Web
    from gtm_crawler.pack import cite, fact

    from .helpers import IDENTITY

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "graph.facebook.com"
        return httpx.Response(200, json=DISCOVERY)

    site = "https://www.instagram.com/rival.app/"
    pack = {"channels": {"profiles": fact({"Instagram": site}, [cite("https://r.com/", site)]),
                         "platforms": fact(["Instagram"], []), "posts": {}}}  # fmt: skip
    imported = {"channel": "Instagram", "url": "https://www.instagram.com/reel/AAA",
                "title": None, "published": "2026-11-10", "text": "imported", "likes": 1}
    settings = replace(Settings(), identity=IDENTITY, instagram=IG)
    transport = httpx.MockTransport(handler)

    async def run() -> None:
        web = Web.open(settings, transport)
        try:
            await _social_posts(pack, [], {"name": "Rival"}, {"posts": [imported]},
                                {"X": "https://x.com/rival"}, web, None, settings, NOW,
                                transport)  # fmt: skip
        finally:
            await web.aclose()

    asyncio.run(run())
    ch = pack["channels"]
    assert ch["accounts"]["value"]["Instagram"] == {"url": site, "source": "site",
                                                    "followers": 5400}  # fmt: skip
    assert ch["platforms"]["value"] == ["Instagram", "X"]
    assert ch["profiles"]["citations"][0] == cite("https://r.com/", site)  # the site's page
    texts = [p["text"] for p in ch["posts"]["value"] if p["channel"] == "Instagram"]
    assert texts == ["imported", "Three tips for outbound"]  # the import wins on the reel
    assert "Instagram: Instagram Business Discovery" in ch["posts"]["note"]


def test_import_posts_cli(capsys: pytest.CaptureFixture[str], tmp_path: Any,
                          monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    from gtm_crawler.market import runner

    with pytest.raises(SystemExit) as exc:
        runner.main(["--import-posts", "posts.json"])
    assert exc.value.code == 2 and "--operator" in capsys.readouterr().err
    bad = tmp_path / "posts.json"
    bad.write_text('{"competitors": []}', encoding="utf-8")
    monkeypatch.setattr(runner, "make_engine", lambda _db: None)
    assert runner.main(["--import-posts", str(bad), "--operator", "Asha"]) == 2
    assert "invalid import file" in capsys.readouterr().err


# -- profiles the user gives ---------------------------------------------------------


def test_the_user_gives_a_competitors_profiles(engine: Engine) -> None:
    from gtm_crawler.db.store import ensure_organization
    from gtm_crawler.discovery import ReviewRequest, reviews, save_review, user_profiles

    with engine.begin() as conn:
        org = ensure_organization(conn, f"you{uuid.uuid4().hex[:8]}.com")
    save_review(engine, org, ReviewRequest.model_validate({"items": [
        {"domain": "https://www.Rival.com/", "action": "profiles",
         "profiles": {"Instagram": "https://www.instagram.com/rival.app/"}}]}))  # fmt: skip
    save_review(engine, org, ReviewRequest.model_validate({"items": [
        {"domain": "rival.com", "action": "profiles",
         "profiles": {"Instagram": "https://instagram.com/rival_new",
                      "X": "https://x.com/rival"}}]}))  # fmt: skip
    assert user_profiles(engine, org) == {"rival.com": {
        "Instagram": "https://instagram.com/rival_new", "X": "https://x.com/rival"}}
    assert reviews(engine, org) == {}  # not a review of the competitor list
    for bad in ({"Instagram": "https://x.com/rival"}, {}):
        with pytest.raises(ValueError):
            save_review(engine, org, ReviewRequest.model_validate({"items": [
                {"domain": "rival.com", "action": "profiles", "profiles": bad}]}))
