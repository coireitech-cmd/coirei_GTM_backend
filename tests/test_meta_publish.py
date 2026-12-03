"""Publishing an accepted campaign brief to Meta, paused (meta_publish.py)."""

import asyncio
import json
import uuid
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import Engine, select

from gtm_crawler import experiments, meta_publish
from gtm_crawler.connect import store
from gtm_crawler.db.models import Recommendation
from gtm_crawler.db.store import ensure_organization

from .test_connect import S
from .test_meta_ads import SETTINGS

BRIEF = {"objective": "signups", "landing_page": "https://acme.example/signup",
         "test_first": "No ping-pong", "watch": ["ctr"],
         "audience": {"text": "Busy teams", "facts": ["f1"]},
         "angle": {"text": "No back and forth", "facts": ["f1"]},
         "ad_sets": [{"name": "No ping-pong", "angle": "time saved", "audience_note": "",
                      "variants": [{"headline": "Book without back and forth",
                                    "primary_text": "Share one link.", "description": "",
                                    "cta": "SIGN_UP", "facts": ["f1"]},
                                   {"headline": "One link, booked", "primary_text": "Pick a time.",
                                    "description": "Free plan", "cta": "LEARN_MORE",
                                    "facts": ["f1"]}]},
                     {"name": "Free plan", "angle": "start free", "audience_note": "",
                      "variants": [{"headline": "Start on the free plan",
                                    "primary_text": "No card needed.", "description": "",
                                    "cta": "SIGN_UP", "facts": ["f1"]}]}]}  # fmt: skip


def _setup(engine: Engine, status: str = "accepted", workflow: str = "campaign"
           ) -> tuple[int, int, int]:  # fmt: skip
    with engine.begin() as c:
        org = ensure_organization(c, f"pub{uuid.uuid4().hex[:8]}.com")
    (cid,) = store(engine, S, org, "meta", [{
        "account_kind": "meta_ad_account", "account_id": "act_11", "account_name": "Acme Ads",
        "token": "user-tok", "refresh": None, "expires_at": None, "scopes": ["ads_read"]}])
    (rec,) = experiments.store(engine, org, 1, [{
        "workflow": workflow, "rank": 1, "score": {}, "facts": [],
        "payload": {"title": "Campaign: No back and forth", "key": "campaign",
                    "brief": BRIEF}}])  # fmt: skip
    if status != "proposed":
        experiments.decide(engine, org, rec, "accepted", "me")
    return org, cid, rec


class Graph:
    def __init__(self, granted: tuple[str, ...] = ("ads_read", "ads_management")) -> None:
        self.granted, self.posts, self.n = granted, [], 0  # type: list[tuple[str, dict]]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer user-tok"
        path = request.url.path
        if path.endswith("/me/permissions"):
            return httpx.Response(200, json={"data": [
                {"permission": p, "status": "granted"} for p in self.granted]})
        assert request.method == "POST"
        body = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.posts.append((path.rsplit("/", 1)[-1], body))
        self.n += 1
        return httpx.Response(200, json={"id": f"{self.n}00"})


def _publish(engine: Engine, org: int, cid: int, rec: int, graph: Graph) -> dict[str, Any]:
    return asyncio.run(meta_publish.publish(
        engine, SETTINGS, org, rec, cid, page_id="p9", daily_budget=50000, country="IN",
        transport=httpx.MockTransport(graph)))  # fmt: skip


def test_an_accepted_brief_becomes_a_paused_campaign(engine: Engine) -> None:
    org, cid, rec = _setup(engine)
    graph = Graph()
    got = _publish(engine, org, cid, rec, graph)
    kinds = [k for k, _ in graph.posts]
    assert kinds == ["campaigns", "adsets", "adcreatives", "ads", "adcreatives", "ads",
                     "adsets", "adcreatives", "ads"]
    assert all(b["status"] == "PAUSED" for k, b in graph.posts if k != "adcreatives")
    camp = graph.posts[0][1]
    assert (camp["objective"], camp["daily_budget"], camp["special_ad_categories"]) == (
        "OUTCOME_TRAFFIC", "50000", "[]")
    adset = graph.posts[1][1]
    assert json.loads(adset["targeting"])["geo_locations"] == {"countries": ["IN"]}
    assert adset["optimization_goal"] == "LINK_CLICKS" and adset["campaign_id"] == "100"
    spec = json.loads(graph.posts[2][1]["object_story_spec"])
    assert spec["page_id"] == "p9"
    link = spec["link_data"]
    assert (link["link"], link["name"], link["message"], link["call_to_action"]["type"]) == (
        "https://acme.example/signup", "Book without back and forth", "Share one link.",
        "SIGN_UP")
    assert got["campaign_id"] == "100" and len(got["ads"]) == 3 and got["status"] == "PAUSED"
    # Each Meta call is timed, and the whole run from first call to paused.
    steps = got["timings"]["steps"]
    assert [t["object"] for t in steps] == ["permissions", *kinds]
    assert all(t["ms"] >= 0 for t in steps) and got["timings"]["total_ms"] >= max(
        t["ms"] for t in steps)
    with engine.connect() as c:
        stored = c.execute(select(Recommendation.payload).where(Recommendation.id == rec)
                           ).scalar_one()  # fmt: skip
    assert stored["published"]["campaign_id"] == "100"


def test_only_an_accepted_campaign_brief_is_published(engine: Engine) -> None:
    for status, workflow in (("proposed", "campaign"), ("accepted", "copy")):
        org, cid, rec = _setup(engine, status, workflow)
        graph = Graph()
        with pytest.raises(meta_publish.PublishError):
            _publish(engine, org, cid, rec, graph)
        assert graph.posts == []


def test_without_ads_management_nothing_is_created(engine: Engine) -> None:
    org, cid, rec = _setup(engine)
    graph = Graph(granted=("ads_read",))
    with pytest.raises(meta_publish.PublishError, match="ads_management"):
        _publish(engine, org, cid, rec, graph)
    assert graph.posts == []


def test_a_brief_is_published_once(engine: Engine) -> None:
    org, cid, rec = _setup(engine)
    _publish(engine, org, cid, rec, Graph())
    graph = Graph()
    with pytest.raises(meta_publish.PublishError, match="already"):
        _publish(engine, org, cid, rec, graph)
    assert graph.posts == []


def test_another_companys_connection_is_refused(engine: Engine) -> None:
    org, _, rec = _setup(engine)
    _, other_cid, _ = _setup(engine)
    graph = Graph()
    with pytest.raises(meta_publish.PublishError):
        _publish(engine, org, other_cid, rec, graph)
    assert graph.posts == []


def test_the_publish_route_refuses_what_publish_refuses(engine: Engine) -> None:
    from fastapi.testclient import TestClient

    from gtm_crawler.api import create_app

    org, cid, rec = _setup(engine, status="proposed")
    api = TestClient(create_app(SETTINGS, engine))
    got = api.post(f"/v1/companies/{org}/recommendations/{rec}/publish",
                   json={"connection_id": cid, "page_id": "p9", "daily_budget": 50000,
                         "country": "IN"})  # fmt: skip
    assert got.status_code == 409 and "accepted" in got.json()["detail"]
    assert api.post(f"/v1/companies/{org}/recommendations/{rec}/publish",
                    json={"connection_id": cid}).status_code == 422
