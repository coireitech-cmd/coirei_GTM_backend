"""Voice of Customer items (voice.py): storage, settings, import, collection."""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, insert, update
from sqlalchemy.exc import IntegrityError

from gtm_crawler import voice
from gtm_crawler.config import Secret, Settings, VocSettings, YoutubeSettings, load_settings
from gtm_crawler.db.models import CrawlJob, Organization, VoiceItem
from gtm_crawler.market.models import RetrievalStatus
from gtm_crawler.parse import ParsedPage
from gtm_crawler.parse.dom import TextBlock
from gtm_crawler.reputation import REVIEW_SOURCES
from gtm_crawler.search import PageContents, SearchError, SearchResult
from gtm_crawler.voice import (
    FORUMS,
    ReviewImportError,
    app_id,
    app_store_items,
    city_of,
    customer_text,
    import_reviews,
    load_items,
    names_it,
    passages,
    places_items,
    prune_items,
    queries,
    search_items,
    store_items,
    text_hash,
    youtube_items,
)


def item(domain: str, text: str, origin: str = "search", source: str = "g2.com",
         snippet: bool = False) -> dict[str, Any]:  # fmt: skip
    return {"party_domain": domain, "source": source, "origin": origin,
            "url": f"https://www.{source}/products/x/reviews", "posted_at": None,
            "rating": None, "scale": None, "text": text, "snippet": snippet}  # fmt: skip


def unique_domain(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}.example"


def company(engine: Engine) -> int:
    """A new company (the one an import is made for)."""
    with engine.begin() as conn:
        return int(conn.execute(insert(Organization).values(
            registrable_domain=unique_domain("owner")).returning(Organization.id)).scalar_one())


def test_voc_settings_defaults() -> None:
    v = VocSettings()
    assert (v.max_pages, v.max_items_per_party, v.max_tagged, v.min_items) == (6, 200, 120, 10)
    assert (v.retention_days, v.short_retention_days) == (90, 30)
    assert not v.places_api_key
    with pytest.raises(ValueError):
        VocSettings(max_pages=0)


def test_example_config_loads_voc() -> None:
    s = load_settings(Path("config.example.toml"), environ={})
    assert s.voc.max_pages == 6


def test_places_key_comes_from_the_environment() -> None:
    s = load_settings(Path("config.example.toml"), environ={"GTM__VOC__PLACES_API_KEY": "pk"})
    assert s.voc.places_api_key == "pk" and repr(s.voc.places_api_key) == "Secret('***')"


@pytest.mark.db
def test_voc_job_kind_and_voice_item_unique(engine: Engine) -> None:
    domain = f"voc-{uuid.uuid4().hex[:8]}.example"
    with engine.begin() as conn:
        org = conn.execute(insert(Organization).values(registrable_domain=domain)
                           .returning(Organization.id)).scalar_one()  # fmt: skip
        conn.execute(insert(CrawlJob).values(organization_id=org, root_url=f"https://{domain}/",
                                             kind="voc", status="completed"))  # fmt: skip
    row = {"party_domain": domain, "source": "g2.com", "origin": "search",
           "text": "Support never answers.", "text_hash": "h1", "snippet": True}  # fmt: skip
    with engine.begin() as conn:
        conn.execute(insert(VoiceItem).values(**row))
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(insert(VoiceItem).values(**{**row, "origin": "fetch"}))
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(insert(VoiceItem).values(**{**row, "text_hash": "h2", "origin": "scrape"}))


# -- storing, importing and pruning reviews -------------------------------------------


def test_text_hash_ignores_case_and_spacing() -> None:
    assert text_hash("Great  tool\n") == text_hash("great tool")
    assert text_hash("great tool") != text_hash("great tools")


@pytest.mark.db
def test_store_items_dedupes_across_origins(engine: Engine) -> None:
    d = unique_domain("dup")
    a = item(d, "Support never answers.", origin="search", snippet=True)
    b = item(d, "support never  answers.", origin="fetch")
    assert store_items(engine, [a, b]) == 1
    assert store_items(engine, [a]) == 0
    [row] = load_items(engine, [d], 50)[d]
    assert row["text"] == "Support never answers." and row["snippet"] is True


@pytest.mark.db
def test_load_items_newest_first_and_capped(engine: Engine) -> None:
    d = unique_domain("cap")
    store_items(engine, [item(d, f"Review number {i} about the tool.") for i in range(3)])
    assert len(load_items(engine, [d], 2)[d]) == 2
    assert load_items(engine, [], 5) == {}


@pytest.mark.db
def test_import_reviews_csv_drops_authors_and_is_idempotent(engine: Engine) -> None:
    d = unique_domain("csv")
    url = "https://www.g2.com/products/acme/reviews"
    data = (f"domain,author,text,rating,scale,url,posted_at\n"
            f"{d},Jane Doe,Too pricey for a team,2,5,{url},2026-10-01\n").encode()  # fmt: skip
    org = company(engine)
    got = import_reviews(engine, data, "g2.csv", "ops", org)
    assert got["reviews"] == 1 and got["added"] == 1 and got["import_id"].startswith("imp_")
    assert import_reviews(engine, data, "g2.csv", "ops", org)["added"] == 0
    [row] = load_items(engine, [d], 10, org)[d]
    assert row["source"] == "g2.com" and row["origin"] == "import"
    assert (row["rating"], row["scale"]) == (2.0, 5.0) and row["posted_at"].year == 2026
    assert "Jane" not in json.dumps(row, default=str)


@pytest.mark.db
def test_import_reviews_json_defaults_the_source(engine: Engine) -> None:
    d = unique_domain("json")
    data = json.dumps({"reviews": [{"domain": f"https://{d}/pricing", "text": "Setup took weeks.",
                                    "reviewer": "Sam"}]}).encode()  # fmt: skip
    org = company(engine)
    assert import_reviews(engine, data, "export.json", "ops", org)["added"] == 1
    [row] = load_items(engine, [d], 10, org)[d]
    assert row["source"] == "import" and row["operator"] == "ops"


def test_import_reviews_rejects_bad_files_whole() -> None:
    engine: Any = None  # refused before any write
    d = unique_domain("bad")
    bad = json.dumps([{"domain": d, "text": "Fine."}, {"domain": d}]).encode()
    with pytest.raises(ReviewImportError):
        import_reviews(engine, bad, "x.json", "ops", 1)
    with pytest.raises(ReviewImportError):
        import_reviews(engine, b"[]", "x.json", " ", 1)
    with pytest.raises(ReviewImportError):
        import_reviews(engine, b"not json", "x.json", "ops", 1)


@pytest.mark.db
def test_imported_reviews_are_private_to_the_importing_company(engine: Engine) -> None:
    d = unique_domain("priv")
    mine, theirs = company(engine), company(engine)
    words = "Our renewal price doubled overnight without notice."
    data = json.dumps([{"domain": d, "text": words}]).encode()
    assert import_reviews(engine, data, "a.json", "ops", mine)["added"] == 1
    assert [r["text"] for r in load_items(engine, [d], 10, mine)[d]] == [words]
    assert load_items(engine, [d], 10, theirs) == {}  # a rival's report never quotes it
    assert load_items(engine, [d], 10) == {}
    # The same words found in public (a review site): everyone's from now on.
    assert store_items(engine, [item(d, words)]) == 0
    assert [r["text"] for r in load_items(engine, [d], 10, theirs)[d]] == [words]
    with pytest.raises(ReviewImportError, match="no company"):
        import_reviews(engine, data, "a.json", "ops", 10**9)


@pytest.mark.db
def test_prune_items_short_retention_for_api_sources(engine: Engine) -> None:
    d = unique_domain("prune")
    store_items(engine, [item(d, "Old but kept review text.", source="g2.com"),
                         item(d, "A forty day old comment.", origin="feed", source="youtube.com"),
                         item(d, "A very old review text.", source="g2.com")])  # fmt: skip
    now = datetime.now(UTC)
    with engine.begin() as conn:
        for text, days in (("Old but kept review text.", 40), ("A forty day old comment.", 40),
                           ("A very old review text.", 100)):  # fmt: skip
            conn.execute(update(VoiceItem)
                         .where(VoiceItem.party_domain == d, VoiceItem.text == text)
                         .values(retrieved_at=now - timedelta(days=days)))  # fmt: skip
    assert prune_items(engine, 90, 30) == 2
    assert [r["text"] for r in load_items(engine, [d], 10)[d]] == ["Old but kept review text."]


def test_import_reviews_cli(capsys: pytest.CaptureFixture[str], tmp_path: Path,
                            monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    from gtm_crawler.market import runner

    with pytest.raises(SystemExit) as exc:
        runner.main(["--import-reviews", "r.csv"])
    assert exc.value.code == 2 and "--operator" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc:
        runner.main(["--import-reviews", "r.csv", "--operator", "Asha"])
    assert exc.value.code == 2 and "--company" in capsys.readouterr().err
    bad = tmp_path / "r.json"
    bad.write_text('[{"domain": "a.example"}]', encoding="utf-8")
    monkeypatch.setattr(runner, "make_engine", lambda _db: None)
    assert runner.main(["--import-reviews", str(bad), "--operator", "Asha", "--company", "7"]) == 2
    assert "invalid import file" in capsys.readouterr().err


@pytest.mark.db
def test_gtm_crawl_prune_also_prunes_reviews(engine: Engine, tmp_path: Path) -> None:
    from gtm_crawler.cli import prune

    from .test_crawl import settings_for

    d = unique_domain("cliprune")
    store_items(engine, [item(d, "An old review about the tool.")])
    with engine.begin() as conn:
        conn.execute(update(VoiceItem).where(VoiceItem.party_domain == d)
                     .values(retrieved_at=datetime.now(UTC) - timedelta(days=91)))  # fmt: skip
    pruned = prune(engine, settings_for(tmp_path))
    assert pruned["voice_removed"] >= 1 and pruned["voice_tags_removed"] >= 0
    assert load_items(engine, [d], 10) == {}


# -- review snippets and review pages ------------------------------------------------

REVIEW = ("We moved our whole sales team over and support took four days to answer a "
          "billing question, which hurt during renewal.")  # fmt: skip


class FakeSearch:
    def __init__(self, results: list[SearchResult], pages: dict[str, PageContents] | None = None,
                 fail: bool = False) -> None:  # fmt: skip
        self.results, self.pages, self.fail = results, pages or {}, fail
        self.queries: list[tuple[str, tuple[str, ...]]] = []
        self.copies: list[str] = []

    async def search(self, query: str, n: int, include: tuple[str, ...] = (),
                     exclude: tuple[str, ...] = (), start_published: str | None = None,
                     family: str = "") -> tuple[str, list[SearchResult]]:  # fmt: skip
        if self.fail:
            raise SearchError("HTTP 402")
        self.queries.append((query, include))
        return "fake", self.results

    async def contents(self, url: str) -> PageContents | None:
        self.copies.append(url)
        return self.pages.get(url)


class FakeCollector:
    """Each url's outcome; a url in ``unchecked`` failed before robots.txt was read
    (nothing was fetched: no retrieved_at)."""

    def __init__(self, outcomes: dict[str, tuple[RetrievalStatus, ParsedPage | None]],
                 unchecked: tuple[str, ...] = ()) -> None:  # fmt: skip
        self.outcomes, self.unchecked, self.asked = outcomes, unchecked, []  # type: list[str]

    async def collect(self, url: str, discovered_by: str, **_: Any) -> Any:
        self.asked.append(url)
        status, page = self.outcomes.get(url, (RetrievalStatus.FAILED, None))
        fetched = None if url in self.unchecked else datetime.now(UTC)
        source = SimpleNamespace(status=status, retrieved_at=fetched)
        return SimpleNamespace(page=page, source=source)


def result(url: str, title: str, snippet: str | None = REVIEW) -> SearchResult:
    return SearchResult(url=url, title=title, published=None, snippet=snippet)


def page(url: str, *blocks: tuple[str, str | None]) -> ParsedPage:
    return ParsedPage(url=url, blocks=[TextBlock(f"/p[{i}]", "p", text, region)
                                       for i, (text, region) in enumerate(blocks)])  # fmt: skip


G2 = "https://www.g2.com/products/acme/reviews"
TRUSTPILOT = "https://www.trustpilot.com/review/acme.example"


def collect(search: Any, collector: Any) -> tuple[list[dict[str, Any]], list[str]]:
    return asyncio.run(search_items(search, collector, "Acme", "acme.example", VocSettings()))


def test_queries_cover_review_sites_and_forums() -> None:
    qs = queries("Acme")
    assert [q for q, _ in qs] == ['"Acme" reviews', '"Acme" complaints', '"Acme"']
    assert qs[0][1] == REVIEW_SOURCES and set(FORUMS) <= set(qs[1][1])
    assert qs[2][1] == FORUMS


def test_search_items_never_keep_the_partys_own_pages() -> None:
    search = FakeSearch(
        [
            result("https://acme.example/reviews", "Acme reviews"),
            result(G2, "Acme Reviews 2026"),
            result("https://www.g2.com/compare/acme-vs-globex", "Acme vs Globex"),
        ]
    )
    collector = FakeCollector({G2: (RetrievalStatus.BLOCKED, None)})
    items, _ = collect(search, collector)
    assert {i["url"] for i in items} == {G2}
    assert collector.asked == [G2]


def test_blocked_page_gives_snippet_only_and_says_why() -> None:
    search = FakeSearch([result(G2, "Acme Reviews 2026")])
    items, notes = collect(search, FakeCollector({G2: (RetrievalStatus.BLOCKED, None)}))
    [only] = items  # three queries found the same snippet: one item
    assert only["origin"] == "search" and only["snippet"] is True and only["source"] == "g2.com"
    assert only["party_domain"] == "acme.example" and only["text"] == REVIEW
    assert only["rating"] is None  # a page's overall rating is not this customer's
    assert search.copies == []  # never read around robots.txt
    assert any("www.g2.com: robots.txt forbids reading it; snippet only" in n for n in notes)


def test_fetched_page_gives_its_review_passages() -> None:
    other = "The reporting dashboards are clear and the mobile app saves me an hour a day."
    p = page(
        TRUSTPILOT,
        ("Log in Sign up for business", "nav"),
        ("Too short", None),
        (REVIEW, None),
        (other, None),
        (REVIEW, None),
    )
    items, _ = collect(
        FakeSearch([result(TRUSTPILOT, "Acme Reviews", None)]),
        FakeCollector({TRUSTPILOT: (RetrievalStatus.FETCHED, p)}),
    )
    assert [(i["origin"], i["text"]) for i in items] == [("fetch", REVIEW), ("fetch", other)]
    assert all(i["snippet"] is False and i["source"] == "trustpilot.com" for i in items)


def test_failed_fetch_reads_provider_copy() -> None:
    copy = PageContents(url=TRUSTPILOT, title="Acme", text=f"Menu\n\n{REVIEW}\n\nok")
    search = FakeSearch([result(TRUSTPILOT, "Acme Reviews", None)], {TRUSTPILOT: copy})
    items, _ = collect(search, FakeCollector({TRUSTPILOT: (RetrievalStatus.FAILED, None)}))
    assert search.copies == [TRUSTPILOT]
    assert [(i["origin"], i["text"]) for i in items] == [("fetch", REVIEW)]


def test_failure_before_robots_was_read_gives_the_snippet_only() -> None:
    copy = PageContents(url=TRUSTPILOT, title="Acme", text=REVIEW)
    search = FakeSearch([result(TRUSTPILOT, "Acme Reviews")], {TRUSTPILOT: copy})
    items, notes = collect(search, FakeCollector({}, unchecked=(TRUSTPILOT,)))
    assert search.copies == []  # robots.txt was never read: not "allowed"
    assert [i["origin"] for i in items] == ["search"]
    assert any("www.trustpilot.com: not read" in n for n in notes)


def test_a_snippet_inside_a_read_passage_is_one_review() -> None:
    full = "Support never answers. We waited 3 weeks for a reply and then cancelled."
    cut = "Support never answers. We waited 3 weeks…"
    p = page(TRUSTPILOT, (full, None))
    items, _ = collect(FakeSearch([result(TRUSTPILOT, "Acme Reviews", cut)]),
                       FakeCollector({TRUSTPILOT: (RetrievalStatus.FETCHED, p)}))  # fmt: skip
    assert [i["text"] for i in items] == [full]


def test_passages_drop_vendor_replies_and_reviewer_lines() -> None:
    reply = "Response from Acme: we are sorry to hear about support and have reached out."
    who = "Jane Smith, Senior Marketing Manager, Mid-Market (51-1000 emp.)"
    verified = "Verified User in Computer Software, Small-Business (50 or fewer emp.)"
    p = page(TRUSTPILOT, (REVIEW, None), (reply, None), (who, None), (verified, None))
    assert passages(p) == [REVIEW]
    copy = PageContents(url=TRUSTPILOT, title="Acme", text=f"{REVIEW}\n\n{reply}\n\n{who}")
    search = FakeSearch([result(TRUSTPILOT, "Acme Reviews", None)], {TRUSTPILOT: copy})
    items, _ = collect(search, FakeCollector({TRUSTPILOT: (RetrievalStatus.FAILED, None)}))
    assert [i["text"] for i in items] == [REVIEW]


def test_a_page_that_leads_to_the_partys_own_site_is_not_a_review() -> None:
    track = "https://ai.g2.com/event_tracking/external_clicks?label=acme"
    own = page("https://acme.example/features", ("Create a dashboard that combines up to 5 "
                                                  "boards in one view for your team.", None))
    items, notes = collect(FakeSearch([result(track, "Acme", None)]),
                           FakeCollector({track: (RetrievalStatus.FETCHED, own)}))  # fmt: skip
    assert items == []
    assert "ai.g2.com: leads to its own site (acme.example); not a review" in notes


def test_app_store_listings_give_their_link_not_reviews() -> None:
    apple = "https://apps.apple.com/us/app/acme-crm/id1107711722"
    play = "https://play.google.com/store/apps/details?id=com.acme"
    blurb = "This version brings some fresh new features and fixes some pesky bugs!"
    apps: list[str] = []
    collector = FakeCollector({})
    items, _ = asyncio.run(search_items(
        FakeSearch([result(apple, "Acme CRM on the App Store", blurb),
                    result(play, "Acme - Apps on Google Play", blurb)]),
        collector, "Acme", "acme.example", VocSettings(), apps))  # fmt: skip
    assert items == [] and collector.asked == []  # the developer's text, not a customer's
    assert apps == [apple, play] and app_id(apps) == "1107711722"


def test_a_review_page_naming_another_companys_domain_is_not_about_it() -> None:
    # The title names Acme each time; the address names whose reviews they are.
    other = "https://www.trustpilot.com/review/acmeparts.uk"  # another company
    regional = "https://nz.trustpilot.com/review/acme.co.nz"  # Acme's own regional site
    longer = "https://www.trustpilot.com/review/acme-running.com"  # Acme under a longer name
    unrelated = "https://www.trustpilot.com/review/xacmex.uk"
    urls = (other, regional, longer, unrelated)
    items, _ = collect(FakeSearch([result(u, "Acme Reviews", f"{REVIEW} ({u})") for u in urls]),
                       FakeCollector({u: (RetrievalStatus.BLOCKED, None) for u in
                                      (other, regional, longer, unrelated)}))  # fmt: skip
    assert {i["url"] for i in items} == {regional, longer}


def test_an_aggregate_rating_line_is_not_a_customer() -> None:
    assert not customer_text("Acme has been rated 4.1 stars by 11 verified reviews on G2.")
    assert not customer_text("Rated 4.5 out of 5 based on 320 reviews")
    assert customer_text("I rated it 2 stars because support never answered our tickets.")


def test_review_site_summaries_and_repeated_notes_are_dropped() -> None:
    summary = "Consumers find customer service to be appalling and frustratingly slow."
    pages = [f"{G2}?page={i}" for i in range(3)]
    items, notes = collect(FakeSearch([result(u, "Acme Reviews", summary) for u in pages]),
                           FakeCollector({u: (RetrievalStatus.BLOCKED, None) for u in pages}))
    assert items == []  # the site's own summary of its reviews, not a customer
    assert notes.count("www.g2.com: robots.txt forbids reading it; snippet only") == 1


def test_search_items_cap_pages_and_items() -> None:
    urls = [f"https://www.trustpilot.com/review/acme.example?page={i}" for i in range(9)]
    collector = FakeCollector({})
    items, _ = asyncio.run(
        search_items(
            FakeSearch([result(u, "Acme Reviews", f"{REVIEW} {i}") for i, u in enumerate(urls)]),
            collector,
            "Acme",
            "acme.example",
            VocSettings(max_pages=2, max_items_per_party=3),
        )
    )
    assert len(collector.asked) == 2 and len(items) == 3


def test_search_items_without_search_or_on_error_say_why() -> None:
    items, notes = asyncio.run(search_items(None, FakeCollector({}), "Acme", "acme.example",
                                            VocSettings()))  # fmt: skip
    assert items == [] and notes == ["no search API key"]
    items, notes = collect(FakeSearch([], fail=True), FakeCollector({}))
    assert items == [] and notes and all(n.startswith("search failed:") for n in notes)


def test_passages_skip_boilerplate_short_and_duplicate_blocks() -> None:
    p = page(
        G2,
        ("Log in Sign up", "nav"),
        (REVIEW, "footer"),
        ("Twenty chars only..", None),
        (REVIEW, None),
        (REVIEW, None),
        ("x" * 2001, None),
    )
    assert passages(p) == [REVIEW]


def test_a_page_skipped_for_another_reason_is_not_blamed_on_robots() -> None:
    items, notes = collect(
        FakeSearch([result(G2, "Acme Reviews 2026")]),
        FakeCollector({G2: (RetrievalStatus.SKIPPED, None)}),
    )
    assert len(items) == 1 and items[0]["snippet"] is True
    assert notes == ["www.g2.com: not read (skipped); snippet only"]


# -- official feeds ------------------------------------------------------------------

APP_RSS = {"feed": {"entry": [
    {"im:name": {"label": "Acme"}},  # the app itself, not a review
    {"author": {"name": {"label": "Priya K"}}, "updated": {"label": "2026-11-02T08:00:00-07:00"},
     "im:rating": {"label": "2"}, "title": {"label": "Crashes"},
     "content": {"label": "The app crashes every time I open the invoices tab on my phone."}},
]}}  # fmt: skip


def mock(handler: Any) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def test_app_id_from_store_links() -> None:
    urls = ["https://www.g2.com/x", "https://apps.apple.com/in/app/acme-books/id1234567890"]
    assert app_id(urls) == "1234567890" and app_id(["https://acme.example/"]) is None


def test_app_store_items_reads_rss_without_authors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/rss/customerreviews/id=123/sortby=mostrecent/json"
        return httpx.Response(200, json=APP_RSS)

    items, note = asyncio.run(app_store_items("123", "acme.example", VocSettings(), mock(handler)))
    assert note is None
    [it] = items
    assert it["text"].startswith("The app crashes") and (it["rating"], it["scale"]) == (2.0, 5.0)
    assert it["source"] == "apps.apple.com" and it["origin"] == "feed"
    assert it["url"] == "https://apps.apple.com/app/id123" and it["posted_at"].day == 2
    assert "Priya" not in json.dumps(it, default=str)


def test_youtube_items_reads_comment_threads_with_key_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def videos(*_: Any) -> dict[str, Any]:
        return {"value": [{"url": "https://www.youtube.com/watch?v=vid1"}], "status": "found"}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-goog-api-key"] == "k" and "key" not in request.url.params
        assert request.url.path.endswith("/commentThreads")
        assert request.url.params["videoId"] == "vid1"
        comment = {
            "textDisplay": "Love the new automations, saved my team hours already.",
            "authorDisplayName": "Ravi",
            "publishedAt": "2026-11-01T10:00:00Z",
        }
        thread = {"id": "c1", "snippet": {"topLevelComment": {"snippet": comment}}}
        return httpx.Response(200, json={"items": [thread]})

    monkeypatch.setattr(voice, "youtube_videos", videos)
    settings = Settings(youtube=YoutubeSettings(api_key=Secret("k")))
    items, note = asyncio.run(youtube_items("https://www.youtube.com/@acme", "acme.example",
                                            settings, mock(handler)))  # fmt: skip
    assert note is None
    [it] = items
    assert it["url"] == "https://www.youtube.com/watch?v=vid1&lc=c1"
    assert it["source"] == "youtube.com" and "Ravi" not in json.dumps(it, default=str)


def test_youtube_items_say_why_without_uploads(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(*_: Any) -> dict[str, Any]:
        return {"value": None, "status": "unavailable", "note": "no YouTube API key"}

    monkeypatch.setattr(voice, "youtube_videos", none)
    assert asyncio.run(youtube_items("u", "acme.example", Settings(), None)) == (
        [],
        "no YouTube API key",
    )


def test_places_items_needs_key_and_never_keeps_author() -> None:
    assert asyncio.run(places_items("Tartine", "SF", "t.example", VocSettings(), None)) == (
        [],
        "no Places API key (GTM__VOC__PLACES_API_KEY)",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Goog-Api-Key"] == "pk"
        assert "places.reviews" in request.headers["X-Goog-FieldMask"]
        assert json.loads(request.content) == {"textQuery": "Tartine 600 Guerrero St"}
        return httpx.Response(200, json={"places": [{"googleMapsUri": "https://maps.google.com/?cid=9",
            "reviews": [{"rating": 5, "publishTime": "2026-10-20T09:00:00Z",
                         "text": {"text": "Best morning bun in the city, worth the queue."},
                         "authorAttribution": {"displayName": "Lee"}}]}]})  # fmt: skip

    cfg = VocSettings(places_api_key=Secret("pk"))
    items, note = asyncio.run(places_items("Tartine", "600 Guerrero St", "t.example", cfg,
                                           mock(handler)))  # fmt: skip
    assert note is None
    [it] = items
    assert it["source"] == "google.com" and it["rating"] == 5 and it["scale"] == 5
    assert it["url"] == "https://maps.google.com/?cid=9" and "Lee" not in json.dumps(
        it, default=str
    )


def test_feeds_say_why_on_http_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={})

    cfg = VocSettings(places_api_key=Secret("pk"))
    assert asyncio.run(app_store_items("1", "a.example", cfg, mock(refuse))) == (
        [],
        "the App Store feed answered 403",
    )
    assert asyncio.run(places_items("A", "B", "a.example", cfg, mock(refuse))) == (
        [],
        "the Places API answered 403",
    )

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    assert asyncio.run(app_store_items("1", "a.example", cfg, mock(broken))) == (
        [],
        "the App Store feed could not be read",
    )


def test_a_name_of_plain_words_needs_the_domain_or_the_city_on_a_forum() -> None:
    gaming = "https://www.reddit.com/r/gaming/comments/1/what_you_learn_through"
    assert not names_it(gaming, "I can't keep up what you learn through heroes",
                        "practice your aim", "Learn Through", "learnthrough.example", "Chennai")
    assert names_it("https://www.reddit.com/r/Chennai/comments/1/learn_through_tambaram",
                    "Learn Through in Tambaram, Chennai - worth it?", None, "Learn Through",
                    "learnthrough.example", "Chennai")  # fmt: skip
    assert names_it("https://www.quora.com/Is-learnthrough-example-good",
                    "Is learnthrough.example good?",
                    None, "Learn Through", "learnthrough.example", None)  # fmt: skip
    assert names_it("https://www.reddit.com/r/x/comments/1/a", "Thoughts on LearnThrough?", None,
                    "Learn Through", "learnthrough.example", None)  # fmt: skip
    # Without a city, the bare phrase is not enough.
    assert not names_it("https://www.reddit.com/r/x/comments/1/a", "Learn Through review", None,
                        "Learn Through", "learnthrough.example", None)  # fmt: skip
    # A one-word brand is its domain word, as before.
    assert names_it("https://www.reddit.com/r/x/comments/1/acme_is_slow", "Acme is slow", None,
                    "Acme", "acme.example", None)  # fmt: skip
    assert city_of("Chennai, Tamil Nadu, India") == "Chennai" and city_of(None) is None
    assert queries("Learn Through", "Chennai")[2][0] == '"Learn Through" Chennai'


def test_search_items_drop_forum_posts_that_only_share_the_phrase() -> None:
    gaming = "https://www.reddit.com/r/Guildwars2/comments/1q/all_you_learn_through"
    local = "https://www.reddit.com/r/Chennai/comments/2/learn_through_tambaram"
    search = FakeSearch([result(gaming, "all you learn through builds"),
                         result(local, "Learn Through Chennai review")])  # fmt: skip
    collector = FakeCollector({u: (RetrievalStatus.BLOCKED, None) for u in (gaming, local)})
    items, _ = asyncio.run(search_items(search, collector, "Learn Through", "learnthrough.example",
                                        VocSettings(), city="Chennai"))  # fmt: skip
    assert {i["url"] for i in items} == {local}
