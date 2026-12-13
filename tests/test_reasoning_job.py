"""The reasoning job, outcome evaluation and the reasoning API (Step 7): evaluation waits
for the window, its lag and the planned sample; mismatches are invalid comparisons; the
job pauses between workflows, fails without the model (the last result stays served),
stops at its inference deadline; and one company never reaches another's records."""

import asyncio
import json
import time
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, update

from gtm_crawler import campaigns, experiments, reasoning
from gtm_crawler.config import LlmSettings, ReasoningSettings, Settings
from gtm_crawler.db.models import CrawlJob
from gtm_crawler.extract.llm import PageReader
from gtm_crawler.worker import run_worker

from .test_crawl import settings_for
from .test_onboarding_api import crawled

S = ReasoningSettings()
START = date(2026, 11, 1)
LLM = LlmSettings(base_url="http://localhost:11434/v1", model="qwen3:8b", context_tokens=16384)
HEAD = "platform,campaign_id,ad_group_id,ad_id,creative_id,day,impressions,clicks,spend,conversions,currency"  # noqa: E501
CLICK_ONLY = {"platform": "google", "event_name": "signup", "counting": "one_per_click",
              "attribution_model": "last_click", "click_window_days": 7}  # fmt: skip
ANSWER: dict[str, Any] = {"facts": [{"text": "What the first fact states.", "facts": ["f1"]}],
          "recommendations": [{"title": "Back c1", "problem": "c1 could do more",
                               "risk": "low", "confidence": "medium",
                               "measurement": "CTR of c1", "action": "Raise bids on c1",
                               "rationale": "CTR rose",
                               "facts": ["f2"], "direction": "increase", "metric": "CTR",
                               "effort": "low", "needs_experiment": True}]}  # fmt: skip


def csv(lines: list[str]) -> str:
    return HEAD + "\n" + "\n".join(lines) + "\n"


def days(first: date, n: int, ad: str, imp: int, clicks: int, conv: int = 0,
         creative: str = "") -> list[str]:  # fmt: skip
    return [f"google,c1,g1,{ad},{creative},{first + timedelta(days=d)},{imp},{clicks},10,"
            f"{conv},USD" for d in range(n)]  # fmt: skip


def model(answer: Any, sent: list[Any], delay: float = 0.0) -> type:
    """A PageReader class answering ``answer`` after ``delay`` (a read timeout when the
    call's own timeout is shorter), recording each request."""

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        allowed = request.extensions["timeout"]["read"]
        time.sleep(min(delay, allowed))
        if delay > allowed:
            raise httpx.ReadTimeout("slow", request=request)
        if answer is None:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(
            answer)}}], "usage": {"prompt_tokens": 100}})  # fmt: skip

    class Fake(PageReader):
        def __init__(self, s: LlmSettings, transport: Any = None) -> None:
            super().__init__(s, httpx.MockTransport(handler))

    return Fake


@pytest.fixture
def setup(engine: Engine, tmp_path: Path) -> tuple[Settings, TestClient, int]:
    plain = settings_for(tmp_path)  # the crawl reads no page with a model
    api, company = crawled(engine, plain, f"reason-{tmp_path.name[-12:].lower()}")
    return replace(plain, llm=LLM), api, company


def run(engine: Engine, settings: Settings) -> None:
    assert asyncio.run(run_worker(settings, engine, once=True)) == 1


def latest(engine: Engine, company: int) -> Any:
    from sqlalchemy import select

    with engine.connect() as c:
        return c.execute(select(CrawlJob).where(CrawlJob.organization_id == company)
                         .order_by(CrawlJob.id.desc()).limit(1)).one()  # fmt: skip


def import_rows(api: TestClient, company: int, lines: list[str]) -> dict[str, Any]:
    got = api.post(f"/v1/companies/{company}/campaigns",
                   json={"operator": "ops", "csv": csv(lines), "definition": CLICK_ONLY})
    assert got.status_code == 201, got.text
    return dict(got.json())


PERIOD = (days(date(2026, 10, 1), 14, "a1", 10_000, 200, 20)
          + days(date(2026, 10, 15), 14, "a1", 10_000, 300, 30))  # fmt: skip


def test_an_import_queues_a_job_that_diagnoses_ranks_and_reuses(
        engine: Engine, setup: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    settings, api, company = setup
    sent: list[Any] = []
    monkeypatch.setattr(reasoning, "PageReader", model(ANSWER, sent))
    got = import_rows(api, company, PERIOD)
    assert got["stored"] == 28 and got["rejected"] == []
    assert latest(engine, company).kind == "reasoning"
    monkeypatch.setattr(reasoning, "load_inputs", _today(reasoning.load_inputs))
    run(engine, settings)
    job = latest(engine, company)
    assert job.status == "completed" and job.result["reasoning"]["partial"] is False
    view = api.get(f"/v1/companies/{company}/reasoning").json()
    perf = view["workflows"]["performance"]
    assert perf["status"] == "inferred" and perf["facts_used"][1]["key"] == "signal.campaign"
    assert view["workflows"]["creative"]["status"] == "unavailable"
    rec = view["recommendations"][0]
    assert (rec["action"], rec["status"], rec["score"]["signal"]) == (
        "Raise bids on c1", "proposed", True)  # fmt: skip
    asked = len(sent)
    assert api.post(f"/v1/companies/{company}/reasoning").status_code == 202
    run(engine, settings)
    assert len(sent) == asked  # unchanged inputs: no call
    again = api.get(f"/v1/companies/{company}/reasoning").json()
    assert again["workflows"]["performance"]["reused_from_job"] == job.id


def _today(load: Any) -> Any:
    def at(engine: Engine, settings: Settings, org: int, today: Any = None) -> Any:
        return load(engine, settings, org, date(2026, 10, 29))

    return at


def test_the_job_pauses_between_workflows(engine: Engine, setup: Any,
                                          monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    settings, _, company = setup
    monkeypatch.setattr(reasoning, "PageReader", model(ANSWER, []))
    stop, seen = asyncio.Event(), []

    async def stage(name: str) -> None:
        seen.append(name)
        if name == "creative":
            stop.set()

    async def go() -> dict[str, Any]:
        return await reasoning.run_reasoning(engine, settings, SimpleNamespace(
            id=0, organization_id=company), "test", stage, stop)  # fmt: skip

    out = asyncio.run(go())
    assert out["job_status"] == "paused" and "reasoning" not in out
    assert seen == ["ads_sync", "experiments", "inputs", "rules", "campaign", "copy",
                    "performance", "creative"]


def test_model_down_fails_the_job_and_the_last_result_stays(
        engine: Engine, setup: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    settings, api, company = setup
    monkeypatch.setattr(reasoning, "load_inputs", _today(reasoning.load_inputs))
    monkeypatch.setattr(reasoning, "PageReader", model(ANSWER, []))
    import_rows(api, company, PERIOD)
    run(engine, settings)
    first = latest(engine, company).id
    monkeypatch.setattr(reasoning, "PageReader", model(None, []))
    import_rows(api, company, days(date(2026, 10, 28), 1, "a9", 100, 1))  # new input: asked
    run(engine, settings)
    job = latest(engine, company)
    assert job.status == "failed" and "the model did not answer" in (job.error_summary or "")
    assert api.get(f"/v1/companies/{company}/reasoning").json()["reasoned_by_job"] == first


def test_model_down_still_fails_with_rule_items(
        engine: Engine, setup: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    settings, api, company = setup
    monkeypatch.setattr(reasoning, "load_inputs", _today(reasoning.load_inputs))
    monkeypatch.setattr(reasoning, "PageReader", model(None, []))
    # Spend doubles while conversions stay flat: the rules workflow has an action.
    import_rows(api, company, days(date(2026, 10, 1), 14, "a1", 10_000, 200, 2)
                + [line.replace(",200,10,", ",200,20,")
                   for line in days(date(2026, 10, 15), 14, "a1", 10_000, 200, 2)])
    run(engine, settings)
    job = latest(engine, company)
    assert job.status == "failed" and "the model did not answer" in (job.error_summary or "")


def test_the_inference_deadline_ends_the_job_partial(
        engine: Engine, setup: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    settings, api, company = setup
    settings = replace(settings, reasoning=replace(settings.reasoning, max_inference_seconds=1))
    monkeypatch.setattr(reasoning, "load_inputs", _today(reasoning.load_inputs))
    sent: list[Any] = []
    monkeypatch.setattr(reasoning, "PageReader", model(ANSWER, sent, delay=0.7))
    import_rows(api, company, [line.replace(",g1,a1,,", ",g1,a1,cr1,") for line in PERIOD])
    t0 = time.monotonic()
    run(engine, settings)
    took = time.monotonic() - t0
    job = latest(engine, company)
    assert job.status == "completed" and job.result["reasoning"]["partial"] is True
    flows = job.result["reasoning"]["workflows"]
    assert flows["performance"]["status"] == "inferred"
    assert flows["creative"]["note"] == reasoning.DEADLINE
    assert len(sent) == 2  # the timed-out call was sent once, nothing after it
    assert took < 1.0 + 0.7 + 3.0  # the deadline plus one call, plus the job's own work


# --- evaluation ---------------------------------------------------------------------------


def designed(engine: Engine, api: TestClient, company: int, metric: str = "ctr",
             randomisation: str = "platform_split_test") -> dict[str, Any]:  # fmt: skip
    base = (days(START - timedelta(days=14), 14, "a1", 20_000, 400, 40)
            + days(START - timedelta(days=14), 14, "a2", 20_000, 400, 40))  # fmt: skip
    got = import_rows(api, company, base)
    recs: list[Any] = ANSWER["recommendations"]
    ranked = experiments.rank({"performance": {"status": "inferred", "facts_used": [],
                                               "recommendations": recs[:1]}})  # fmt: skip
    rid = experiments.store(engine, company, 1, ranked)[0]
    assert api.post(f"/v1/companies/{company}/recommendations/{rid}/decision",
                    json={"status": "accepted", "decided_by": "ops"}).status_code == 200
    spec = {"primary_metric": metric, "measure_start": str(START),
            "randomisation": randomisation, "randomisation_source": "Google Ads experiments",
            "conversion_definition_id": got["conversion_definition_id"] if metric == "cvr"
            else None, "variants": [
                {"role": "control", "name": "a1", "allocation_share": 0.5,
                 "mappings": [{"platform": "google", "campaign_id": "c1", "ad_id": "a1"}]},
                {"role": "treatment", "name": "a2", "allocation_share": 0.5,
                 "mappings": [{"platform": "google", "campaign_id": "c1",
                               "ad_id": "a2"}]}]}  # fmt: skip
    made = api.post(f"/v1/companies/{company}/recommendations/{rid}/experiment", json=spec)
    assert made.status_code == 201, made.text
    return dict(made.json())


def test_evaluation_waits_then_compares_like_for_like(engine: Engine, setup: Any) -> None:
    _, api, company = setup
    exp = designed(engine, api, company)
    end = date.fromisoformat(exp["measure_end"])
    n = (end - START).days + 1
    after = days(end + timedelta(days=1), 3, "a2", 20_000, 5000)  # outside the window
    import_rows(api, company, days(START, n, "a1", 20_000, 400)
                + days(START, n, "a2", 20_000, 480) + after)  # fmt: skip
    assert experiments.evaluate(engine, company, exp["id"], end)["verdict"] == "pending"
    got = experiments.evaluate(engine, company, exp["id"], end + timedelta(days=1))
    ev = got["evaluation"]
    ref = campaigns.two_proportion(400 * n, 20_000 * n, 480 * n, 20_000 * n)
    assert got["verdict"] == "win" and ev["lift"] == pytest.approx(0.2)
    assert got["diff"] == pytest.approx(ref["diff"]) and got["p_value"] == pytest.approx(
        ref["p_value"])  # fmt: skip
    assert (got["ci_low"], got["ci_high"]) == pytest.approx((ref["ci_low"], ref["ci_high"]))
    shown = api.get(f"/v1/companies/{company}/experiments/{exp['id']}").json()
    assert shown["verdict"] == "win" and shown["status"] == "evaluated"
    assert ev["causal"] is True


def test_what_an_experiment_teaches_is_provisional_until_a_person_decides(
        engine: Engine, setup: Any) -> None:  # fmt: skip
    _, api, company = setup
    exp = designed(engine, api, company)
    end = date.fromisoformat(exp["measure_end"])
    n = (end - START).days + 1
    import_rows(api, company, days(START, n, "a1", 20_000, 400)
                + days(START, n, "a2", 20_000, 480))  # fmt: skip
    got = experiments.evaluate(engine, company, exp["id"], end + timedelta(days=1))
    assert got["learning_status"] == "provisional"
    (fact,) = reasoning.experiment_facts([got])
    assert "; provisional: one result, not a general rule; tested: If we" in fact["text"]
    with pytest.raises(experiments.ExperimentError, match="no experiment"):
        experiments.learn(engine, company + 1, exp["id"],
                          {"status": "validated", "decided_by": "ops"})  # fmt: skip
    got = experiments.learn(engine, company, exp["id"], {
        "status": "validated", "decided_by": "ops", "confounders": ["a holiday sale"]})
    assert (got["learning_status"], got["confounders"]) == ("validated", ["a holiday sale"])
    (fact,) = reasoning.experiment_facts([got])
    assert "validated by a person; possible confounders: a holiday sale" in fact["text"]
    with pytest.raises(experiments.ExperimentError, match="provisional result"):
        experiments.learn(engine, company, exp["id"], {"status": "validated", "decided_by": "x"})
    got = experiments.learn(engine, company, exp["id"],
                            {"status": "deprecated", "decided_by": "ops"})  # fmt: skip
    assert reasoning.experiment_facts([got]) == []  # retired: no longer evidence


def test_an_observational_comparison_is_never_a_win(engine: Engine, setup: Any) -> None:
    _, api, company = setup
    exp = designed(engine, api, company, randomisation="none")
    end = date.fromisoformat(exp["measure_end"])
    n = (end - START).days + 1
    import_rows(api, company, days(START, n, "a1", 20_000, 400)
                + days(START, n, "a2", 20_000, 480))  # fmt: skip
    got = experiments.evaluate(engine, company, exp["id"], end + timedelta(days=1))
    assert got["verdict"] == "inconclusive"
    assert got["evaluation"]["why"] == [experiments.OBSERVATIONAL]
    assert got["evaluation"]["causal"] is False
    assert got["evaluation"]["lift"] == pytest.approx(0.2)  # the difference is still shown


def test_missing_or_mismatched_data_is_an_invalid_comparison(engine: Engine, setup: Any) -> None:
    _, api, company = setup
    exp = designed(engine, api, company)
    end = date.fromisoformat(exp["measure_end"])
    import_rows(api, company, days(START, 3, "a1", 20_000, 400))
    out = api.post(f"/v1/companies/{company}/experiments/{exp['id']}/outcomes", json={
        "role": "treatment", "metric": "ctr", "numerator": 10, "denominator": 1000,
        "window_start": str(START), "window_end": str(end + timedelta(days=3)),
        "source": "sheet"})  # fmt: skip
    assert out.status_code == 201 and out.json()["reasoning_job_id"]
    got = experiments.evaluate(engine, company, exp["id"], end + timedelta(days=30))
    assert got["verdict"] == "invalid_comparison"
    assert got["evaluation"]["why"] == ["treatment: imported for another window"]


# --- performance and import routes ---------------------------------------------------------


def test_performance_and_imports_are_served_per_level(engine: Engine, setup: Any) -> None:
    _, api, company = setup
    first = import_rows(api, company, days(START, 2, "a1", 1000, 50, 5))
    got = api.get(f"/v1/companies/{company}/campaigns/performance",
                  params={"level": "ad"}).json()  # fmt: skip
    (item,) = got["items"]
    assert (item["entity_id"], item["campaign_id"], item["days"]) == ("a1", "c1", 2)
    ctr = item["metrics"]["ctr"]
    assert (ctr["value"], ctr["formula"], ctr["kind"]) == (0.05, "clicks / impressions",
                                                           "proportion")  # fmt: skip
    assert item["metrics"]["cpm"]["value"] == 10.0 and item["metrics"]["cpm"]["currency"] == "USD"
    roas = item["metrics"]["roas"]
    assert roas["value"] is None and roas["why"] == "no revenue exported on every row"
    account = api.get(f"/v1/companies/{company}/campaigns/performance",
                      params={"level": "account"}).json()["items"]  # fmt: skip
    assert len(account) == 1 and account[0]["entity_id"] is None
    assert api.get(f"/v1/companies/{company}/campaigns/performance",
                   params={"level": "planet"}).status_code == 422  # fmt: skip
    changed = [line.replace(",1000,50,", ",1200,60,") for line in days(START, 1, "a1", 1000, 50, 5)]
    conflict = api.post(f"/v1/companies/{company}/campaigns", json={
        "operator": "ops", "csv": csv(changed), "definition": CLICK_ONLY}).json()
    assert conflict["conflicts"] == 1 and conflict["added"] == 0
    replaced = api.post(f"/v1/companies/{company}/campaigns", json={
        "operator": "ops", "csv": csv(changed), "definition": CLICK_ONLY,
        "replace": True}).json()  # fmt: skip
    assert replaced["superseded"] == 1
    listed = {i["import_id"]: i for i in api.get(
        f"/v1/companies/{company}/campaigns/imports").json()}  # fmt: skip
    assert (listed[first["import_id"]]["rows"], listed[first["import_id"]]["superseded"]) == (2, 1)
    assert listed[replaced["import_id"]]["superseded"] == 0


def test_the_monitor_shows_the_last_period_and_what_moved(engine: Engine, setup: Any) -> None:
    _, api, company = setup
    empty = api.get(f"/v1/companies/{company}/campaigns/monitor").json()
    assert empty["signals"]["status"] == "unavailable" and empty["campaigns"] == []
    import_rows(api, company, PERIOD)
    got = api.get(f"/v1/companies/{company}/campaigns/monitor").json()
    assert (got["period"]["since"], got["period"]["until"]) == ("2026-10-15", "2026-10-28")
    (c1,) = got["campaigns"]
    assert (c1["entity_id"], c1["days"], c1["metrics"]["ctr"]["value"]) == ("c1", 14, 0.03)
    moved = {(i["entity_id"], i["metric"]) for i in got["signals"]["items"]}
    assert ("c1", "ctr") in moved  # CTR 2% -> 3% over 14 days each
    assert got["accounts"] == []  # no Meta ad account connected: imports only


def test_evaluate_and_learning_routes(engine: Engine, setup: Any) -> None:
    _, api, company = setup
    exp = designed(engine, api, company)
    url = f"/v1/companies/{company}/experiments/{exp['id']}"
    got = api.post(f"{url}/evaluate").json()  # its window (Nov 2026) is over, with no rows
    assert got["verdict"] == "invalid_comparison" and got["learning_status"] is None
    # An invalid comparison teaches nothing: there is no result to validate.
    assert api.post(f"{url}/learning", json={"status": "validated",
                                             "decided_by": "ops"}).status_code == 404  # fmt: skip


# --- tenants ------------------------------------------------------------------------------


def test_one_company_never_reaches_anothers_records(engine: Engine, setup: Any,
                                                    tmp_path: Path) -> None:  # fmt: skip
    settings, api, a = setup
    exp = designed(engine, api, a)
    _, b = crawled(engine, settings_for(tmp_path), f"tenant-b-{tmp_path.name[-10:].lower()}")
    rid = exp["recommendation_id"]
    eid = exp["id"]
    assert api.get(f"/v1/companies/{b}/experiments").json() == []
    assert api.get(f"/v1/companies/{b}/experiments/{eid}").status_code == 404
    assert api.post(f"/v1/companies/{b}/recommendations/{rid}/decision",
                    json={"status": "rejected", "decided_by": "x"}).status_code == 404
    made = api.post(f"/v1/companies/{b}/recommendations/{rid}/experiment", json={})
    assert made.status_code == 422
    assert api.post(f"/v1/companies/{b}/experiments/{eid}/outcomes", json={
        "role": "control", "metric": "ctr", "numerator": 1, "denominator": 2,
        "window_start": str(START), "window_end": str(START), "source": "x"}).status_code == 404
    assert api.post(f"/v1/companies/{b}/experiments/{eid}/evaluate").status_code == 404
    assert api.post(f"/v1/companies/{b}/experiments/{eid}/learning", json={
        "status": "deprecated", "decided_by": "x"}).status_code == 404
    assert api.post(f"/v1/companies/{b}/recommendations/{rid}/decision",
                    json={"status": "done", "decided_by": "x"}).status_code == 404
    assert api.get(f"/v1/companies/{b}/campaigns/performance").json()["items"] == []
    assert api.get(f"/v1/companies/{b}/campaigns/imports").json() == []
    view = api.get(f"/v1/companies/{b}/reasoning").json()
    assert view["reasoned_by_job"] is None and "recommendations" not in view
    assert campaigns.rows(engine, b) == []
    assert api.get("/v1/companies/999999/reasoning").status_code == 404
    with engine.begin() as conn:  # leave no queued job for the next test's worker
        conn.execute(update(CrawlJob).where(CrawlJob.status == "queued").values(status="failed"))
