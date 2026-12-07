"""Running a client's Meta ads: System User token, settings, posters, publish, activate,
kill and Instant Form leads (meta_run.py)."""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, update

from gtm_crawler import meta_ads, meta_run
from gtm_crawler.db.models import MetaLead, MetaWrite, Recommendation, SocialConnection
from gtm_crawler.db.store import ensure_organization
from gtm_crawler.jobs import JobStore

from .test_meta_ads import SETTINGS
from .test_meta_publish import FORM, TRAFFIC, Graph, png, setup

TOKEN = "sys-tok-0123456789abcdef"  # noqa: S105


def app(engine: Engine, graph: Graph, *orgs: int) -> TestClient:
    a = FastAPI()

    def company(company_id: int) -> None:
        if company_id not in orgs:
            raise HTTPException(404, "no company")

    meta_run.add_meta_run_routes(a, SETTINGS, engine, [], company, httpx.MockTransport(graph))
    return TestClient(a)


def test_a_system_user_token_connects_the_ad_account(engine: Engine) -> None:
    with engine.begin() as c:
        org = ensure_organization(c, f"tok{uuid.uuid4().hex[:8]}.com")
    graph = Graph(granted=("ads_read", "ads_management", "leads_retrieval"))
    api = app(engine, graph, org)
    got = api.post(f"/v1/companies/{org}/integrations/meta/token",
                   json={"token": TOKEN, "ad_account_id": "11"})  # fmt: skip
    assert got.status_code == 201, got.text
    body = got.json()
    assert (body["ad_account"], body["name"], body["currency"]) == ("act_11", "Acme Ads", "INR")
    assert "pages_manage_ads" in body["missing_for_instant_forms"]
    assert "leads_retrieval" not in body["missing_for_instant_forms"]
    assert TOKEN not in got.text
    with engine.connect() as c:
        row = c.execute(select(SocialConnection.__table__).where(
            SocialConnection.id == body["connection_id"])).one()
    assert (row.account_kind, row.account_id, row.expires_at) == ("meta_ad_account", "act_11",
                                                                  None)
    assert TOKEN.encode() not in row.token_enc
    # Without ads_management nothing is kept.
    graph = Graph(granted=("ads_read",))
    got = app(engine, graph, org).post(f"/v1/companies/{org}/integrations/meta/token",
                                       json={"token": TOKEN, "ad_account_id": "act_12"})
    assert got.status_code == 409 and "ads_management" in got.json()["detail"]


def test_settings_change_only_what_is_sent_and_pages_are_checked(engine: Engine) -> None:
    org, cid, _, _ = setup(engine)
    graph = Graph()
    api = app(engine, graph, org)
    url = f"/v1/companies/{org}/integrations/{cid}/ads-settings"
    got = api.put(url, json={"lead_mode": "instant_form", "custom_locations": [
        {"lat": 12.92, "lng": 80.12, "radius_km": 12}],
        "lead_form": {"privacy_url": "https://acme.example/privacy"}})
    assert got.status_code == 200, got.text
    s = got.json()["settings"]
    assert (s["page_id"], s["lead_mode"], s["daily_cap"], s["countries"]) == (
        "p9", "instant_form", 100000, ["IN"])
    assert s["lead_form"] == {"privacy_url": "https://acme.example/privacy"}
    assert not graph.calls  # no Page or Pixel sent: nothing to check at Meta
    assert api.put(url, json={"page_id": "p404"}).status_code == 409
    assert api.put(url, json={"pixel_id": "px1"}).status_code == 200
    assert api.put(url, json={"age_min": 40, "age_max": 30}).status_code == 422
    assert api.put(url, json={"special_ad_categories": ["CREDIT"]}).status_code == 422
    thanks = {"title": "Seat requested", "body": "See the agenda next.", "button_text": "Agenda"}
    form = {"privacy_url": "https://acme.example/privacy", "thank_you": thanks}
    got = api.put(url, json={"lead_form": form})
    assert got.json()["settings"]["lead_form"]["thank_you"] == thanks
    long = {**form, "thank_you": {**thanks, "button_text": "x" * 31}}
    assert api.put(url, json={"lead_form": long}).status_code == 422
    assert api.put(url, json={"custom_locations": [{"lat": 1, "lng": 1,
                                                    "radius_km": 500}]}).status_code == 422
    assert api.get(url).json()["settings"]["pixel_id"] == "px1"
    dt = {"include": [{"id": "6003", "name": "AutoCAD", "type": "interests"}],
          "exclude": [{"id": "602", "type": "interests"}]}
    got = api.put(url, json={"detailed_targeting": dt})
    assert got.status_code == 200, got.text
    assert got.json()["settings"]["detailed_targeting"]["include"][0]["id"] == "6003"
    assert api.put(url, json={"detailed_targeting": {"include": [
        {"id": "1", "type": "religion"}]}}).status_code == 422
    # Meta allows no exclusions under a special ad category.
    assert api.put(url, json={"special_ad_categories": ["EMPLOYMENT"]}).status_code == 422
    assert api.put(url, json={"detailed_targeting": {}}).status_code == 200
    assert api.put(url, json={"special_ad_categories": ["EMPLOYMENT"]}).status_code == 200
    assert api.put(url, json={"detailed_targeting": dt}).status_code == 422
    found = api.get(f"/v1/companies/{org}/integrations/{cid}/targeting-search",
                    params={"q": "autocad", "type": "interests"})  # fmt: skip
    assert found.status_code == 200, found.text
    assert found.json()["items"][0] == {
        "id": "6003", "name": "AutoCAD", "type": "interests", "path": ["Interests", "Software"],
        "audience_size_lower_bound": 100, "audience_size_upper_bound": 200}
    ((_, q),) = [(p, q) for p, q in graph.gets if p.endswith("targetingsearch")]
    assert (q["q"], q["limit_type"]) == ("autocad", "interests")
    assert api.get(f"/v1/companies/{org}/integrations/{cid}/meta-assets").json()["pages"] == [
        {"id": "p9", "name": "Acme"}]


def test_posters_are_jpeg_or_png_of_a_usable_size(engine: Engine) -> None:
    org, _, _, _ = setup(engine)
    api = app(engine, Graph(), org)
    url = f"/v1/companies/{org}/creatives"
    got = api.post(url, params={"filename": "story.png"}, content=png(1080, 1920))
    assert got.status_code == 201 and got.json()["shape"] == "9:16"
    assert "warning" not in got.json()
    assert api.post(url, params={"filename": "odd.png"},
                    content=png(1000, 700)).json()["warning"]  # fmt: skip
    assert api.post(url, params={"filename": "x.gif"}, content=b"GIF89a....").status_code == 415
    assert api.post(url, params={"filename": "s.png"}, content=png(200, 200)).status_code == 415
    jpeg = (b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
            b"\xff\xc0\x00\x11\x08\x05\x00\x04\x00\x03\x01\x22\x00\x02\x11\x01\x03\x11\x01")
    got = api.post(url, params={"filename": "p.jpg"}, content=jpeg)
    assert got.status_code == 201, got.text
    assert (got.json()["mime"], got.json()["width"], got.json()["height"]) == (
        "image/jpeg", 1024, 1280)
    assert got.json()["shape"] == "4:5"
    assert len(api.get(url).json()["creatives"]) == 4


def _published(engine: Engine, cfg: dict[str, Any] = TRAFFIC
               ) -> tuple[int, int, int, TestClient, Graph]:  # fmt: skip
    org, cid, rec, poster = setup(engine, cfg=cfg)
    graph = Graph()
    api = app(engine, graph, org)
    got = api.post(f"/v1/companies/{org}/recommendations/{rec}/publish", json={
        "connection_id": cid, "daily_budget": 50000,
        "posters": {"No ping-pong": poster, "Free plan": poster}})
    assert got.status_code == 200, got.text
    graph.calls.clear()
    return org, cid, rec, api, graph


def test_activate_turns_ads_then_campaign_on_and_kill_pauses_it(engine: Engine) -> None:
    org, cid, rec, api, graph = _published(engine)
    got = api.post(f"/v1/companies/{org}/recommendations/{rec}/activate")
    assert got.status_code == 200, got.text
    assert got.json()["status"] == "ACTIVE"
    sets = [(p, b["status"]) for m, p, b, _ in graph.calls if m == "POST"]
    assert all(s == "ACTIVE" for _, s in sets) and len(sets) == 3 + 2 + 1
    assert sets[-1][0] == "100"  # the campaign last
    # Activated once.
    assert api.post(f"/v1/companies/{org}/recommendations/{rec}/activate").status_code == 409
    graph.calls.clear()
    got = api.post(f"/v1/companies/{org}/integrations/{cid}/kill").json()
    assert got == {"kill": True, "paused": ["100"], "failed": []}
    assert [(p, b) for m, p, b, _ in graph.calls if m == "POST"] == [("100",
                                                                     {"status": "PAUSED"})]
    with engine.connect() as c:
        actors = [r.actor for r in c.execute(select(MetaWrite.actor).where(
            MetaWrite.connection_id == cid).order_by(MetaWrite.id))]
    assert actors.count("api:activate") == 6 and actors[-1] == "api:kill"
    # The switch stays on: nothing is activated or published until it is turned off.
    assert api.post(f"/v1/companies/{org}/recommendations/{rec}/activate").status_code == 409
    url = f"/v1/companies/{org}/integrations/{cid}/ads-settings"
    assert api.get(url).json()["settings"]["kill"] is True
    api.put(url, json={"kill": False})
    assert api.post(f"/v1/companies/{org}/recommendations/{rec}/activate").status_code == 200


def test_activate_refuses_a_budget_over_the_cap(engine: Engine) -> None:
    org, cid, rec, api, graph = _published(engine)
    api.put(f"/v1/companies/{org}/integrations/{cid}/ads-settings", json={"daily_cap": 100})
    got = api.post(f"/v1/companies/{org}/recommendations/{rec}/activate")
    assert got.status_code == 409 and "cap" in got.json()["detail"]
    assert graph.calls == []


def test_instant_form_leads_are_kept_encrypted_and_shown_to_the_company(engine: Engine) -> None:
    org, cid, rec, api, graph = _published(engine, FORM)
    graph.leads = [{"id": "L1", "created_time": "2026-12-03T10:00:00+0000", "ad_id": "a1",
                    "campaign_id": "100", "field_data": [
                        {"name": "full_name", "values": ["Asha R"]},
                        {"name": "phone_number", "values": ["+919800000000"]}]}]
    url = f"/v1/companies/{org}/integrations/{cid}/leads"
    got = api.get(url).json()
    assert got["pulled"]["new"] == 1 and not got["pulled"]["notes"]
    (lead,) = got["leads"]
    assert lead["fields"] == {"full_name": "Asha R", "phone_number": "+919800000000"}
    assert lead["form_id"] == got["pulled"]["forms"][0]
    assert api.get(url).json()["pulled"]["new"] == 0  # read again: kept once
    with engine.connect() as c:
        blob = c.execute(select(MetaLead.fields_enc).where(MetaLead.lead_id == "L1")).scalar()
    assert blob is not None and b"Asha" not in blob
    # Another company sees nothing of it.
    other, _, _, _ = setup(engine)
    assert app(engine, Graph(), other).get(url).status_code == 404
    assert json.dumps(got).count("Asha") == 1


def test_pull_leads_says_when_it_failed(engine: Engine) -> None:
    org, _, _, _, graph = _published(engine, FORM)
    pull = lambda g: asyncio.run(meta_ads._pull_leads(  # noqa: E731
        engine, SETTINGS, org, httpx.MockTransport(g)))
    assert pull(graph) is True
    graph.fail = "leads"
    assert pull(graph) is False


def test_leads_are_forgotten_after_90_days(engine: Engine) -> None:
    org, cid, rec, api, graph = _published(engine, FORM)
    graph.leads = [{"id": f"old{uuid.uuid4().hex[:6]}", "created_time": "2020-01-01T00:00:00+0000",
                    "field_data": []},
                   {"id": f"new{uuid.uuid4().hex[:6]}",
                    "created_time": "2099-01-01T00:00:00+0000", "field_data": []}]
    api.get(f"/v1/companies/{org}/integrations/{cid}/leads")
    assert meta_run.prune_leads(engine) >= 1
    left = [x["lead_id"][:3] for x in api.get(f"/v1/companies/{org}/integrations/{cid}/leads",
                                              params={"refresh": False}).json()["leads"]]
    assert left == ["new"]


def test_leads_download_as_csv(engine: Engine) -> None:
    org, cid, rec, api, graph = _published(engine, FORM)
    graph.leads = [{"id": f"c{uuid.uuid4().hex[:6]}", "created_time": "2026-12-03T10:00:00+0000",
                    "campaign_id": "100", "ad_id": "a1", "field_data": [
                        {"name": "full_name", "values": ["Asha R"]},
                        {"name": "course", "values": ["Data science"]}]}]
    got = api.get(f"/v1/companies/{org}/integrations/{cid}/leads", params={"format": "csv"})
    assert got.status_code == 200 and got.headers["content-type"].startswith("text/csv")
    assert got.text.splitlines() == ["created_time,campaign_id,ad_id,full_name,course",
                                     "2026-12-03T10:00:00+00:00,100,a1,Asha R,Data science"]


class Synced(Graph):
    """Meta while our campaign runs: its Insights rows (none yet), the Instant Form's leads."""

    insights: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/", 2)[-1]
        if request.method == "GET" and path.split("/")[-1] in ("insights", "ads"):
            self.gets.append((path, dict(request.url.params)))
            return httpx.Response(200, json={"data": self.insights if path.endswith(
                "insights") else []})  # fmt: skip
        return super().__call__(request)


def test_a_running_campaign_is_watched_hourly_through_today_with_its_leads(
        engine: Engine) -> None:
    org, cid, rec, api, graph = _published(engine, FORM)
    assert api.post(f"/v1/companies/{org}/recommendations/{rec}/activate").status_code == 200
    graph.__class__ = Synced
    graph.leads = [{"id": f"w{uuid.uuid4().hex[:6]}", "created_time": "2026-12-03T10:00:00+0000",
                    "field_data": [{"name": "full_name", "values": ["Asha R"]}]}]
    now = datetime(2026, 12, 3, 14, tzinfo=UTC)

    def sweep(at: datetime) -> None:
        asyncio.run(meta_ads.sweep(engine, SETTINGS, JobStore(engine), at,
                                   httpx.MockTransport(graph)))  # fmt: skip

    sweep(now)
    windows = [json.loads(q["time_range"]) for p, q in graph.gets if p.endswith("insights")]
    assert windows and windows[-1]["until"] == "2026-12-03"  # today, as it runs
    leads = api.get(f"/v1/companies/{org}/integrations/{cid}/leads",
                    params={"refresh": False}).json()["leads"]  # fmt: skip
    assert [x["fields"] for x in leads] == [{"full_name": "Asha R"}]  # pulled by the sweep
    sweep(now + timedelta(hours=1))  # an hour later: synced again
    assert len([p for p, _ in graph.gets if p.endswith("insights")]) == len(windows) + 1


def test_the_monitor_prints_each_running_campaigns_numbers(
        engine: Engine, capsys: Any) -> None:  # fmt: skip
    org, cid, rec, api, graph = _published(engine, FORM)
    assert api.post(f"/v1/companies/{org}/recommendations/{rec}/activate").status_code == 200
    with engine.begin() as c:
        camp = c.execute(select(Recommendation.payload).where(Recommendation.id == rec)
                         ).scalar_one()["published"]["campaign_id"]  # fmt: skip
        c.execute(update(SocialConnection).where(SocialConnection.id == cid)
                  .values(conversion_event="onsite_conversion.lead_grouped"))  # fmt: skip
    meta_run.save_settings(engine, org, cid, {"daily_cap": 50000})  # the budget: no room
    graph.__class__ = Synced
    day = {"campaign_id": camp, "adset_id": "s1", "date_start": "2026-12-03",
           "date_stop": "2026-12-03", "clicks": "9", "frequency": "1.1",
           "account_currency": "INR"}  # fmt: skip
    graph.insights = [  # type: ignore[attr-defined]
        {**day, "ad_id": "a1", "impressions": "200", "inline_link_clicks": "3",
         "spend": "6.00", "reach": "150",
         "actions": [{"action_type": "onsite_conversion.lead_grouped", "value": "2"}]},
        {**day, "ad_id": "a2", "impressions": "82", "inline_link_clicks": "1",
         "spend": "1.62", "reach": "60"}]  # fmt: skip
    asyncio.run(meta_ads.sweep(engine, SETTINGS, JobStore(engine),
                               datetime(2026, 12, 3, 14, tzinfo=UTC),
                               httpx.MockTransport(graph)))  # fmt: skip
    rows = [line.split() for line in capsys.readouterr().out.splitlines()]
    # Spend, shown, reached, link clicks, leads (the chosen conversion), cost per lead.
    assert ["2026-12-03", "7.62", "282", "210", "4", "2", "3.81"] in rows
    assert ["Total", "7.62", "282", "-", "4", "2", "3.81"] in rows
    text = "\n".join(" ".join(r) for r in rows)
    # Why the optimizer can or cannot act on it, from what we know without asking Meta.
    assert "raise the budget: no, the budget 500.00/day is at the cap 500.00" in text
    assert "target cost per lead: not set" in text
    assert ("compare results: no, 4 link clicks and 2 leads so far; it needs 10+ of each "
            "in two 14-day periods") in text
    assert "auto-apply: on" in text
    # A minute later (a restarted worker): nothing due, the numbers shown again anyway.
    asyncio.run(meta_ads.sweep(engine, SETTINGS, JobStore(engine),
                               datetime(2026, 12, 3, 14, 1, tzinfo=UTC),
                               httpx.MockTransport(graph)))  # fmt: skip
    assert "Can the optimizer act?" in capsys.readouterr().out


def test_a_person_edits_the_brief_before_it_is_published(engine: Engine) -> None:
    org, cid, rec, poster = setup(engine)
    api = app(engine, Graph(), org)
    url = f"/v1/companies/{org}/recommendations/{rec}/brief"
    edit = {"edited_by": "raj", "landing_page": "https://acme.example/courses",
            "ad_sets": [{"name": "Weekend batch", "interests": ["AutoCAD"], "variants": [
                {"headline": "Weekend classes in Tambaram", "primary_text": "Join this month.",
                 "cta": "sign_up"}]}]}
    got = api.put(url, json=edit)
    assert got.status_code == 200, got.text
    brief = got.json()
    assert brief["landing_page"] == "https://acme.example/courses"
    assert brief["test_first"] == "Weekend batch" and brief["edited_by"] == "raj"
    (v,) = brief["ad_sets"][0]["variants"]
    assert (v["cta"], v["edited_by"]) == ("SIGN_UP", "raj")
    assert brief["ad_sets"][0]["interests"] == ["AutoCAD"]
    with engine.connect() as c:
        payload = c.execute(select(Recommendation.payload).where(Recommendation.id == rec)
                            ).scalar_one()  # fmt: skip
    assert payload["brief_original"]["ad_sets"][0]["name"] == "No ping-pong"
    # Meta's limits, CTAs and placeholders are checked; nothing is half saved.
    for bad, code in (({"headline": "x" * 41}, 422), ({"cta": "CALL_ME"}, 409),
                      ({"primary_text": "Hi {name}"}, 409)):
        body = json.loads(json.dumps(edit))
        body["ad_sets"][0]["variants"][0].update(bad)
        assert api.put(url, json=body).status_code == code
    many = json.loads(json.dumps(edit))
    many["ad_sets"][0]["interests"] = ["a", "b", "c", "d", "e", "f"]
    assert api.put(url, json=many).status_code == 422
    dup = {**edit, "ad_sets": edit["ad_sets"] * 2}
    assert api.put(url, json=dup).status_code == 409
    # The edited brief publishes with its own names.
    got = api.post(f"/v1/companies/{org}/recommendations/{rec}/publish", json={
        "connection_id": cid, "daily_budget": 50000, "posters": {"Weekend batch": poster}})
    assert got.status_code == 200, got.text
    assert api.put(url, json=edit).status_code == 409  # published: change it in Meta


def test_brief_edit_keeps_experiment_fields(engine: Engine) -> None:
    org, _, rec, _ = setup(engine)
    api = app(engine, Graph(), org)
    url = f"/v1/companies/{org}/recommendations/{rec}/brief"
    geo = {"cities": [{"key": "1"}], "location_types": ["home"]}
    exp = {"spend_cap": 150000, "locales": [1001, 75], "area_field": "area",
           "outside": "Outside Chennai"}
    edit = {"edited_by": "raj", "experiment": exp, "ad_sets": [{
        "name": "S2-A", "geo": geo, "stage": 2, "daily_budget": 20000,
        "start_time": "2026-12-08T10:00:00+05:30", "end_time": "2026-12-10T10:00:00+05:30",
        "variants": [{"headline": "AI Twin Workshop", "primary_text": "Build yours.",
                      "cta": "SIGN_UP"}]}]}  # fmt: skip
    got = api.put(url, json=edit)
    assert got.status_code == 200, got.text
    brief = got.json()
    s = brief["ad_sets"][0]
    assert brief["experiment"] == {**exp, "meta_spend_cap": None}
    assert (s["geo"], s["stage"], s["daily_budget"]) == (geo, 2, 20000)
    assert datetime.fromisoformat(s["start_time"]) == datetime(2026, 12, 8, 4, 30, tzinfo=UTC)
    assert datetime.fromisoformat(s["end_time"]) == datetime(2026, 12, 10, 4, 30, tzinfo=UTC)
    bad = json.loads(json.dumps(edit))
    bad["ad_sets"][0]["stage"] = 3
    assert api.put(url, json=bad).status_code == 422
    naive = json.loads(json.dumps(edit))
    naive["ad_sets"][0]["end_time"] = "2026-12-10T10:00:00"  # which zone? refused
    assert api.put(url, json=naive).status_code == 422
    capped = {**edit, "experiment": {**exp, "meta_spend_cap": 500000}}
    assert api.put(url, json=capped).json()["experiment"]["meta_spend_cap"] == 500000
    five = {**edit, "ad_sets": [{**edit["ad_sets"][0], "name": f"S{n}"} for n in range(5)]}
    assert api.put(url, json=five).status_code == 200  # an experiment holds more sets
    assert api.put(url, json={**five, "experiment": None}).status_code == 422
    plain = {"edited_by": "raj", "ad_sets": [{"name": "Plain", "variants": edit["ad_sets"][0][
        "variants"]}]}
    s = api.put(url, json=plain).json()["ad_sets"][0]
    assert not {"geo", "stage", "daily_budget", "start_time", "end_time"} & set(s)


class Live(Graph):
    """Graph answering the campaign's live reads."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/", 2)[-1]
        if request.method == "GET" and path == "200":
            return httpx.Response(200, json={"name": "GTM", "effective_status": "ACTIVE",
                                             "daily_budget": "50000"})  # fmt: skip
        if request.method == "GET" and path == "200/adsets":
            return httpx.Response(200, json={"data": [{"id": "s1", "name": "A",
                                                       "effective_status": "ACTIVE",
                                                       "learning_stage_info": {
                                                           "status": "LEARNING"}}]})
        if request.method == "GET" and path == "200/ads":
            return httpx.Response(200, json={"data": [
                {"id": "a1", "name": "A · 1", "effective_status": "ACTIVE"},
                {"id": "a2", "name": "A · 2", "effective_status": "DISAPPROVED",
                 "ad_review_feedback": {"global": {"Personal attributes": "..."}}}]})
        if request.method == "GET" and path == "200/insights":
            return httpx.Response(200, json={"data": [{
                "spend": "250.50", "impressions": "12000", "reach": "9000",
                "inline_link_clicks": "180", "ctr": "1.9", "cpm": "20.8",
                "actions": [{"action_type": "lead", "value": "5"},
                            {"action_type": "onsite_conversion.lead_grouped",
                             "value": "5"}]}]})
        return super().__call__(request)


def test_status_shows_review_problems_learning_and_cost_per_lead(engine: Engine) -> None:
    org, cid, rec, poster = setup(engine, cfg=FORM)
    graph = Live()
    api = app(engine, graph, org)
    api.post(f"/v1/companies/{org}/recommendations/{rec}/publish", json={
        "connection_id": cid, "daily_budget": 50000,
        "posters": {"No ping-pong": poster, "Free plan": poster}})
    got = api.get(f"/v1/companies/{org}/recommendations/{rec}/meta-status")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["campaign"]["status"] == "ACTIVE" and body["ad_sets"][0]["learning"] == "LEARNING"
    assert [p["id"] for p in body["problems"]] == ["a2"]
    r = body["results"]
    assert (r["spend"], r["leads"], r["cost_per_lead"], r["link_clicks"]) == (250.5, 5, 50.1,
                                                                               180)
    other = setup(engine)[2]
    assert api.get(f"/v1/companies/{org}/recommendations/{other}/meta-status"
                   ).status_code in (404, 409)  # fmt: skip
