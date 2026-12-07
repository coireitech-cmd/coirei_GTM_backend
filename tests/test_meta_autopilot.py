"""Autopilot: the latest brief to running ads with no person in between, and our ads vs
theirs (meta_autopilot.py)."""

import asyncio
from datetime import date
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import Engine, select, update

from gtm_crawler import meta_autopilot
from gtm_crawler.campaigns import import_campaigns
from gtm_crawler.db.models import Recommendation
from gtm_crawler.meta_ads import definition, to_csv
from gtm_crawler.meta_autopilot import clean_brief, compare, match_posters

from .test_meta_ads import SETTINGS
from .test_meta_publish import BRIEF, TRAFFIC, Graph, png, run, setup
from .test_meta_run import app


def pilot(engine: Engine, folder: Path, **cfg: Any) -> tuple[int, int, int]:
    """A company with a proposed brief and autopilot on: (org, connection, brief)."""
    org, cid, rec, _ = setup(engine, status="proposed", cfg={
        **TRAFFIC, "autopilot": True, "poster_dir": str(folder), "monthly_budget": 1500000,
        **cfg})  # fmt: skip
    return org, cid, rec


def posters(folder: Path) -> Path:
    (folder / "no-ping-pong.png").write_bytes(png(1080, 1080))
    (folder / "free.png").write_bytes(png(1200, 1200))
    (folder / "notes.txt").write_text("not a poster")
    return folder


def go(engine: Engine, org: int, graph: Graph) -> list[dict[str, Any]]:
    return asyncio.run(meta_autopilot.run_company(engine, SETTINGS, org,
                                                  httpx.MockTransport(graph)))  # fmt: skip


def brief(engine: Engine, rec: int) -> Any:
    with engine.connect() as c:
        return c.execute(select(Recommendation.status, Recommendation.decided_by,
                                Recommendation.payload).where(Recommendation.id == rec)).one()


def test_a_new_brief_is_checked_accepted_published_and_turned_on(engine: Engine,
                                                                 tmp_path: Path) -> None:
    org, cid, rec = pilot(engine, posters(tmp_path))
    graph = Graph()
    (got,) = go(engine, org, graph)
    assert got["steps"] == ["checked", "accepted", "posters", "published", "activated"], got
    row = brief(engine, rec)
    assert (row.status, row.decided_by) == ("accepted", "autopilot")
    pub = row.payload["published"]
    assert (pub["status"], pub["daily_budget"]) == ("ACTIVE", 50000)  # 1500000 / 30, in cap
    assert row.payload["autopilot"]["posters"] == {"No ping-pong": "no-ping-pong.png",
                                                   "Free plan": "free.png"}  # fmt: skip
    assert ("100", {"status": "ACTIVE"}) in [(p, b) for p, b in graph.posts()
                                              if b == {"status": "ACTIVE"}]  # fmt: skip
    # The next reasoning job's brief does not start a second campaign.
    graph = Graph()
    (again,) = go(engine, org, graph)
    assert "running" in again["note"] and graph.calls == []


def test_guards_stop_before_meta(engine: Engine, tmp_path: Path) -> None:
    for cfg, note in (({"monthly_budget": 0}, "monthly_budget"), ({"kill": True}, "kill"),
                      ({"daily_cap": 0}, "daily_cap")):  # fmt: skip
        org, _, rec = pilot(engine, posters(tmp_path), **cfg)
        graph = Graph()
        (got,) = go(engine, org, graph)
        assert note in got["note"] and graph.calls == [] and brief(engine, rec).status == "proposed"
    org, _, _ = pilot(engine, tmp_path, autopilot=False)
    assert go(engine, org, Graph()) == []


def test_no_poster_or_no_runnable_ad_says_why(engine: Engine, tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    org, _, rec = pilot(engine, empty)
    graph = Graph()
    (got,) = go(engine, org, graph)
    assert "no usable JPEG or PNG" in got["note"] and not graph.posts()
    assert brief(engine, rec).payload["autopilot"]["note"] == got["note"]
    # Every ad promises an outcome: nothing is accepted.
    org, _, rec = pilot(engine, posters(tmp_path))
    promised = {**BRIEF, "ad_sets": [{**s, "variants": [
        {**v, "headline": "90% placement rate"} for v in s["variants"]]}
        for s in BRIEF["ad_sets"]]}  # fmt: skip
    with engine.begin() as c:
        c.execute(update(Recommendation).where(Recommendation.id == rec).values(
            payload={"title": "Campaign", "key": "campaign", "brief": promised}))
    graph = Graph()
    (got,) = go(engine, org, graph)
    assert got["note"] == "no ad in the brief may run" and graph.calls == []
    assert brief(engine, rec).status == "proposed"


def test_a_published_campaign_left_paused_is_turned_on(engine: Engine, tmp_path: Path) -> None:
    org, cid, rec, poster = setup(engine, cfg={**TRAFFIC, "autopilot": True,
                                               "poster_dir": str(tmp_path),
                                               "monthly_budget": 1500000})  # fmt: skip
    run(engine, org, cid, rec, Graph(), {"No ping-pong": poster, "Free plan": poster})
    graph = Graph()
    (got,) = go(engine, org, graph)
    assert got["steps"] == ["activated"] and got["recommendation_id"] == rec
    assert brief(engine, rec).payload["published"]["status"] == "ACTIVE"


def test_clean_brief_drops_what_may_not_run() -> None:
    bad = {"headline": "Get hired fast", "primary_text": "x", "description": "", "cta": "SIGN_UP"}
    b = {**BRIEF, "test_first": "Free plan", "ad_sets": [
        {**BRIEF["ad_sets"][0], "variants": [BRIEF["ad_sets"][0]["variants"][0], bad,
                                             {**bad, "headline": "Ok", "cta": "WIN_NOW"}]},
        {**BRIEF["ad_sets"][1], "variants": [{**bad, "headline": "{name} join"}]}]}  # fmt: skip
    got, why = clean_brief(b)
    assert got is not None and [s["name"] for s in got["ad_sets"]] == ["No ping-pong"]
    assert len(got["ad_sets"][0]["variants"]) == 1 and got["test_first"] == "No ping-pong"
    assert any("promises" in w for w in why) and any("WIN_NOW" in w for w in why)
    assert any("Free plan: no variant left" == w for w in why)


def test_posters_match_ad_sets_by_file_name_then_in_turn() -> None:
    names = ["IT courses Tambaram", "CAD courses Tambaram", "IELTS_and_study_abroad"]
    assert match_posters(names, ["cad.jpg", "it-courses.png", "ielts-abroad.jpg"]) == {
        "IT courses Tambaram": "it-courses.png", "CAD courses Tambaram": "cad.jpg",
        "IELTS_and_study_abroad": "ielts-abroad.jpg"}  # fmt: skip
    assert match_posters(names, ["b.jpg", "a.jpg"]) == {
        "IT courses Tambaram": "a.jpg", "CAD courses Tambaram": "b.jpg",
        "IELTS_and_study_abroad": "a.jpg"}  # fmt: skip
    assert match_posters(names, []) == {}


def test_compare_splits_our_campaigns_from_theirs(engine: Engine, tmp_path: Path) -> None:
    org, cid, rec = pilot(engine, posters(tmp_path))
    go(engine, org, Graph())
    ours = brief(engine, rec).payload["published"]["campaign_id"]

    def day(campaign: str, spend: str, clicks: str, leads: str) -> dict[str, Any]:
        return {"campaign_id": campaign, "adset_id": "s", "ad_id": f"a{campaign}",
                "date_start": "2026-12-04", "account_currency": "INR", "impressions": "1000",
                "clicks": clicks, "inline_link_clicks": clicks, "spend": spend,
                "actions": [{"action_type": "lead", "value": leads}] if leads else []}

    rows = [day(ours, "500", "40", "5"), day("555", "900", "30", "3"), day("556", "100", "0", "")]
    import_campaigns(engine, to_csv(rows, [], "lead"), "meta-sync act_11", org,
                     definition("lead"), True)  # fmt: skip
    got = compare(engine, org, cid, date(2026, 12, 1))
    assert got["currency"] == "INR"
    assert {k: got["ours"][k] for k in ("campaigns", "spend", "clicks", "conversions")} == {
        "campaigns": 1, "spend": 500.0, "clicks": 40, "conversions": 5.0}
    assert (got["ours"]["ctr"], got["ours"]["cpc"], got["ours"]["cost_per_conversion"]) == (
        0.04, 12.5, 100.0)
    assert got["theirs"]["campaigns"] == 2 and got["theirs"]["cost_per_conversion"] == 333.3333
    api = app(engine, Graph(), org)
    assert api.get(f"/v1/companies/{org}/integrations/{cid}/compare",
                   params={"days": 400}).status_code == 200  # fmt: skip


def test_settings_take_autopilot_fields(engine: Engine, tmp_path: Path) -> None:
    org, cid, _, _ = setup(engine)
    api = app(engine, Graph(), org)
    got = api.put(f"/v1/companies/{org}/integrations/{cid}/ads-settings", json={
        "autopilot": True, "poster_dir": str(tmp_path), "monthly_budget": 1500000})
    assert got.status_code == 200, got.text
    s = got.json()["settings"]
    assert (s["autopilot"], s["poster_dir"], s["monthly_budget"]) == (True, str(tmp_path),
                                                                      1500000)  # fmt: skip
