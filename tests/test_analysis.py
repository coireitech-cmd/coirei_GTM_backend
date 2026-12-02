"""Competitor analysis (analysis.py): the analysis job, its settings and storage."""

import asyncio
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from gtm_crawler import analysis, battlecard, compare, discovery, profile
from gtm_crawler.analysis import (
    CLASS_ORDER,
    ads_fact,
    business_facets,
    choose_rivals,
    unread_pack,
)
from gtm_crawler.config import (
    AnalysisSettings,
    ConfigError,
    LlmSettings,
    SearchSettings,
    Secret,
    Settings,
    UrlSettings,
)
from gtm_crawler.crawl import crawl
from gtm_crawler.db.models import CompetitorPack, Crawl, CrawlJob, CrawlUrl, Organization, Url
from gtm_crawler.extract import llm
from gtm_crawler.extract.llm import PageReader
from gtm_crawler.jobs import JobStore
from gtm_crawler.worker import run_worker

from . import test_discovery as disc
from .test_crawl import FakeSite, html, settings_for
from .test_onboarding_api import crawled


def test_analysis_settings_defaults() -> None:
    a = AnalysisSettings()
    assert (a.max_full, a.reuse_days, a.max_search_pages, a.max_reference_pages) == (5, 14, 6, 6)
    with pytest.raises(ValueError):
        AnalysisSettings(max_full=0)


@pytest.mark.db
def test_sitemap_lastmod_is_stored(engine: Engine, tmp_path: Path) -> None:
    site = f"https://lastmod-{uuid.uuid4().hex[:8]}.example"
    routes = {
        f"{site}/robots.txt": (
            "text/plain",
            f"User-agent: *\nSitemap: {site}/sitemap.xml\n".encode(),
        ),
        f"{site}/sitemap.xml": (
            "application/xml",
            (
                f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f"<url><loc>{site}/blog/a</loc><lastmod>2026-10-01</lastmod></url></urlset>"
            ).encode(),
        ),  # fmt: skip
        f"{site}/": ("text/html", html("Home", "<p>Home page.</p>")),
        f"{site}/blog/a": ("text/html", html("A", "<p>A post.</p>")),
    }
    summary = asyncio.run(crawl(f"{site}/", settings_for(tmp_path), engine,
                                transport=httpx.MockTransport(FakeSite(routes))))  # fmt: skip
    with engine.connect() as conn:
        lastmod = conn.execute(
            select(CrawlUrl.lastmod).join(Url, Url.id == CrawlUrl.url_id)
            .where(CrawlUrl.crawl_id == summary.crawl_id, Url.url == f"{site}/blog/a")
        ).scalar_one()  # fmt: skip
    assert lastmod == datetime(2026, 10, 1, tzinfo=UTC)


# -- choosing the competitors and reading their profiles -----------------------------


def rival(domain: str, cls: str, score: float | None, review: str) -> dict[str, Any]:
    return {"name": domain.split(".")[0].title(), "domain": domain, "class": cls,
            "score": score, "review": review, "profile": {}}  # fmt: skip


def test_choose_rivals_orders_by_class_then_score_and_keeps_only_approved() -> None:
    items = [rival("d1.example", "direct", 0.5, "approved"),
             rival("i1.example", "indirect", 0.9, "approved"),
             rival("d2.example", "direct", 0.8, "suggested"),
             rival("s1.example", "substitute", None, "user_added"),
             rival("e1.example", "emerging", 0.7, "rejected")]  # fmt: skip
    view = {"competitors": {c: [i for i in items if i["class"] == c] for c in CLASS_ORDER}}
    full, light = choose_rivals(view, max_full=2)
    assert [r["domain"] for r in full] == ["d1.example", "i1.example"]
    assert [r["domain"] for r in light] == ["s1.example"]


def cited(value: Any) -> dict[str, Any]:
    return {"value": value, "citations": [{"url": "https://x.example/", "quote": str(value)}]}


def test_business_facets_marks_missing_and_private_pricing_unavailable() -> None:
    facets = business_facets({"company": {"founded_year": cited(2019)},
                              "catalogue": {"offerings": [{"name": cited("X CRM")}]}})  # fmt: skip
    assert facets["business"]["founded_year"]["status"] == "found"
    assert facets["business"]["founded_year"]["value"] == 2019
    assert facets["business"]["offerings"]["value"] == ["X CRM"]
    assert facets["positioning"]["tagline"]["status"] == "unavailable"
    assert facets["pricing"]["private_pricing"]["status"] == "unavailable"
    none = business_facets(None)
    every = [f for facet in none.values() for f in facet.values()]
    assert every and all(f["status"] == "unavailable" for f in every)
    private = none["pricing"]["private_pricing"]["note"]
    assert {f["note"] for f in every} - {private} == {"no model configured"}


def test_offerings_are_the_catalogue_as_onboarding_folds_it() -> None:
    # The model headed a one-product platform with one of its modules.
    clay = {"company": {"name": cited("Clay")},
            "catalogue": {"sold_as": "one_product",
                          "offerings": [{"name": cited("Activation Ads")}]}}  # fmt: skip
    assert business_facets(clay)["business"]["offerings"]["value"] == ["Clay"]
    # No offering named: what the catalogue's cited reasoning says it sells.
    freckle = {"catalogue": {"sold_as": "one_product", "reasoning": cited(
        "Freckle sells one product, its CLI platform for GTM workflows.")}}  # fmt: skip
    got = business_facets(freckle)["business"]["offerings"]
    assert got["value"] == ["Freckle sells one product, its CLI platform for GTM workflows."]
    assert got["status"] == "found" and got["citations"] and "no product named" in got["note"]


def test_product_facet_reads_every_offerings_features_and_pains() -> None:
    profile = {
        "value_proposition": {"problem": cited("manual research")},
        "catalogue": {"sold_as": "one_product",
                      "reasoning": cited("Clay sells one platform."),
                      "offerings": [
                          {"name": cited("Clay"), "key_features": [cited("waterfall enrichment")],
                           "use_cases": [cited("lead scoring")], "maturity": cited("available")},
                          {"name": cited("Sculptor"), "key_features": [cited("AI research agent")],
                           "problems_solved": [cited("stale CRM data")]}]},
        "brand": {"promise": cited("every lead, enriched")},
    }  # fmt: skip
    f = business_facets(profile)
    assert f["product"]["features"]["value"] == ["waterfall enrichment", "AI research agent"]
    assert f["product"]["use_cases"]["value"] == ["lead scoring"]
    assert f["product"]["benefits"]["status"] == "unavailable"
    assert f["positioning"]["pains"]["value"] == ["manual research", "stale CRM data"]
    assert f["positioning"]["promise"]["value"] == "every lead, enriched"
    sold = f["business"]["sold_as"]
    assert sold["value"] == "one_product" and sold["citations"]
    # Unread or unprofiled: the same keys, each unavailable.
    none = business_facets(None)
    assert set(none["product"]) == set(f["product"])
    assert (
        none["business"]["sold_as"]["status"]
        == none["positioning"]["pains"]["status"]
        == "unavailable"
    )


def test_an_unread_rival_has_every_section_unavailable() -> None:
    pack = unread_pack()
    for facet, key in (("business", "partnerships"), ("business", "distribution"),
                       ("pricing", "offers"), ("pricing", "terms"),
                       ("product", "recent_releases"), ("product", "features")):  # fmt: skip
        assert pack[facet][key]["status"] == "unavailable"


def test_an_inferred_value_proposition_is_marked_inferred() -> None:
    vp = {"basis": "inferred", "statement": cited("Faster deal tracking"),
          "for_whom": cited("small sales teams")}  # fmt: skip
    facets = business_facets({"value_proposition": vp, "brand": {"tagline": cited("Go")}})
    assert facets["positioning"]["value_proposition"]["status"] == "inferred"
    assert facets["positioning"]["for_whom"]["status"] == "inferred"
    assert facets["positioning"]["tagline"]["status"] == "found"


@pytest.mark.db
def test_a_document_upload_is_not_a_competitors_site_crawl(engine: Engine) -> None:
    domain = f"upload-{uuid.uuid4().hex[:8]}.example"
    with Session(engine) as session:
        org = Organization(name="Up", registrable_domain=domain)
        session.add(org)
        session.flush()
        done = datetime.now(UTC)
        session.add(Crawl(organization_id=org.id, seed_url="upload://deck.pdf",
                          status="completed", config={}, finished_at=done))  # fmt: skip
        session.commit()
    assert analysis.recent_crawl(engine, domain, 14) is None


@pytest.mark.db
def test_a_rival_that_could_not_be_read_is_never_the_baseline_for_changes(engine: Engine) -> None:
    jobs = JobStore(engine)
    site = f"https://prev-{uuid.uuid4().hex[:8]}.example/"
    ids = []
    for _ in range(4):  # one unfinished job per company: finish each before the next
        job, _created = jobs.create(site, UrlSettings())
        with engine.begin() as conn:
            conn.execute(update(CrawlJob).where(CrawlJob.id == job.id).values(status="failed"))
        ids.append(job.id)
    first, second, third, current = ids
    readable = business_facets(None, "x")
    for job_id, pack in ((first, unread_pack()), (second, readable), (third, unread_pack())):
        analysis.store_packs(engine, job_id, job.organization_id, [
            {"domain": "rival.example", "name": "Rival", "class": "direct", "tier": "full",
             "rival_organization_id": None, "pack": pack}])  # fmt: skip
    # The last two analyses: one read the rival, the latest could not. The read one is
    # the baseline; with only an unread one before, there is none (a first analysis).
    got = analysis.previous_packs(engine, job.organization_id, current)
    assert got["rival.example"][0] == readable and got["rival.example"][1]
    assert analysis.previous_packs(engine, job.organization_id, second) == {}


def test_ads_fact_cites_each_imported_ad_or_says_how_to_add_them() -> None:
    from gtm_crawler.market.ads import AdView

    ad = AdView("meta", "123", "999", "https://facebook.com/globex", "globex.example",
                [{"fields": {"headline": "Close deals faster", "cta": "Sign up",
                             "destination_url": "https://globex.example/lp"}}])  # fmt: skip
    got = ads_fact([ad])
    assert got["ads"]["value"] == [{"platform": "meta", "headline": "Close deals faster",
                                    "body": None, "cta": "Sign up",
                                    "landing_page": "https://globex.example/lp"}]  # fmt: skip
    assert got["ads"]["citations"] == [{"url": ad.url, "quote": "Close deals faster"}]
    none = ads_fact([])
    assert none["ads"]["status"] == "unavailable" and "--import-ads" in none["ads"]["note"]


# -- the job, end to end -------------------------------------------------------------


def model(request: httpx.Request) -> httpx.Response:
    """The discovery test's model, plus a main profile naming the company it reads."""
    body = json.loads(request.content)
    system, user = body["messages"][0]["content"], body["messages"][1]["content"]
    if "\n[e" not in f"\n{user}":  # a page reading (extract/llm.py): nothing to say
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})
    first = next(x for x in user.splitlines() if x.startswith("[e"))[1:].split("]")[0]
    if system == battlecard.POSITIONING_SYSTEM:
        return reply({"open_angles": [{"value": "CRM for sales teams", "evidence": [first]}]})
    if system == compare.THEMES_SYSTEM:
        return reply({"tags": [{"theme": "price", "claim": "CRM", "evidence": [first]}]})
    globex = next((x for x in user.splitlines() if x.startswith("[e") and "Globex" in x), None)
    if system == profile.BRAND_SYSTEM and globex:  # a tagline, for the theme matrix
        return reply({"tagline": {"value": "Globex", "evidence": [globex[1:].split("]")[0]]}})
    if system != profile.SYSTEM:
        return disc.model(request)
    line = next((x for x in user.splitlines() if x.startswith("[e") and "Globex" in x), None)
    answer = ({"company": {"name": {"value": "Globex", "evidence": [line[1:].split("]")[0]]}}}
              if line else {})  # fmt: skip
    return reply(answer)


def reply(answer: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})


def run(engine: Engine, settings: Settings, site: FakeSite, job: int, api: Any,
        search: Any = disc.exa) -> str:  # fmt: skip
    """Run workers until ``job`` is no longer queued; its status."""
    status = "QUEUED"
    for _ in range(5):
        asyncio.run(run_worker(settings, engine, once=True, transport=httpx.MockTransport(site),
                               search_transport=httpx.MockTransport(search)))  # fmt: skip
        status = str(api.get(f"/v1/crawls/{job}").json()["status"])
        if status != "QUEUED":
            break
    return status


def discovered(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
               name: str, max_full: int = 5) -> tuple[Any, int, Settings]:  # fmt: skip
    """A company whose discovery found Globex and Initech; the user approved both and
    added Vandelay (direct)."""
    base = settings_for(tmp_path)
    api, company = crawled(engine, base, name)
    settings = replace(
        base,
        llm=LlmSettings(base_url="http://localhost:11434/v1", model="qwen3:8b"),
        search=SearchSettings(api_key=Secret("k"), retry_backoff_seconds=0.001),
        analysis=AnalysisSettings(max_full=max_full),
    )

    def reader(s: Any, *_: Any) -> PageReader:
        return PageReader(s, httpx.MockTransport(model))

    monkeypatch.setattr(discovery, "PageReader", reader)
    monkeypatch.setattr(profile, "PageReader", reader)
    monkeypatch.setattr(llm, "PageReader", reader)  # page readings of the crawled sites
    job = api.post(f"/v1/companies/{company}/competitors/discover").json()["crawl_id"]
    assert run(engine, settings, FakeSite(disc.ROUTES), job, api) == "COMPLETED"
    review = api.put(f"/v1/companies/{company}/competitors", json={"items": [
        {"domain": "globex.example", "action": "approve"},
        {"domain": "initech.example", "action": "approve"},
        {"domain": "vandelay.example", "action": "add", "name": "Vandelay",
         "class": "direct"}]})  # fmt: skip
    assert review.status_code == 200, review.text
    return api, company, settings


def packs(engine: Engine, job: int) -> dict[str, CompetitorPack]:
    with Session(engine) as session:
        rows = session.execute(select(CompetitorPack).where(CompetitorPack.job_id == job))
        return {p.domain: p for p in rows.scalars()}


def seeds(engine: Engine, job: int) -> list[str]:
    with engine.connect() as conn:
        return list(conn.execute(select(Crawl.seed_url).where(Crawl.job_id == job)).scalars())


@pytest.mark.db
def test_analysis_job_crawls_approved_rivals_once_and_stores_packs(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api, company, settings = discovered(engine, tmp_path, monkeypatch, "ana-acme", max_full=2)
    given = api.put(f"/v1/companies/{company}/competitors", json={"items": [
        {"domain": "globex.example", "action": "profiles",
         "profiles": {"X": "https://x.com/globexhq"}}]})  # fmt: skip
    assert given.status_code == 200, given.text
    wrong = api.put(f"/v1/companies/{company}/competitors", json={"items": [
        {"domain": "globex.example", "action": "profiles",
         "profiles": {"X": "https://instagram.com/globexhq"}}]})  # fmt: skip
    assert wrong.status_code == 422
    queued = api.post(f"/v1/companies/{company}/competitors/analyse")
    assert queued.status_code == 202, queued.text
    assert queued.json()["kind"] == "analysis"
    job = queued.json()["crawl_id"]
    # Vandelay's site refuses every request.
    site = FakeSite({**disc.ROUTES, "https://vandelay.example/": 403})
    assert run(engine, settings, site, job, api) == "COMPLETED"

    got = packs(engine, job)
    assert {d: p.tier for d, p in got.items()} == {
        "globex.example": "full", "vandelay.example": "full", "initech.example": "light"
    }  # fmt: skip
    globex = got["globex.example"]
    assert globex.rival_organization_id is not None
    assert globex.pack["business"]["name"]["status"] == "found"
    assert globex.pack["business"]["name"]["value"] == "Globex"
    assert globex.pack["pricing"]["private_pricing"]["status"] == "unavailable"
    kinds = globex.pack["funnel"]["page_kinds"]["value"]
    assert kinds["pricing"] == ["https://globex.example/pricing"]
    assert globex.pack["trust"]["certifications"]["status"] == "unavailable"
    assert globex.pack["content"]["traffic"]["status"] == "unavailable"
    # No feed, no social profile, no YouTube key: no post, each source saying why.
    posts = globex.pack["channels"]["posts"]
    assert posts["status"] == "unavailable" and "blog: its pages announce no RSS" in posts["note"]
    # The profile the user gave is its X account (its site links none).
    assert globex.pack["channels"]["profiles"]["value"] == {"X": "https://x.com/globexhq"}
    social = globex.pack["social"]
    assert social["accounts"]["value"]["X"]["source"] == "user"
    assert social["activity"]["value"]["X"]["note"] == "linked; no post collected"
    assert social["unavailable"]["status"] == "found"
    assert social["changes"]["status"] == "unavailable"  # first analysis
    assert globex.pack["marketing"]["changes"]["status"] == "unavailable"  # first analysis
    assert globex.pack["marketing"]["campaigns"]["status"] == "unavailable"
    # The fake search has no snippets: no rating is found, and none is made up.
    assert globex.pack["reputation"]["ratings"]["status"] == "unavailable"
    assert globex.pack["reputation"]["review_text"]["status"] == "unavailable"
    assert globex.pack["ads"]["ads"]["status"] == "unavailable"  # none imported
    unread = [(k, f) for facet in got["vandelay.example"].pack.values() for k, f in facet.items()]
    assert unread and all(f["status"] == "unavailable" for _, f in unread)
    assert all(f["note"] == "its site could not be read" for k, f in unread
               if k != "private_pricing")  # fmt: skip
    # Every section a read competitor has, so a client never meets a missing one.
    assert set(got["vandelay.example"].pack) == set(globex.pack)
    assert "battlecard" not in globex.pack  # no sales battlecards (user, 2026-11-16)
    assert got["initech.example"].pack["business"]["offerings"]["value"] == ["CRM"]
    # Only the chosen competitors' sites were crawled: none of their own competitors.
    assert set(seeds(engine, job)) == {"https://globex.example/", "https://vandelay.example/"}

    # The views: the grid, the positioning map and theme matrix, each competitor.
    view = api.get(f"/v1/companies/{company}/competitors/analysis")
    assert view.status_code == 200, view.text
    body = view.json()
    assert body["grid"]["columns"][0] == "you"
    assert set(body["grid"]["columns"][1:]) == set(got)
    assert body["grid"]["rows"]["offering"]["initech.example"] == "CRM"
    assert body["positioning_map"]["status"] == "ready"
    assert body["themes"]["status"] == "ready" and body["themes"]["themes"]
    assert all("battlecard" not in r for r in body["rivals"])
    for name in ("pricing_table", "messaging_table", "marketing_table"):
        assert body[name]["columns"] == body["grid"]["columns"]
    # No account connected (nor connections configured): the "you" column says why.
    you_social = body["you_social"]
    assert you_social["private"]["status"] == "unavailable"
    assert you_social["accounts"]["status"] == "unavailable"
    # Buyer searches are about the competitors read: "<rival> alternatives" and more.
    asked = [q["query"] for q in body["share_of_search"]["value"]["queries"]]
    assert "Globex alternatives" in asked
    private = body["pricing_table"]["rows"]["private_pricing"]
    assert all(c["status"] == "unavailable" for c in private.values())
    one = api.get(f"/v1/companies/{company}/competitors/analysis/globex.example")
    assert one.status_code == 200
    assert one.json()["pack"]["funnel"]["page_kinds"]["status"] == "found"
    assert "battlecard" not in one.json()
    nobody = api.get(f"/v1/companies/{company}/competitors/analysis/nobody.example")
    assert nobody.status_code == 404
    # The completed analysis queued the company's voice of customer (the strategy chain);
    # cancelled here, so a second analysis can run.
    chained = api.post(f"/v1/companies/{company}/competitors/analyse").json()
    assert chained["kind"] == "voc" and chained["status"] == "QUEUED"
    api.post(f"/v1/crawls/{chained['crawl_id']}/cancel")
    # A second analysis compares each competitor with the first one's pack.
    again = api.post(f"/v1/companies/{company}/competitors/analyse").json()["crawl_id"]
    assert run(engine, settings, site, again, api) == "COMPLETED"
    since = packs(engine, again)["globex.example"].pack["marketing"]["changes"]
    assert since["status"] == "inferred" and "compared with the analysis of" in since["note"]
    social_since = packs(engine, again)["globex.example"].pack["social"]["changes"]
    assert social_since["status"] == "inferred" and "nothing changed" in social_since["note"]
    # Its chained voice of customer is not run here: cancelled, so no later test's worker
    # claims it.
    follow = api.post(f"/v1/companies/{company}/competitors/analyse").json()
    assert follow["kind"] == "voc"
    api.post(f"/v1/crawls/{follow['crawl_id']}/cancel")


@pytest.mark.db
def test_analysis_without_a_model_still_builds_the_grid(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api, company, settings = discovered(engine, tmp_path, monkeypatch, "ana-nomodel")
    job = api.post(f"/v1/companies/{company}/competitors/analyse").json()["crawl_id"]
    plain = replace(settings, llm=LlmSettings())
    assert run(engine, plain, FakeSite(disc.ROUTES), job, api) == "COMPLETED"
    body = api.get(f"/v1/companies/{company}/competitors/analysis").json()
    assert body["grid"]["columns"][0] == "you"
    assert body["positioning_map"] == {"status": "disabled", "reason": "no llm.model"}
    assert body["themes"] == {"status": "disabled", "reason": "no llm.model"}
    pack = packs(engine, job)["globex.example"].pack
    assert pack["business"]["name"]["note"] == "no model configured"
    assert pack["funnel"]["page_kinds"]["status"] == "found"  # rules need no model


@pytest.mark.db
def test_analysis_resumes_without_a_second_crawl(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api, company, settings = discovered(engine, tmp_path, monkeypatch, "ana-pause")
    real = analysis.crawl
    paused: list[str] = []

    async def pausing(seed: str, *args: Any, **kwargs: Any) -> Any:
        if not paused:  # the first competitor's crawl is paused as it starts
            paused.append(seed)
            kwargs["stop"].set()
        return await real(seed, *args, **kwargs)

    monkeypatch.setattr(analysis, "crawl", pausing)
    # Other tests crawled these sites today: crawl them again, so one can be paused.
    monkeypatch.setattr(analysis, "recent_crawl", lambda *_: None)
    job = api.post(f"/v1/companies/{company}/competitors/analyse").json()["crawl_id"]
    assert run(engine, settings, FakeSite(disc.ROUTES), job, api) == "PAUSED"
    assert api.post(f"/v1/crawls/{job}/resume").status_code == 202
    assert run(engine, settings, FakeSite(disc.ROUTES), job, api) == "COMPLETED"
    crawled_seeds = seeds(engine, job)
    assert len(crawled_seeds) == len(set(crawled_seeds))  # one crawl per competitor
    assert set(packs(engine, job)) == {"globex.example", "initech.example", "vandelay.example"}


@pytest.mark.db
def test_one_competitors_crawl_failing_leaves_the_others(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api, company, settings = discovered(engine, tmp_path, monkeypatch, "ana-raise")
    real = analysis.crawl

    async def raising(seed: str, *args: Any, **kwargs: Any) -> Any:
        if "vandelay" in seed:  # e.g. a paused crawl whose settings changed since
            raise ConfigError("cannot resume: settings changed")
        return await real(seed, *args, **kwargs)

    monkeypatch.setattr(analysis, "crawl", raising)
    monkeypatch.setattr(analysis, "recent_crawl", lambda *_: None)
    job = api.post(f"/v1/companies/{company}/competitors/analyse").json()["crawl_id"]
    assert run(engine, settings, FakeSite(disc.ROUTES), job, api) == "COMPLETED"
    got = packs(engine, job)
    assert got["vandelay.example"].pack["business"]["name"]["note"] == "its site could not be read"
    assert got["globex.example"].pack["funnel"]["page_kinds"]["status"] == "found"


@pytest.mark.db
def test_analyse_needs_an_approved_rival(engine: Engine, tmp_path: Path) -> None:
    api, company = crawled(engine, settings_for(tmp_path), "ana-none")
    refused = api.post(f"/v1/companies/{company}/competitors/analyse")
    assert refused.status_code == 409
    assert "approve at least one competitor" in refused.json()["detail"]
    with engine.connect() as conn:
        mine = select(CrawlJob.kind).where(CrawlJob.organization_id == company)
        kinds = set(conn.execute(mine).scalars())
    assert "analysis" not in kinds
