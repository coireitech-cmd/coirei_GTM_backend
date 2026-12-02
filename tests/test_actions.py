"""Rule actions and the action plan (actions.py)."""

from typing import Any

from gtm_crawler.actions import rules_workflow
from gtm_crawler.config import Settings
from gtm_crawler.strategy import numbers

SETTINGS = Settings()
PERIODS = ["2026-10-02", "2026-10-15", "2026-10-16", "2026-10-29"]


def item(metric: str, change: float, status: str = "signal", level: str = "ad",
         entity: str = "a3", **extra: Any) -> dict[str, Any]:  # fmt: skip
    kind = "volume" if metric in ("impressions", "spend") else (
        "rule" if metric == "spend_without_results" else "proportion")
    out = {"platform": "meta", "entity_level": level, "entity_id": entity,
           "campaign_id": "c1", "periods": PERIODS, "metric": metric, "kind": kind,
           "currency": "USD" if metric in ("spend", "spend_without_results") else None,
           "before": 0.02, "now": 0.02 * (1 + change), "change": change, "status": status,
           "test": "two-proportion z-test" if status in ("signal", "no_signal") else None,
           "p_value": 0.001, "p_adjusted": 0.002, "counts": {"before": [200, 10000],
                                                             "now": [100, 10000]},
           "practical": True, "severity": "high", "missing": [], **extra}  # fmt: skip
    return out


def run(*items: dict[str, Any]) -> dict[str, Any]:
    inputs = {"signals": {"status": "computed", "items": list(items)}}
    return rules_workflow(None, SETTINGS, None, 1, inputs)  # type: ignore[arg-type]


def only(out: dict[str, Any]) -> dict[str, Any]:
    (rec,) = out["recommendations"]
    return rec


def cited_numbers_only(out: dict[str, Any]) -> None:
    used = {f["id"]: f for f in out["facts_used"]}
    for rec in out["recommendations"]:
        known = set().union(*(numbers(used[i]["text"]) for i in rec["facts"]))
        for k in ("title", "problem", "action", "rationale", "measurement"):
            assert numbers(rec[k]) <= known, (k, rec[k])


def test_spend_without_results_says_pause() -> None:
    out = run(item("spend_without_results", 1.0, status="change", before=140, now=280,
                   conversions_change=0.0, counts={"before": [28], "now": [28]}))
    rec = only(out)
    assert out["status"] == "inferred"
    assert rec["key"] == "rules:pause:meta:ad:a3"
    assert (rec["direction"], rec["metric"], rec["needs_experiment"]) == ("decrease", "spend",
                                                                         False)
    assert "a3" in rec["action"] and "pause" in rec["action"].lower()
    (used,) = out["facts_used"]
    assert rec["facts"] == [used["id"]] and used["key"] == "signal.campaign"
    cited_numbers_only(out)


def test_falling_ctr_says_test_new_copy() -> None:
    out = run(item("ctr", -0.5))
    rec = only(out)
    assert rec["key"] == "rules:copy:meta:ad:a3"
    assert (rec["direction"], rec["metric"], rec["needs_experiment"]) == ("increase", "ctr", True)
    assert rec["confidence"] == "high" and "stats" in out["facts_used"][0]
    cited_numbers_only(out)


def test_rising_rate_says_shift_budget() -> None:
    out = run(item("cvr", 0.4, level="ad group", entity="s1"))
    rec = only(out)
    assert rec["key"] == "rules:shift:meta:ad group:s1"
    assert rec["metric"] == "cvr" and "c1" in rec["action"]
    cited_numbers_only(out)


def test_falling_delivery_flat_spend_says_fatigue() -> None:
    out = run(item("impressions", -0.4, status="change", before=10000, now=6000))
    rec = only(out)
    assert rec["key"] == "rules:fatigue:meta:ad:a3" and rec["confidence"] == "medium"
    # Spend fell too: less delivery because less money, not fatigue.
    both = run(item("impressions", -0.4, status="change", before=10000, now=6000),
               item("spend", -0.4, status="change", before=140, now=84))
    assert both["status"] == "unavailable" and both["recommendations"] == []
    cited_numbers_only(out)


def test_no_signal_items_is_unavailable() -> None:
    out = run(item("ctr", -0.5, status="no_signal"), item("ctr", 0.5, status="insufficient_data"))
    assert out["status"] == "unavailable" and out["recommendations"] == []
    assert run()["status"] == "unavailable"


# --- the action plan ------------------------------------------------------------------------

import uuid  # noqa: E402
from datetime import timedelta  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import Engine, update  # noqa: E402

from gtm_crawler import experiments  # noqa: E402
from gtm_crawler.actions import plan_view  # noqa: E402
from gtm_crawler.api import create_app  # noqa: E402
from gtm_crawler.db.models import CrawlJob  # noqa: E402
from gtm_crawler.jobs import JobStore  # noqa: E402


def _job(engine: Engine, root: str, status: str = "completed") -> tuple[int, int]:
    job, _ = JobStore(engine).create(root, SETTINGS.urls, kind="reasoning")
    with engine.begin() as c:
        c.execute(update(CrawlJob).where(CrawlJob.id == job.id).values(
            status=status, result={"reasoning": {"workflows": {
                "copy": {"status": "unavailable", "missing": ["Meta ads with their text"]}}}}))
    return job.id, job.organization_id


def _recs(engine: Engine, org: int, job: int, *recs: tuple[str, str, int]) -> list[int]:
    return experiments.store(engine, org, job, [
        {"workflow": wf, "rank": rank, "score": {}, "facts": [{"id": "f1", "text": "a fact"}],
         "payload": {"title": f"{wf} {key}", "action": "do it", "rationale": "because",
                     "facts": ["f1"], "metric": "ctr", "direction": "increase",
                     "effort": "low", "risk": "low", "key": key}}
        for wf, key, rank in recs])  # fmt: skip


def _root() -> str:
    return f"https://plan{uuid.uuid4().hex[:8]}.example/"


def test_plan_orders_in_progress_then_campaign_then_rank(engine: Engine) -> None:
    root = _root()
    old, org = _job(engine, root)
    (doing,) = _recs(engine, org, old, ("performance", "perf:x", 3))
    experiments.decide(engine, org, doing, "accepted", "me")
    new, _ = _job(engine, root)
    _recs(engine, org, new, ("rules", "rules:pause:meta:ad:a3", 1),
          ("copy", "copy:meta:a1", 2), ("campaign", "campaign", 3))
    got = plan_view(engine, org, SETTINGS.reasoning)
    assert got["from_job"] == new
    assert [(i["workflow"], i["status"]) for i in got["items"]] == [
        ("performance", "accepted"), ("campaign", "proposed"), ("rules", "proposed"),
        ("copy", "proposed")]
    assert got["items"][0]["why"] == ["because", "a fact"]
    assert got["unavailable"] == [{"workflow": "copy", "missing": ["Meta ads with their text"]}]


def test_dismissed_items_stay_away_for_the_period(engine: Engine) -> None:
    root = _root()
    old, org = _job(engine, root)
    (gone,) = _recs(engine, org, old, ("rules", "rules:pause:meta:ad:a3", 1))
    at = experiments.decide(engine, org, gone, "rejected", "me")["decided_at"]
    new, _ = _job(engine, root)
    _recs(engine, org, new, ("rules", "rules:pause:meta:ad:a3", 1))
    assert plan_view(engine, org, SETTINGS.reasoning, at + timedelta(days=13))["items"] == []
    later = plan_view(engine, org, SETTINGS.reasoning, at + timedelta(days=15))["items"]
    assert [i["workflow"] for i in later] == ["rules"]


def test_a_proposed_duplicate_of_accepted_work_is_hidden(engine: Engine) -> None:
    root = _root()
    old, org = _job(engine, root)
    (doing,) = _recs(engine, org, old, ("copy", "copy:meta:a1", 1))
    experiments.decide(engine, org, doing, "accepted", "me")
    new, _ = _job(engine, root)
    _recs(engine, org, new, ("copy", "copy:meta:a1", 1))
    items = plan_view(engine, org, SETTINGS.reasoning)["items"]
    assert [(i["id"], i["status"]) for i in items] == [(doing, "accepted")]


def test_model_down_keeps_the_last_good_plan(engine: Engine) -> None:
    root = _root()
    good, org = _job(engine, root)
    _recs(engine, org, good, ("rules", "rules:pause:meta:ad:a3", 1))
    failed, _ = _job(engine, root, status="failed")
    _recs(engine, org, failed, ("rules", "rules:shift:meta:ad:a4", 1))
    got = plan_view(engine, org, SETTINGS.reasoning)
    assert got["from_job"] == good and [i["title"] for i in got["items"]] == [
        "rules rules:pause:meta:ad:a3"]


def test_plan_route_is_per_company(engine: Engine) -> None:
    root = _root()
    job, org = _job(engine, root)
    _recs(engine, org, job, ("rules", "rules:pause:meta:ad:a3", 1))
    _, other = _job(engine, _root())
    api = TestClient(create_app(SETTINGS, engine))
    assert len(api.get(f"/v1/companies/{org}/campaigns/plan").json()["items"]) == 1
    assert api.get(f"/v1/companies/{other}/campaigns/plan").json()["items"] == []
    assert api.get("/v1/companies/999999999/campaigns/plan").status_code == 404


def test_a_dismissed_campaign_brief_stays_away_too(engine: Engine) -> None:
    root = _root()
    old, org = _job(engine, root)
    (gone,) = _recs(engine, org, old, ("campaign", "campaign", 1))
    at = experiments.decide(engine, org, gone, "rejected", "me")["decided_at"]
    new, _ = _job(engine, root)
    _recs(engine, org, new, ("campaign", "campaign", 1))
    assert plan_view(engine, org, SETTINGS.reasoning, at + timedelta(days=1))["items"] == []
