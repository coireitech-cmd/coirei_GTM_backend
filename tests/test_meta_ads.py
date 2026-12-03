"""The company's own Meta ad results, pulled through its connected ad accounts
(meta_ads.py)."""

import asyncio
import json
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, update

from gtm_crawler import meta_ads, reasoning
from gtm_crawler.config import Settings
from gtm_crawler.connect import store, stored
from gtm_crawler.db.models import (
    AdCreative,
    CampaignMetric,
    ConversionDefinition,
    CrawlJob,
    SocialConnection,
)
from gtm_crawler.db.store import ensure_organization
from gtm_crawler.jobs import JobStore

from .test_connect import S

SETTINGS = replace(Settings(), integrations=S)
NOW = datetime(2026, 12, 2, 10, tzinfo=UTC)
PURCHASE = "offsite_conversion.fb_pixel_purchase"


def _org(engine: Engine, event: str | None = None) -> tuple[int, int]:
    with engine.begin() as conn:
        org = ensure_organization(conn, f"ads{uuid.uuid4().hex[:8]}.com")
    (cid,) = store(engine, S, org, "meta", [{
        "account_kind": "meta_ad_account", "account_id": "act_11", "account_name": "Acme Ads",
        "token": "user-tok", "refresh": None, "expires_at": None, "scopes": ["ads_read"]}])
    if event:
        with engine.begin() as conn:
            conn.execute(update(SocialConnection).where(SocialConnection.id == cid)
                         .values(conversion_event=event))  # fmt: skip
    return org, cid


def _day(day: str, ad: str, impressions: int = 1000, **extra: Any) -> dict[str, Any]:
    return {"campaign_id": "c1", "adset_id": "s1", "ad_id": ad, "date_start": day,
            "date_stop": day, "impressions": str(impressions), "clicks": "40",
            "inline_link_clicks": "30", "spend": "12.50", "reach": "800",
            "frequency": "1.25", "account_currency": "USD", **extra}  # fmt: skip


ADS = {"data": [
    {"id": "a1", "creative": {"id": "cr1", "title": "Book in seconds", "body": "Try it free",
                              "call_to_action_type": "SIGN_UP",
                              "link_url": "https://acme.com/", "object_type": "SHARE"}},
    {"id": "a2", "creative": {"id": "cr2", "object_type": "SHARE", "object_story_spec": {
        "link_data": {"name": "Scheduling", "message": "No back and forth",
                      "link": "https://acme.com/s", "call_to_action": {"type": "LEARN_MORE"}}}}},
]}  # fmt: skip


class Graph:
    """A fake Graph API: insights pages, ads, and what was asked."""

    def __init__(self, insights: list[dict[str, Any]], error: dict[str, Any] | None = None):
        self.insights, self.error, self.asked = insights, error, []  # type: list

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        assert request.headers["authorization"] == "Bearer user-tok"
        if self.error:
            return httpx.Response(400, json={"error": self.error})
        path, q = request.url.path, request.url.params
        if path.endswith("/act_11/ads"):
            return httpx.Response(200, json=ADS)
        assert path.endswith("/act_11/insights")
        if q.get("level") == "account":
            return httpx.Response(200, json={"data": [{"actions": [
                {"action_type": "link_click", "value": "900"},
                {"action_type": PURCHASE, "value": "12"},
                {"action_type": "lead", "value": "30"}]}]})  # fmt: skip
        if q.get("after") == "p2":
            return httpx.Response(200, json={"data": self.insights[1:]})
        return httpx.Response(200, json={"data": self.insights[:1], "paging": {
            "next": "https://graph.facebook.com/v21.0/act_11/insights?after=p2"}})


def _sync(engine: Engine, org: int, graph: Graph, now: datetime = NOW,
          max_age: timedelta = meta_ads.SYNC_EVERY) -> dict[str, Any]:  # fmt: skip
    return asyncio.run(meta_ads.sync_company(engine, SETTINGS, org, max_age, now,
                                             httpx.MockTransport(graph)))  # fmt: skip


def _rows(engine: Engine, org: int) -> list[Any]:
    m = CampaignMetric
    with engine.connect() as conn:
        return list(conn.execute(select(m).where(m.organization_id == org,
                                                 m.superseded_by.is_(None))
                                 .order_by(m.day, m.ad_id)).all())  # fmt: skip


def test_sync_stores_each_ads_daily_results_and_its_creative(engine: Engine) -> None:
    org, _ = _org(engine)
    graph = Graph([_day("2026-11-30", "a1"), _day("2026-11-30", "a2"),
                   _day("2026-12-01", "a1", actions=[{"action_type": "landing_page_view",
                                                      "value": "25"}])])  # fmt: skip
    got = _sync(engine, org, graph)
    assert (got["accounts"], got["added"], got["notes"]) == (1, 3, [])
    first = graph.asked[0].url.params
    assert (first["level"], first["time_increment"]) == ("ad", "1")
    assert json.loads(first["action_attribution_windows"]) == ["7d_click", "1d_view"]
    # Never synced: the last 90 days, up to yesterday (today is not over).
    assert json.loads(first["time_range"]) == {"since": "2026-09-03", "until": "2026-12-01"}
    rows = _rows(engine, org)
    assert [(r.day, r.ad_id, r.ad_group_id, r.impressions, r.clicks, r.link_clicks,
             r.spend, r.currency) for r in rows] == [
        (date(2026, 11, 30), "a1", "s1", 1000, 40, 30, 12.5, "USD"),
        (date(2026, 11, 30), "a2", "s1", 1000, 40, 30, 12.5, "USD"),
        (date(2026, 12, 1), "a1", "s1", 1000, 40, 30, 12.5, "USD")]  # fmt: skip
    assert rows[2].landing_page_views == 25 and rows[0].landing_page_views is None
    # No conversion event chosen: no conversions stored, no definition.
    assert all(r.conversions is None and r.conversion_definition_id is None for r in rows)
    assert {r.operator for r in rows} == {"meta-sync act_11"} and rows[0].platform == "meta"
    with engine.connect() as conn:
        creatives = {c.creative_id: c for c in conn.execute(
            select(AdCreative).where(AdCreative.organization_id == org)).all()}
    assert (creatives["cr1"].headline, creatives["cr1"].primary_text, creatives["cr1"].cta,
            creatives["cr1"].destination_url) == ("Book in seconds", "Try it free", "SIGN_UP",
                                                   "https://acme.com/")  # fmt: skip
    # Text from the link ad's story spec when the creative has none of its own.
    assert (creatives["cr2"].headline, creatives["cr2"].primary_text, creatives["cr2"].cta) == (
        "Scheduling", "No back and forth", "LEARN_MORE")
    (row,) = stored(engine, org)
    assert row.last_synced_at == NOW


def test_the_chosen_event_alone_counts_as_conversions(engine: Engine) -> None:
    org, _ = _org(engine, PURCHASE)
    graph = Graph([_day("2026-11-30", "a1", actions=[
                       {"action_type": PURCHASE, "value": "3"},
                       {"action_type": "lead", "value": "5"}],
                       action_values=[{"action_type": PURCHASE, "value": "120.5"}]),
                   _day("2026-11-30", "a2")])  # fmt: skip
    _sync(engine, org, graph)
    a1, a2 = _rows(engine, org)
    assert (a1.conversions, a1.revenue) == (3, 120.5)
    # Meta leaves out an action no one took: none that day, so no revenue either.
    assert (a2.conversions, a2.revenue) == (0, 0)
    with engine.connect() as conn:
        d = conn.execute(select(ConversionDefinition)
                         .where(ConversionDefinition.id == a1.conversion_definition_id)).one()
    assert (d.platform, d.event_name, d.counting, d.attribution_model, d.click_window_days,
            d.view_window_days, d.includes_view_through) == (
        "meta", PURCHASE, "every", "other", 7, 1, True)  # fmt: skip
    assert d.attribution_label == "Meta 7-day click, 1-day view"


def test_restated_days_supersede_and_an_unchanged_resync_adds_nothing(engine: Engine) -> None:
    org, _ = _org(engine)
    _sync(engine, org, Graph([_day("2026-11-30", "a1"), _day("2026-12-01", "a1")]))
    later = NOW + timedelta(days=1)
    graph = Graph([_day("2026-11-30", "a1"), _day("2026-12-01", "a1", impressions=1500)])
    got = _sync(engine, org, graph, later)
    assert (got["added"], got["superseded"]) == (1, 1)
    # Synced before: the last 28 days only (late conversions restate them).
    assert json.loads(graph.asked[0].url.params["time_range"]) == {
        "since": "2026-11-05", "until": "2026-12-02"}
    assert [r.impressions for r in _rows(engine, org)] == [1000, 1500]
    again = _sync(engine, org, graph, later + timedelta(days=1))
    assert (again["added"], again["superseded"]) == (0, 0)


def test_an_account_synced_recently_is_left_and_one_claim_wins(engine: Engine) -> None:
    org, _ = _org(engine)
    _sync(engine, org, Graph([_day("2026-11-30", "a1")]))
    quiet = Graph([])
    got = _sync(engine, org, quiet, NOW + timedelta(minutes=30), timedelta(hours=1))
    assert got["accounts"] == 0 and quiet.asked == []
    # Two workers that read the same row: only the first claim takes it.
    (row,) = stored(engine, org)
    later = NOW + timedelta(days=2)
    assert meta_ads.claim(engine, row, later) and not meta_ads.claim(engine, row, later)


def test_a_refused_token_marks_the_account_and_a_rate_limit_retries(engine: Engine) -> None:
    org, _ = _org(engine)
    got = _sync(engine, org, Graph([], error={"code": 17, "message": "User request limit"}))
    assert got["accounts"] == 1 and "User request limit" in got["notes"][0]
    (row,) = stored(engine, org)
    assert (row.status, row.last_synced_at) == ("connected", None)  # retried next sweep
    got = _sync(engine, org, Graph([], error={"code": 190, "message": "Session expired"}))
    assert "reconnect" in got["notes"][0]
    (row,) = stored(engine, org)
    assert row.status == "expired"


def test_the_sweep_queues_reasoning_only_when_results_changed(engine: Engine) -> None:
    org, _ = _org(engine)
    jobs = JobStore(engine)
    graph = Graph([_day("2026-11-30", "a1")])
    transport = httpx.MockTransport(graph)
    assert asyncio.run(meta_ads.sweep(engine, SETTINGS, jobs, NOW, transport)) == [org]
    with engine.connect() as conn:
        (kind,) = conn.execute(select(CrawlJob.kind)
                               .where(CrawlJob.organization_id == org)).scalars()  # fmt: skip
    assert kind == "reasoning"
    # A day later the same numbers: synced, nothing changed, nothing queued.
    assert asyncio.run(meta_ads.sweep(engine, SETTINGS, jobs, NOW + timedelta(days=1),
                                      transport)) == []  # fmt: skip
    assert len(graph.asked) == 6  # insights (2 pages) + ads, twice


def test_conversion_routes_list_events_and_store_the_choice(engine: Engine) -> None:
    org, cid = _org(engine)
    other, _ = _org(engine)
    graph = Graph([])
    app = FastAPI()

    def company(company_id: int) -> None:
        if company_id not in (org, other):
            raise HTTPException(404, "no company")

    meta_ads.add_meta_ads_routes(app, SETTINGS, engine, [], company,
                                 httpx.MockTransport(graph))  # fmt: skip
    api = TestClient(app)
    url = f"/v1/companies/{org}/integrations/{cid}/conversions"
    got = api.get(url).json()
    assert got["chosen"] is None
    assert got["events"][:2] == [{"action_type": "link_click", "count": 900},
                                 {"action_type": "lead", "count": 30}]  # fmt: skip
    with engine.begin() as conn:
        conn.execute(update(SocialConnection).where(SocialConnection.id == cid)
                     .values(last_synced_at=NOW))  # fmt: skip
    assert api.put(url, json={"action_type": PURCHASE}).status_code == 200
    (row,) = stored(engine, org)
    assert (row.conversion_event, row.last_synced_at) == (PURCHASE, None)  # resync asked
    assert api.get(url).json()["chosen"] == PURCHASE
    # Another company's connection is not found under this one.
    assert api.get(f"/v1/companies/{other}/integrations/{cid}/conversions").status_code == 404
    assert api.put(f"/v1/companies/{other}/integrations/{cid}/conversions",
                   json={"action_type": "lead"}).status_code == 404  # fmt: skip
    assert api.put(url, json={"action_type": ""}).status_code == 422


def test_a_reasoning_job_syncs_the_accounts_first(engine: Engine,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    org, _ = _org(engine)

    class Stop(Exception):
        pass

    def inputs(*args: Any) -> Any:
        raise Stop  # the sync ran before the inputs were read

    monkeypatch.setattr(reasoning, "load_inputs", inputs)
    seen: list[str] = []

    async def stage(name: str) -> None:
        seen.append(name)

    async def go() -> Any:
        return await reasoning.run_reasoning(
            engine, SETTINGS, SimpleNamespace(id=0, organization_id=org), "test", stage,
            transport=httpx.MockTransport(Graph([_day("2026-11-30", "a1")])))

    with pytest.raises(Stop):
        asyncio.run(go())
    assert seen[0] == "ads_sync" and len(_rows(engine, org)) == 1


def test_an_idle_worker_sweeps_once_an_hour(engine: Engine,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    from gtm_crawler import worker

    shutdown, swept = asyncio.Event(), []
    clock = iter([10_000.0, 10_000.0, 10_100.0, 13_700.0, 13_700.0])

    async def sweep(*args: Any, **kwargs: Any) -> list[int]:
        swept.append(1)
        if len(swept) == 2:
            shutdown.set()
        return []

    monkeypatch.setattr(meta_ads, "sweep", sweep)
    monkeypatch.setattr(worker, "monotonic", lambda: next(clock))
    settings = replace(SETTINGS, worker=replace(SETTINGS.worker, poll_seconds=0.01))
    asyncio.run(worker.run_worker(settings, engine, shutdown=shutdown))
    assert swept == [1, 1]  # at 10000 and 13700, not at 10100
