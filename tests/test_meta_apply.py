"""The optimizer applies the latest ad actions to campaigns we published, within the
guardrails (meta_apply.py)."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import Engine, select, update

from gtm_crawler import experiments, meta_apply, meta_publish
from gtm_crawler.campaigns import import_campaigns
from gtm_crawler.db.models import CrawlJob, MetaWrite, Recommendation
from gtm_crawler.jobs import JobStore, company_root
from gtm_crawler.meta_ads import definition, running_companies, to_csv
from gtm_crawler.meta_run import save_settings

from .test_meta_ads import SETTINGS
from .test_meta_publish import TRAFFIC, Graph, setup
from .test_meta_run import app

NOW = datetime(2026, 12, 10, 9, tzinfo=UTC)
VARIANT = {"headline": "Weekend classes", "primary_text": "Join this month.",
           "description": "", "cta": "SIGN_UP", "facts": ["f1"]}  # fmt: skip


class Live(Graph):
    """Meta as the campaign we published (100) runs: ad sets 200 (ads 400, 600) and 700
    (ad 900)."""

    def __init__(self, spend: str = "600", learning: str = "SUCCESS") -> None:
        super().__init__()
        self.spend, self.learning = spend, learning

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/", 2)[-1]
        if request.method == "GET":
            sets = [{"id": s, "effective_status": "ACTIVE",
                     "learning_stage_info": {"status": self.learning}} for s in ("200", "700")]
            ads = [{"id": a, "adset_id": s, "effective_status": "ACTIVE"}
                   for a, s in (("400", "200"), ("600", "200"), ("900", "700"))]
            got = {"100": {"daily_budget": "50000", "effective_status": "ACTIVE"},
                   "100/adsets": {"data": sets}, "100/ads": {"data": ads}}.get(path)
            if got is not None:
                return httpx.Response(200, json=got)
            if path.endswith("/insights"):
                return httpx.Response(200, json={"data": [{"spend": self.spend}]})
        return super().__call__(request)


def running(engine: Engine, cfg: dict[str, Any] | None = None
            ) -> tuple[int, int, int]:  # fmt: skip
    """A company with campaign 100 published and turned on: (org, connection, job)."""
    org, cid, rec, poster = setup(engine, cfg={**TRAFFIC, "min_spend_to_pause": 50000,
                                               **(cfg or {})})
    api = app(engine, Graph(), org)
    assert api.post(f"/v1/companies/{org}/recommendations/{rec}/publish", json={
        "connection_id": cid, "daily_budget": 50000,
        "posters": {"No ping-pong": poster, "Free plan": poster}}).status_code == 200
    assert api.post(f"/v1/companies/{org}/recommendations/{rec}/activate").status_code == 200
    job, _ = JobStore(engine).create(company_root(engine, org), SETTINGS.urls, kind="reasoning")
    with engine.begin() as c:
        c.execute(update(CrawlJob).where(CrawlJob.id == job.id).values(status="completed"))
    return org, cid, job.id


def recs(engine: Engine, org: int, job: int, *items: tuple[str, str, dict[str, Any]]
         ) -> list[int]:  # fmt: skip
    return experiments.store(engine, org, job, [
        {"workflow": wf, "rank": n, "score": {}, "facts": [],
         "payload": {"title": key, "key": key, **extra}}
        for n, (wf, key, extra) in enumerate(items, 1)])  # fmt: skip


def rule(name: str, level: str, ident: str) -> tuple[str, str, dict[str, Any]]:
    return ("rules", f"rules:{name}:meta:{level}:{ident}",
            {"target": {"platform": "meta", "level": level, "id": ident,
                        "campaign_id": "100"}})


def apply(engine: Engine, org: int, graph: Graph, **kw: Any) -> dict[str, Any]:
    return asyncio.run(meta_apply.apply_company(engine, SETTINGS, org, now=NOW,
                                                transport=httpx.MockTransport(graph), **kw))


def status(engine: Engine, rec: int) -> tuple[str, dict[str, Any]]:
    with engine.connect() as c:
        row = c.execute(select(Recommendation.status, Recommendation.payload).where(
            Recommendation.id == rec)).one()
    return row.status, row.payload


def posts(graph: Graph) -> list[tuple[str, dict[str, str]]]:
    return [(p, b) for m, p, b, _ in graph.calls if m == "POST"]


def test_pause_and_budget_are_applied_and_audited(engine: Engine) -> None:
    org, cid, job = running(engine)
    pause, shift = recs(engine, org, job, rule("pause", "ad", "400"),
                        rule("shift", "ad group", "200"))
    graph = Live()
    got = apply(engine, org, graph)
    (acct,) = got["accounts"]
    assert [a["recommendation_id"] for a in acct["applied"]] == [pause, shift], acct
    assert posts(graph) == [("400", {"status": "PAUSED"}), ("100", {"daily_budget": "60000"})]
    assert acct["applied"][1]["daily_budget"] == {"from": 50000, "to": 60000}
    for rec in (pause, shift):
        st, payload = status(engine, rec)
        assert st == "done" and payload["applied"]["at"] == NOW.isoformat()
    with engine.connect() as c:
        audit = c.execute(select(MetaWrite).where(MetaWrite.connection_id == cid,
                                                  MetaWrite.actor == "executor")
                          .order_by(MetaWrite.id)).all()  # fmt: skip
    assert [(a.object_path, a.before) for a in audit] == [
        ("400", {"status": "ACTIVE", "spend_7d": 60000}), ("100", {"daily_budget": 50000})]
    assert all(a.recommendation_id in (pause, shift) for a in audit)


def test_budget_is_clipped_to_the_cap_and_changed_once_a_day(engine: Engine) -> None:
    org, cid, job = running(engine, {"daily_cap": 55000})
    recs(engine, org, job, rule("shift", "campaign", "100"))
    graph = Live()
    apply(engine, org, graph)
    assert posts(graph) == [("100", {"daily_budget": "55000"})]
    with engine.begin() as c:  # the audit row is from now
        c.execute(update(MetaWrite).where(MetaWrite.connection_id == cid).values(
            created_at=NOW - timedelta(hours=2)))
    again = recs(engine, org, job, rule("shift", "ad", "400"))[0]
    graph = Live()
    got = apply(engine, org, graph)
    assert posts(graph) == []
    assert "24 hours" in got["accounts"][0]["skipped"][0]["why"]
    st, payload = status(engine, again)
    assert st == "proposed" and "24 hours" in payload["skipped"]["why"]


def test_guards_leave_things_for_a_person(engine: Engine) -> None:
    org, cid, job = running(engine)
    items = recs(engine, org, job, rule("pause", "ad", "999"),  # not ours
                 rule("pause", "ad", "900"),  # last running ad of its ad set
                 rule("pause", "campaign", "555"),
                 rule("copy", "ad", "400"), rule("fatigue", "ad", "400"))
    graph = Live()
    got = apply(engine, org, graph)
    assert posts(graph) == []
    why = {s["recommendation_id"]: s["why"] for s in got["accounts"][0]["skipped"]}
    assert "not in a running campaign" in why[items[0]]
    assert "last running ad" in why[items[1]]
    assert "not in a running campaign" in why[items[2]]
    assert why[items[3]].startswith("for a person") and why[items[4]].startswith("for a")
    # What the monitor's console shows of the run.
    text = meta_apply.report(got)
    assert text.startswith(f"Optimizer (analysis job {job}): applied 0, skipped 5")
    assert f"  skipped rules:pause:meta:ad:900: {why[items[1]]}" in text.splitlines()
    # Learning, and too little spend.
    org, cid, job = running(engine)
    a, b = recs(engine, org, job, rule("pause", "ad", "400"), rule("shift", "campaign", "100"))
    graph = Live(learning="LEARNING")
    got = apply(engine, org, graph)
    assert posts(graph) == [] and all("learning" in s["why"]
                                      for s in got["accounts"][0]["skipped"])  # fmt: skip
    graph = Live(spend="100")
    got = apply(engine, org, graph)
    assert posts(graph) == [("100", {"daily_budget": "60000"})]
    assert "spent 10000 of 50000" in got["accounts"][0]["skipped"][0]["why"]


def test_kill_auto_apply_dry_run_and_the_write_cap(engine: Engine) -> None:
    org, cid, job = running(engine)
    rec = recs(engine, org, job, rule("pause", "ad", "400"))[0]
    for cfg, note in (({"kill": True}, "kill switch on"), ({"kill": False, "auto_apply": False},
                                                            "auto_apply is off")):
        save_settings(engine, org, cid, cfg)
        graph = Live()
        got = apply(engine, org, graph)
        assert got["accounts"][0]["note"] == note and graph.calls == []
    # A person asks for a dry run: Meta is read, nothing is written, nothing marked.
    graph = Live()
    got = apply(engine, org, graph, dry_run=True, by_person=True)
    assert got["accounts"][0]["applied"][0]["paused"] == {"level": "ad", "id": "400"}
    assert posts(graph) == [] and status(engine, rec)[0] == "proposed"
    save_settings(engine, org, cid, {"auto_apply": True, "max_writes_per_day": 0})
    got = apply(engine, org, Live())
    assert "writes a day" in got["accounts"][0]["skipped"][0]["why"]


def test_a_rewrite_runs_beside_the_weak_ad_once_a_week(engine: Engine) -> None:
    org, cid, job = running(engine)
    rec = recs(engine, org, job, ("copy", "copy:meta:400", {"variants": [VARIANT]}))[0]
    graph = Live()
    got = apply(engine, org, graph)
    assert got["accounts"][0]["applied"][0]["beside"] == "400"
    (cr, crb), (ad, adb) = posts(graph)
    assert cr.endswith("adcreatives") and ad.endswith("/ads")
    link = json.loads(crb["object_story_spec"])["link_data"]
    assert (link["name"], link["image_hash"]) == ("Weekend classes", "h1")
    assert (adb["adset_id"], adb["status"]) == ("200", "ACTIVE")
    assert status(engine, rec)[0] == "done"
    with engine.connect() as c:
        pub = [p["published"] for (p,) in c.execute(select(Recommendation.payload).where(
            Recommendation.organization_id == org, Recommendation.workflow == "campaign"))][0]
    assert pub["copies"] == {"400": NOW.isoformat()}
    new_id = got["accounts"][0]["applied"][0]["new_ad"]
    assert any(a["id"] == new_id for a in pub["ads"])  # ours from now on
    recs(engine, org, job, ("copy", "copy:meta:400", {"variants": [VARIANT]}))
    graph = Live()
    got = apply(engine, org, graph)
    assert posts(graph) == [] and "rewrite of ad 400" in got["accounts"][0]["skipped"][0]["why"]


def test_the_route_is_a_dry_run_unless_told(engine: Engine) -> None:
    org, cid, job = running(engine, {"auto_apply": False})
    rec = recs(engine, org, job, rule("pause", "ad", "400"))[0]
    graph = Live()
    api = app(engine, graph, org)
    got = api.post(f"/v1/companies/{org}/integrations/{cid}/optimize").json()
    assert got["dry_run"] is True and got["accounts"][0]["applied"]
    assert posts(graph) == [] and status(engine, rec)[0] == "proposed"
    api.post(f"/v1/companies/{org}/integrations/{cid}/optimize", params={"dry_run": False})
    assert posts(graph) == [("400", {"status": "PAUSED"})]


def test_companies_with_a_running_campaign_sync_more_often(engine: Engine) -> None:
    org, _, _ = running(engine)
    assert org in running_companies(engine)
    other, _, _, _ = setup(engine)
    assert other not in running_companies(engine)


def test_a_person_can_replace_a_wrong_ad_even_while_learning(engine: Engine) -> None:
    """A fact in a running ad is wrong: a person's rewrite with ``replace`` runs a new ad
    with ``lead_form_id`` and pauses the old one, learning phase or not."""
    org, _, job = running(engine)
    item = ("copy", "copy:meta:400", {"variants": [VARIANT], "replace": True,
                                      "lead_form_id": "f9"})  # fmt: skip
    rec = recs(engine, org, job, item)[0]
    graph = Live(learning="LEARNING")
    got = apply(engine, org, graph)  # the optimizer alone: learning, left for a person
    assert posts(graph) == [] and "learning" in got["accounts"][0]["skipped"][0]["why"]
    graph = Live(learning="LEARNING")
    got = apply(engine, org, graph, by_person=True)
    (cr, crb), (_, adb), (paused, pb) = posts(graph)
    cta = json.loads(crb["object_story_spec"])["link_data"]["call_to_action"]
    assert cta["value"] == {"lead_gen_form_id": "f9"} and adb["status"] == "ACTIVE"
    assert (paused, pb) == ("400", {"status": "PAUSED"})
    assert got["accounts"][0]["applied"][0]["paused"] == "400"
    assert status(engine, rec)[0] == "done"


def synced(engine: Engine, org: int, ours: tuple[int, int], theirs: tuple[int, int],
           their_text: str) -> None:  # fmt: skip
    """A day of results as the sync stores them: our ad 400 and their ad 555 (impressions,
    link clicks), with each ad's text."""
    def day(camp: str, ad: str, shown: int, clicks: int) -> dict[str, Any]:
        return {"campaign_id": camp, "adset_id": "s", "ad_id": ad, "date_start": "2026-12-09",
                "account_currency": "INR", "impressions": str(shown), "clicks": str(clicks),
                "inline_link_clicks": str(clicks), "spend": "100", "actions": []}

    ads = [{"id": "400", "creative": {"id": "c400", "title": "Weekend classes",
                                      "body": "Join this month.",
                                      "call_to_action_type": "SIGN_UP"}},
           {"id": "555", "creative": {"id": "c555", "title": "Theirs", "body": their_text}}]
    rows = [day("100", "400", *ours), day("999", "555", *theirs)]
    import_campaigns(engine, to_csv(rows, ads, "lead"), "meta-sync act_11", org,
                     definition("lead"), True)  # fmt: skip


def test_a_better_hook_from_their_ad_runs_beside_ours(engine: Engine) -> None:
    """Their ad's link-click rate beats ours, significantly: its opening line goes in
    front of our ad's text, as a new ad beside ours; once."""
    org, _, _ = running(engine)
    synced(engine, org, (4000, 20), (2000, 40),
           "**What if your weekend taught you Python?**\n\nMore.")
    graph = Live()
    got = apply(engine, org, graph)
    done = got["accounts"][0]["applied"][0]
    assert (done["beside"], done["key"]) == ("400", "copy:meta:400")
    (_, crb), (_, adb) = posts(graph)
    link = json.loads(crb["object_story_spec"])["link_data"]
    assert link["message"] == "What if your weekend taught you Python? Join this month."
    assert (link["name"], link["call_to_action"]["type"]) == ("Weekend classes", "SIGN_UP")
    assert adb["adset_id"] == "200"
    graph = Live()
    apply(engine, org, graph)
    assert posts(graph) == []  # once


def test_no_hook_without_a_significant_gap_or_from_a_bad_line(engine: Engine) -> None:
    org, _, _ = running(engine)
    synced(engine, org, (4000, 20), (2000, 12), "What if your weekend taught you Python?")
    graph = Live()
    apply(engine, org, graph)
    assert posts(graph) == []
    assert meta_apply.hook("**What if X?**\n\nmore") == "What if X?"
    assert meta_apply.hook("Join our AI webinar now.") is None  # facts: only a question
    assert meta_apply.hook("What If You Could Build An AI Like You?") == \
        "What if you could build an AI like you?"
    assert meta_apply.hook("Save 50% this week. Join.") is None  # numbers: dates, prices
    assert meta_apply.hook("The best course in Chennai!") is None  # a claim
    assert meta_apply.hook("") is None


def test_experiment_campaigns_are_left_to_the_experiment(engine: Engine) -> None:
    org, cid, job = running(engine)
    with engine.connect() as c:
        rec, payload = c.execute(select(Recommendation.id, Recommendation.payload).where(
            Recommendation.organization_id == org, Recommendation.workflow == "campaign")).one()
    pub = {**payload["published"], "experiment": {"spend_cap": 150000, "switched": None}}
    meta_publish._save(engine, rec, pub)
    recs(engine, org, job, rule("pause", "ad", "400"))
    graph = Live()
    (acct,) = apply(engine, org, graph)["accounts"]
    assert posts(graph) == [] and acct["note"] == "no running campaign we published"
