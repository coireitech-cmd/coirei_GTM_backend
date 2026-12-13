"""The GTM strategy engine: the chain from analysis to voc to strategy, progress, facts,
signals, the four parts and their validation, the strategy job and its view."""

import asyncio
import json
import re
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, insert, select, update

from gtm_crawler import reasoning, strategy, voc, worker
from gtm_crawler.analysis import NO_MODEL
from gtm_crawler.config import LlmSettings
from gtm_crawler.db.models import CrawlJob, Organization
from gtm_crawler.domain import JobState
from gtm_crawler.extract.llm import PageReader
from gtm_crawler.jobs import JobStore
from gtm_crawler.pipeline import job_result
from gtm_crawler.progress import STEPS, next_action, steps_of
from gtm_crawler.strategy_facts import PARTS
from gtm_crawler.strategy_plays import FORMATS
from gtm_crawler.voice import store_items
from gtm_crawler.worker import chain, run_worker

from . import test_analysis as ana
from .test_crawl import FakeSite, settings_for
from .test_onboarding_api import crawled
from .test_voc import voc_model, voc_search

# -- the chain -------------------------------------------------------------------------


def done(jobs: JobStore, job_id: int, status: str = "completed") -> Any:
    with jobs.engine.begin() as conn:
        conn.execute(update(CrawlJob).where(CrawlJob.id == job_id).values(status=status))
    return jobs.get(job_id)


def kinds(engine: Engine, root: str) -> list[tuple[str, str]]:
    with engine.connect() as conn:
        org = conn.execute(select(CrawlJob.organization_id)
                           .where(CrawlJob.root_url == root).limit(1)).scalar()  # fmt: skip
        rows = conn.execute(select(CrawlJob.kind, CrawlJob.status)
                            .where(CrawlJob.organization_id == org)
                            .order_by(CrawlJob.id)).all()  # fmt: skip
    return [(r.kind, r.status) for r in rows]


def test_job_result_keeps_the_strategy() -> None:
    assert job_result({"strategy": {"parts": {}}, "competitors": []})["strategy"] == {"parts": {}}


@pytest.mark.db
def test_chain_queues_voc_after_analysis_and_strategy_after_voc(
    engine: Engine, tmp_path: Path
) -> None:
    settings = settings_for(tmp_path)
    jobs = JobStore(engine)
    analysis, _ = jobs.create("https://chain-a.example/", settings.urls, kind="analysis")
    voc = chain(jobs, settings, done(jobs, analysis.id))
    assert voc is not None and voc.kind == "voc" and voc.status == "queued"
    strategy = chain(jobs, settings, done(jobs, voc.id))
    assert strategy is not None and strategy.kind == "strategy"
    reasoning = chain(jobs, settings, done(jobs, strategy.id))
    assert reasoning is not None and reasoning.kind == "reasoning"
    assert chain(jobs, settings, done(jobs, reasoning.id)) is None
    crawl, _ = jobs.create("https://chain-a.example/", settings.urls)
    assert chain(jobs, settings, done(jobs, crawl.id)) is None
    assert [k for k, _ in kinds(engine, "https://chain-a.example/")] == [
        "analysis", "voc", "strategy", "reasoning", "crawl"]  # fmt: skip


@pytest.mark.db
def test_chain_does_not_queue_over_an_active_job(engine: Engine, tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    jobs = JobStore(engine)
    analysis, _ = jobs.create("https://chain-b.example/", settings.urls, kind="analysis")
    done(jobs, analysis.id)
    refresh, _ = jobs.create("https://chain-b.example/", settings.urls, kind="voc")
    assert chain(jobs, settings, jobs.get(analysis.id)) is None
    assert kinds(engine, "https://chain-b.example/") == [("analysis", "completed"),
                                                         ("voc", "queued")]  # fmt: skip
    done(jobs, refresh.id, "failed")


@pytest.mark.db
@pytest.mark.parametrize(("status", "chained"), [("completed", ["voc"]), ("failed", []),
                                                 ("cancelled", [])])  # fmt: skip
def test_the_worker_chains_completed_jobs_only(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str,
    chained: list[str],
) -> None:  # fmt: skip
    settings = settings_for(tmp_path)
    jobs = JobStore(engine)
    root = f"https://chain-{status}.example/"
    jobs.create(root, settings.urls, kind="analysis")

    async def ran(engine: Engine, settings: Any, job: Any, *, owner: str,
                  **_: Any) -> dict[str, Any]:  # fmt: skip
        if status == "completed":  # as every job kind does before it is finished
            JobStore(engine).set_stage(job.id, owner, JobState.FINALIZING)
        return {"job_status": str(JobState(status)), "stats": {}, "competitors": []}

    monkeypatch.setattr(worker, "run_job", ran)
    asyncio.run(run_worker(settings, engine, once=True))
    got = kinds(engine, root)
    assert got[0] == ("analysis", status)
    assert [k for k, _ in got[1:]] == chained
    for k, s in got[1:]:
        assert (k, s) == ("voc", "queued")
    with engine.begin() as conn:  # leave no queued job for the next test's worker
        conn.execute(update(CrawlJob).where(CrawlJob.status == "queued").values(status="failed"))


# -- progress --------------------------------------------------------------------------

NONE: dict[str, Any] = {"crawl": None, "discovery": None, "analysis": None, "voc": None,
                        "strategy": None, "reasoning": None}  # fmt: skip


def state(steps: list[dict[str, Any]], step: str) -> str:
    return str(next(s["state"] for s in steps if s["step"] == step))


def test_progress_gates_wait_for_the_user() -> None:
    s = steps_of({**NONE, "crawl": (1, "completed")}, approved=0)
    assert [x["step"] for x in s] == list(STEPS)
    assert [x["state"] for x in s][:3] == ["done", "waiting_user", "not_started"]
    assert next_action(s).startswith("confirm the business profile")
    s = steps_of({**NONE, "crawl": (1, "completed"), "discovery": (2, "completed")}, approved=2)
    assert state(s, "confirm_profile") == "done"
    assert state(s, "approve_competitors") == "waiting_user"
    assert next_action(s).startswith("approve competitors")
    # An analysis after the discovery, but every competitor since rejected: approve again.
    s = steps_of({**NONE, "crawl": (1, "completed"), "discovery": (2, "completed"),
                  "analysis": (3, "completed")}, approved=0)  # fmt: skip
    assert state(s, "approve_competitors") == "waiting_user"


def test_progress_running_failed_paused_and_done() -> None:
    base = {**NONE, "crawl": (1, "completed"), "discovery": (2, "completed")}
    s = steps_of({**base, "analysis": (3, "running")}, approved=1)
    assert state(s, "approve_competitors") == "done" and state(s, "analysis") == "running"
    assert next_action(s) == "wait: analysis is running"
    s = steps_of({**base, "analysis": (3, "completed"), "voc": (4, "failed")}, approved=1)
    assert state(s, "voc") == "failed" and next_action(s).startswith("start VoC")
    s = steps_of({**base, "analysis": (3, "paused")}, approved=1)
    assert state(s, "analysis") == "waiting_user"
    assert next_action(s) == "resume analysis (POST /v1/crawls/3/resume)"
    s = steps_of({**base, "analysis": (3, "failed")}, approved=1)
    assert next_action(s) == "analysis failed: start it again"
    s = steps_of({**NONE}, approved=0)
    assert state(s, "crawl") == "not_started"
    assert next_action(s) == "enter the company's URL (POST /v1/crawls)"
    s = steps_of({**base, "analysis": (3, "completed"), "voc": (4, "completed"),
                  "strategy": (5, "finalizing")}, approved=1)  # fmt: skip
    assert state(s, "strategy") == "running"
    s = steps_of({**base, "analysis": (3, "completed"), "voc": (4, "completed"),
                  "strategy": (5, "completed")}, approved=1)  # fmt: skip
    assert state(s, "reasoning") == "not_started"
    assert next_action(s) == "run the reasoning (POST /v1/companies/{id}/reasoning)"
    s = steps_of({**base, "analysis": (3, "completed"), "voc": (4, "completed"),
                  "strategy": (5, "completed"), "reasoning": (6, "completed")},
                 approved=1)  # fmt: skip
    assert {x["state"] for x in s} == {"done"} and next_action(s) is None


def test_progress_stale_voc_is_not_started() -> None:
    s = steps_of({"crawl": (1, "completed"), "discovery": (2, "completed"),
                  "analysis": (5, "completed"), "voc": (4, "completed"),
                  "strategy": (6, "completed")}, approved=1)  # fmt: skip
    assert state(s, "voc") == "not_started" and next_action(s).startswith("start VoC")
    # A strategy older than the latest voice of customer is regenerated.
    s = steps_of({"crawl": (1, "completed"), "discovery": (2, "completed"),
                  "analysis": (3, "completed"), "voc": (6, "completed"),
                  "strategy": (5, "completed")}, approved=1)  # fmt: skip
    assert state(s, "strategy") == "not_started"
    assert next_action(s).startswith("regenerate strategy")
    # No voc at all (it failed and was skipped): a strategy after the analysis stands.
    s = steps_of({"crawl": (1, "completed"), "discovery": (2, "completed"),
                  "analysis": (3, "completed"), "voc": None,
                  "strategy": (5, "completed")}, approved=1)  # fmt: skip
    assert state(s, "strategy") == "done" and state(s, "voc") == "not_started"


@pytest.mark.db
def test_progress_api(engine: Engine, tmp_path: Path) -> None:
    api, company = crawled(engine, settings_for(tmp_path), "progress-acme")
    body = api.get(f"/v1/companies/{company}/progress").json()
    assert body["company_id"] == company
    assert state(body["steps"], "crawl") == "done"
    assert state(body["steps"], "confirm_profile") == "waiting_user"
    assert f"/v1/companies/{company}/competitors/discover" in body["next_action"]
    assert api.get("/v1/companies/999999/progress").status_code == 404


# -- the strategy job and its view -------------------------------------------------------


def strategy_model(request: httpx.Request) -> httpx.Response:
    """Each strategy part answered with one item a list, citing every fact shown (the
    first is who the company is, which backs nothing alone); the plan's outline with one
    play picking the first who, pain and channel listed, and that play with its steps and
    a draft in its channel's format; the voc and analysis readings as their tests answer
    them."""
    body = json.loads(request.content)
    system, user = body["messages"][0]["content"], body["messages"][1]["content"]
    shown = re.findall(r"^\[(f\d+)\]", user, re.M)
    if "first_step is for this week" in system:
        fmt = re.search(r"on the channel \((\w+)\)", system)[1]  # type: ignore[index]
        text = ("Hi {first_name}, the CRM for {company}" if "{first_name}" in system
                else "The CRM for small sales teams")  # a public draft has no placeholder
        return ana.reply({"first_step": "Email the CRM pitch", "days_30": "Publish a guide",
                          "days_60": "Add a demo page", "days_90": "Run a webinar",
                          "facts": shown, "draft": dict.fromkeys(FORMATS[fmt], text)})  # fmt: skip
    if strategy.TASKS["plan"] in system:
        pick = {k: re.search(rf'^{k}: "([^"]+)"', user, re.M) for k in ("who", "pain", "channel")}
        return ana.reply({"offer": [{"text": "Lead with the CRM", "facts": shown}], "plays": [
            {"segment": pick["who"][1], "pain": pick["pain"] and pick["pain"][1],  # type: ignore[index]
             "channel": pick["channel"][1], "message": "Lead with the CRM",  # type: ignore[index]
             "kpi": "demo requests", "measure": "requests a week", "facts": shown}]})  # fmt: skip
    if not system.startswith(strategy.RULES):
        return voc_model(request)
    part = next(p for p in PARTS if strategy.TASKS[p] in system)
    assert shown
    return ana.reply({name: [{**{f: "Globex" for f in fields}, "text": "Lead with the CRM",
                              "facts": shown}]
                      for name, fields in strategy.SCHEMA[part].items()})  # fmt: skip


def latest_job(engine: Engine, company: int, kind: str) -> int:
    with engine.connect() as conn:
        return conn.execute(select(CrawlJob.id).where(
            CrawlJob.organization_id == company, CrawlJob.kind == kind
        ).order_by(CrawlJob.id.desc()).limit(1)).scalar_one()  # fmt: skip


def analysed(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
             name: str) -> tuple[Any, int, Any, FakeSite]:  # fmt: skip
    """A company whose competitor analysis completed (which queued its voc job), every
    model reading answered by ``strategy_model``."""
    api, company, settings = ana.discovered(engine, tmp_path, monkeypatch, name)

    def reader(s: Any, *_: Any) -> PageReader:
        return PageReader(s, httpx.MockTransport(strategy_model))

    monkeypatch.setattr(voc, "PageReader", reader)
    monkeypatch.setattr(strategy, "PageReader", reader)
    monkeypatch.setattr(reasoning, "PageReader", reader)
    site = FakeSite({**ana.disc.ROUTES, "https://www.g2.com/robots.txt":
                     ("text/plain", b"User-agent: *\nDisallow: /\n")})  # fmt: skip
    job = api.post(f"/v1/companies/{company}/competitors/analyse").json()["crawl_id"]
    assert ana.run(engine, settings, site, job, api) == "COMPLETED"
    return api, company, settings, site


@pytest.mark.db
def test_strategy_api_needs_a_completed_analysis(engine: Engine, tmp_path: Path) -> None:
    api, company = crawled(engine, settings_for(tmp_path), "strategy-none")
    refused = api.post(f"/v1/companies/{company}/strategy")
    assert refused.status_code == 409
    assert refused.json()["detail"] == "run the competitor analysis first"
    assert api.get(f"/v1/companies/{company}/strategy").json()["job"] is None
    assert api.get("/v1/companies/999999/strategy").status_code == 404


@pytest.mark.db
def test_analysis_chains_voc_then_strategy_end_to_end(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api, company, settings, site = analysed(engine, tmp_path, monkeypatch, "strategy-acme")
    # Who to sell to needs a target customer of the company's own, not just its name.
    assert api.put(f"/v1/companies/{company}/verification", json={"items": [
        {"section": "target_customers", "field": "target_segments", "status": "edited",
         "value": ["small sales teams"]}]}).status_code == 200  # fmt: skip
    voc_job = latest_job(engine, company, "voc")
    assert ana.run(engine, settings, site, voc_job, api, voc_search) == "COMPLETED"
    job = latest_job(engine, company, "strategy")
    assert ana.run(engine, settings, site, job, api, voc_search) == "COMPLETED"

    body = api.get(f"/v1/companies/{company}/strategy").json()
    assert body["strategy_by_job"] == job and body["job"]["status"] == "completed"
    assert body["inputs"]["voiced_by_job"] == voc_job and body["inputs"]["voice_note"] is None
    assert body["inputs"]["analysed_by_job"] is not None
    ids = [f["id"] for f in body["facts"]]
    assert ids == [f"f{i}" for i in range(1, len(ids) + 1)]
    assert not any("value" in f for f in body["facts"]) and all(f["key"] for f in body["facts"])
    rival = [f for f in body["facts"] if f["party"] == "globex.example" and f["status"] != "derived"
             and f["key"].split(".")[0] not in ("signal", "voice")]  # fmt: skip
    assert rival  # rivals' packs are read
    assert any("customers ·" in f["text"] for f in body["facts"])  # the voice is read
    assert set(body["parts"]) == set(PARTS)
    for p in PARTS:
        assert body["parts"][p]["status"] == "inferred", body["parts"][p]
        items = [i for name in strategy.SCHEMA[p] for i in body["parts"][p][name]]
        assert items and all(i["status"] == "inferred" and set(i["facts"]) <= set(ids)
                             for i in items)  # fmt: skip
    plays = body["parts"]["plan"]["plays"]
    assert plays[0]["rank"] == 1 and plays[0]["draft"]["format"] in FORMATS
    assert plays[0]["first_step"] == "Email the CRM pitch" and set(plays[0]["facts"]) <= set(ids)
    # The strategy queued its reasoning.
    why = latest_job(engine, company, "reasoning")
    assert ana.run(engine, settings, site, why, api, voc_search) == "COMPLETED"
    steps = api.get(f"/v1/companies/{company}/progress").json()["steps"]
    assert {s["step"]: s["state"] for s in steps} == dict.fromkeys(STEPS, "done")


@pytest.mark.db
def test_strategy_without_voc_says_so(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api, company, settings, site = analysed(engine, tmp_path, monkeypatch, "strategy-novoc")
    api.post(f"/v1/crawls/{latest_job(engine, company, 'voc')}/cancel")
    posted = api.post(f"/v1/companies/{company}/strategy")
    assert posted.status_code == 202 and posted.json()["kind"] == "strategy"
    assert ana.run(engine, settings, site, posted.json()["crawl_id"], api) == "COMPLETED"
    body = api.get(f"/v1/companies/{company}/strategy").json()
    assert body["inputs"]["voiced_by_job"] is None
    assert body["inputs"]["voice_note"] == ("no completed voice-of-customer job: buyer "
                                            "pains are not used")  # fmt: skip
    assert body["facts"] and not any("customers ·" in f["text"] for f in body["facts"])
    # The strategy queued its reasoning: let it finish before asking for the strategy again.
    why = latest_job(engine, company, "reasoning")
    assert ana.run(engine, settings, site, why, api) == "COMPLETED"

    # The model down: no part written, so the job fails and the good strategy stays.
    down = api.post(f"/v1/companies/{company}/strategy").json()["crawl_id"]
    assert ana.run(engine, replace(settings, llm=LlmSettings()), site, down, api) == "FAILED"
    failed = api.get(f"/v1/crawls/{down}").json()
    assert failed["error_summary"] == "strategy failed: the model was unavailable", failed
    kept = api.get(f"/v1/companies/{company}/strategy").json()
    assert kept["strategy_by_job"] == body["strategy_by_job"] and kept["job"]["job_id"] == down
    assert kept["job"]["status"] == "failed"


def test_only_a_strategy_the_model_could_not_write_is_a_failure() -> None:
    def part(status: str, note: str | None) -> dict[str, Any]:
        return {"status": status, "note": note, "dropped": 0}

    thin = {"positioning": part("unavailable", "no positioning read"),
            "icp": part("unavailable", "no target customer known")}  # fmt: skip
    assert not strategy.model_down(thin)  # inputs too thin: completed, saying why
    for note in (NO_MODEL, "the model was unavailable", "the model gave no usable answer"):
        assert strategy.model_down({**thin, "plan": part("unavailable", note)})
        assert not strategy.model_down({**thin, "plan": part("unavailable", note),
                                        "icp": part("inferred", None)})  # fmt: skip


@pytest.mark.db
def test_strategy_facts_never_hold_another_companys_imports(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api, company, settings, site = analysed(engine, tmp_path, monkeypatch, "strategy-private")
    with engine.begin() as conn:
        other = conn.execute(insert(Organization).values(
            registrable_domain=f"other-{uuid.uuid4().hex[:8]}.example"
        ).returning(Organization.id)).scalar_one()  # fmt: skip

    def imported(org: int) -> str:
        """A dated review of Globex the mock tags (so its URL is quoted), imported for
        ``org``; its URL."""
        tag = uuid.uuid4().hex
        url = f"https://www.g2.com/products/globex/reviews?import={tag}"
        assert store_items(engine, [{
            "party_domain": "globex.example", "source": "g2.com", "origin": "import",
            "url": url, "posted_at": datetime.now(UTC),
            "text": f"Globex support never answers, import {tag}", "organization_id": org,
        }]) == 1  # fmt: skip
        return url

    theirs, ours = imported(other), imported(company)
    assert ana.run(engine, settings, site, latest_job(engine, company, "voc"), api,
                   voc_search) == "COMPLETED"  # fmt: skip
    job = latest_job(engine, company, "strategy")
    assert ana.run(engine, settings, site, job, api, voc_search) == "COMPLETED"
    body = json.dumps(api.get(f"/v1/companies/{company}/strategy").json())
    assert ours in body  # the company's own import is read and cited
    assert theirs not in body


def test_the_plan_is_shown_the_facts_parts_1_to_3_cite() -> None:
    def f(fid: str, parts: list[str]) -> dict[str, Any]:
        return {"id": fid, "party": "you", "parts": parts, "status": "found", "key": "k"}

    facts = [f("f1", ["plan"]), f("f2", ["icp"]), f("f3", ["positioning"]), f("f4", ["plan"])]
    parts = {"positioning": {"proof": [{"facts": ["f3", "f1"]}]},
             "icp": {"segments": [{"facts": ["f2"]}, {"facts": ["f3"]}]},
             "channels": {"status": "unavailable", "note": "x", "dropped": 0}}  # fmt: skip
    assert [x["id"] for x in strategy._plan_facts(facts, parts)] == ["f1", "f4", "f3", "f2"]


@pytest.mark.db
def test_a_stop_before_a_part_pauses_the_strategy(engine: Engine, tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    _, company = crawled(engine, settings, "strategy-stop")

    async def quiet(name: str) -> None:
        return None

    # No analysis and no model: nothing written, for want of the model: failed.
    whole = asyncio.run(strategy.run_strategy(engine, settings, SimpleNamespace(
        id=0, organization_id=company), "test", quiet))  # fmt: skip
    assert whole["job_status"] == "failed" and "strategy" not in whole
    assert whole["stats"]["stop_reason"] == "the model was unavailable"

    stop, seen = asyncio.Event(), []

    async def stage(name: str) -> None:
        seen.append(name)
        if name == "icp":
            stop.set()

    out = asyncio.run(strategy.run_strategy(engine, settings, SimpleNamespace(
        id=0, organization_id=company), "test", stage, stop))  # fmt: skip
    assert out["job_status"] == "paused" and "strategy" not in out
    assert seen == ["inputs", "facts", "positioning", "icp"]
