"""Publishing an accepted campaign brief to Meta, paused (meta_publish.py), as the
connection's ads settings say, with the company's posters; every write audited."""

import asyncio
import json
import struct
import uuid
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import Engine, select

from gtm_crawler import creatives, experiments, meta_publish
from gtm_crawler.connect import store
from gtm_crawler.db.models import CreativeAsset, MetaWrite, Recommendation
from gtm_crawler.db.store import ensure_organization
from gtm_crawler.meta_run import save_settings
from gtm_crawler.rawstore import make_rawstore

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
                                    "description": "Free plan", "cta": "BOOK_NOW",
                                    "facts": ["f1"]}]},
                     {"name": "Free plan", "angle": "start free", "audience_note": "",
                      "variants": [{"headline": "Start on the free plan",
                                    "primary_text": "No card needed.", "description": "",
                                    "cta": "SIGN_UP", "facts": ["f1"]}]}]}  # fmt: skip
TRAFFIC = {"page_id": "p9", "lead_mode": "traffic", "countries": ["in"], "daily_cap": 100000}
FORM = {**TRAFFIC, "lead_mode": "instant_form", "countries": [],
        "custom_locations": [{"lat": 12.92, "lng": 80.12, "radius_km": 12}],
        "age_min": 18, "age_max": 35,
        "lead_form": {"privacy_url": "https://acme.example/privacy",
                      "questions": [{"type": "FULL_NAME"}, {"type": "PHONE"}]}}  # fmt: skip


def png(w: int = 1080, h: int = 1080) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", w, h) + \
        b"\x08\x02\x00\x00\x00" + b"\x00" * 4  # fmt: skip


def setup(engine: Engine, status: str = "accepted", workflow: str = "campaign",
          cfg: dict[str, Any] | None = TRAFFIC,
          brief: dict[str, Any] = BRIEF) -> tuple[int, int, int, int]:  # fmt: skip
    """(org, connection, recommendation, poster)."""
    with engine.begin() as c:
        org = ensure_organization(c, f"pub{uuid.uuid4().hex[:8]}.com")
    (cid,) = store(engine, S, org, "meta", [{
        "account_kind": "meta_ad_account", "account_id": "act_11", "account_name": "Acme Ads",
        "token": "sys-tok-0123456789abcdef", "refresh": None, "expires_at": None,
        "scopes": ["ads_read"]}])  # fmt: skip
    (rec,) = experiments.store(engine, org, 1, [{
        "workflow": workflow, "rank": 1, "score": {}, "facts": [],
        "payload": {"title": "Campaign: No back and forth", "key": "campaign",
                    "brief": brief}}])  # fmt: skip
    if status != "proposed":
        experiments.decide(engine, org, rec, "accepted", "me")
    if cfg is not None:
        save_settings(engine, org, cid, json.loads(json.dumps(cfg)))
    poster = creatives.add(engine, make_rawstore(SETTINGS.rawstore), org, "a.png", png())
    return org, cid, rec, poster["id"]


class Graph:
    """A fake Graph API: what was asked, in order, with the token used."""

    def __init__(self, granted: tuple[str, ...] = ("ads_read", "ads_management"),
                 fail: str | None = None, interests: dict[str, list[Any]] | None = None,
                 invalid: frozenset[str] = frozenset(),
                 estimate: Any = lambda spec: 50000) -> None:  # fmt: skip
        self.granted, self.fail = granted, fail
        self.interests, self.invalid, self.estimate = interests or {}, invalid, estimate
        self.gets: list[tuple[str, dict[str, str]]] = []
        self.calls: list[tuple[str, str, dict[str, str], str]] = []
        self.n = 0
        self.leads: list[dict[str, Any]] = []

    def posts(self) -> list[tuple[str, dict[str, str]]]:
        return [(p.rsplit("/", 1)[-1], b) for m, p, b, _ in self.calls if m == "POST"]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        token = request.headers["authorization"].removeprefix("Bearer ")
        path = request.url.path.split("/", 2)[-1]
        body = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.calls.append((request.method, path, body, token))
        if self.fail and path.endswith(self.fail):
            return httpx.Response(400, json={"error": {"message": "nope"}})
        if path == "me/permissions":
            return httpx.Response(200, json={"data": [
                {"permission": p, "status": "granted"} for p in self.granted]})
        if request.method == "GET":
            q = dict(request.url.params)
            self.gets.append((path, q))
            if path == "search" and q["type"] == "adinterest":
                return httpx.Response(200, json={"data": self.interests.get(q["q"], [])})
            if path == "search" and q["type"] == "adinterestvalid":
                return httpx.Response(200, json={"data": [
                    {"id": int(i), "valid": i not in self.invalid}
                    for i in json.loads(q["interest_fbid_list"])]})
            if path.endswith("delivery_estimate"):
                low = self.estimate(json.loads(q["targeting_spec"]))
                return httpx.Response(200, json={"data": [
                    {"estimate_mau_lower_bound": low, "estimate_ready": True}]})
            if path.endswith("targetingsearch"):
                return httpx.Response(200, json={"data": [
                    {"id": "6003", "name": "AutoCAD", "type": "interests",
                     "path": ["Interests", "Software"], "audience_size_lower_bound": 100,
                     "audience_size_upper_bound": 200}]})
            if path == "act_11":
                return httpx.Response(200, json={"name": "Acme Ads", "currency": "INR",
                                                 "account_status": 1})  # fmt: skip
            if path == "p9":
                return httpx.Response(200, json={"access_token": "page-tok"})
            if path.endswith("promote_pages"):
                return httpx.Response(200, json={"data": [{"id": "p9", "name": "Acme"}]})
            if path.endswith("adspixels"):
                return httpx.Response(200, json={"data": [{"id": "px1", "name": "Px"}]})
            if path.endswith("/leads"):
                assert token == "page-tok"  # noqa: S105
                return httpx.Response(200, json={"data": self.leads})
            raise AssertionError(path)
        if path.endswith("adimages"):
            return httpx.Response(200, json={"images": {"a.png": {"hash": "h1"}}})
        if path.endswith("leadgen_forms"):
            assert token == "page-tok"  # noqa: S105
        self.n += 1
        return httpx.Response(200, json={"id": f"{self.n}00"})


def run(engine: Engine, org: int, cid: int, rec: int, graph: Graph,
        posters: dict[str, int], budget: int = 50000) -> dict[str, Any]:  # fmt: skip
    return asyncio.run(meta_publish.publish(engine, SETTINGS, org, rec, cid, budget, posters,
                                            transport=httpx.MockTransport(graph)))


def test_an_accepted_brief_becomes_a_paused_traffic_campaign(engine: Engine) -> None:
    org, cid, rec, poster = setup(engine)
    graph = Graph()
    got = run(engine, org, cid, rec, graph, {"No ping-pong": poster, "Free plan": poster})
    kinds = [k for k, _ in graph.posts()]
    # The poster is uploaded once to the ad account, then reused by its hash.
    assert kinds == ["campaigns", "adsets", "adimages", "adcreatives", "ads", "adcreatives",
                     "ads", "adsets", "adcreatives", "ads"]
    posts = graph.posts()
    assert all(b["status"] == "PAUSED" for k, b in posts if k in ("campaigns", "adsets", "ads"))
    camp = posts[0][1]
    assert (camp["objective"], camp["daily_budget"], camp["special_ad_categories"]) == (
        "OUTCOME_TRAFFIC", "50000", "[]")
    adset = posts[1][1]
    target = json.loads(adset["targeting"])
    assert target["geo_locations"] == {"countries": ["IN"]}
    assert target["targeting_automation"] == {"advantage_audience": 0}
    assert "flexible_spec" not in target and "exclusions" not in target
    assert not [p for p, _ in graph.gets if p == "search" or p.endswith("delivery_estimate")]
    assert adset["optimization_goal"] == "LINK_CLICKS" and "promoted_object" not in adset
    spec = json.loads(posts[3][1]["object_story_spec"])
    link = spec["link_data"]
    assert spec["page_id"] == "p9" and link["image_hash"] == "h1"
    assert link["call_to_action"] == {"type": "SIGN_UP",
                                      "value": {"link": "https://acme.example/signup"}}
    assert got["campaign_id"] == "100" and len(got["ads"]) == 3 and got["status"] == "PAUSED"
    assert got["connection_id"] == cid and got["daily_budget"] == 50000
    with engine.connect() as c:
        stored = c.execute(select(Recommendation.payload).where(Recommendation.id == rec)
                           ).scalar_one()  # fmt: skip
        hashes = c.execute(select(CreativeAsset.image_hashes).where(
            CreativeAsset.id == poster)).scalar_one()
        audit = c.execute(select(MetaWrite).where(MetaWrite.connection_id == cid)
                          .order_by(MetaWrite.id)).all()  # fmt: skip
    assert stored["published"]["campaign_id"] == "100" and hashes == {"act_11": "h1"}
    # Every write is audited, by whom, without the token or the image bytes.
    assert len(audit) == len(posts) and all(a.ok and a.actor == "api:publish" for a in audit)
    assert all(a.recommendation_id == rec and a.organization_id == org for a in audit)
    text = json.dumps([[a.request, a.response] for a in audit])
    assert "sys-tok" not in text and audit[2].request["bytes"].startswith("<")


def test_instant_form_targets_a_radius_and_opens_the_form(engine: Engine) -> None:
    org, cid, rec, poster = setup(engine, cfg=FORM)
    graph = Graph()
    got = run(engine, org, cid, rec, graph, {"No ping-pong": poster, "Free plan/1": poster})
    form = [(b, t) for m, p, b, t in graph.calls if p == "p9/leadgen_forms"]
    assert len(form) == 1 and form[0][1] == "page-tok"
    assert json.loads(form[0][0]["privacy_policy"])["url"] == "https://acme.example/privacy"
    assert json.loads(form[0][0]["questions"]) == [{"type": "FULL_NAME"}, {"type": "PHONE"}]
    # Its last screen sends whoever signed up on to the landing page.
    thanks = json.loads(form[0][0]["thank_you_page"])
    assert (thanks["button_type"], thanks["website_url"]) == ("VIEW_WEBSITE",
                                                             "https://acme.example/signup")
    assert thanks["title"] and thanks["body"] and thanks["button_text"]
    posts = dict(graph.posts()[1:3])  # campaigns, adsets
    assert posts["campaigns"]["objective"] == "OUTCOME_LEADS"
    adset = posts["adsets"]
    assert (adset["optimization_goal"], adset["destination_type"]) == ("LEAD_GENERATION",
                                                                       "ON_AD")
    assert json.loads(adset["promoted_object"]) == {"page_id": "p9"}
    target = json.loads(adset["targeting"])
    assert target["geo_locations"] == {"custom_locations": [
        {"latitude": 12.92, "longitude": 80.12, "radius": 12, "distance_unit": "kilometer"}]}
    assert (target["age_min"], target["age_max"]) == (18, 35)
    ctas = [json.loads(b["object_story_spec"])["link_data"]["call_to_action"]
            for k, b in graph.posts() if k == "adcreatives"]
    form_id = got["lead_form_id"]
    assert ctas[0] == {"type": "SIGN_UP", "value": {"lead_gen_form_id": form_id}}
    assert ctas[1]["type"] == "LEARN_MORE"  # BOOK_NOW is not a form CTA


def test_pixel_mode_optimises_for_the_event(engine: Engine) -> None:
    org, cid, rec, poster = setup(engine, cfg={**TRAFFIC, "lead_mode": "pixel",
                                               "pixel_id": "px1",
                                               "custom_event_type": "PURCHASE"})
    graph = Graph()
    run(engine, org, cid, rec, graph, {"No ping-pong": poster, "Free plan": poster})
    posts = dict(graph.posts()[:2])
    assert posts["campaigns"]["objective"] == "OUTCOME_SALES"
    assert json.loads(posts["adsets"]["promoted_object"]) == {"pixel_id": "px1",
                                                              "custom_event_type": "PURCHASE"}


@pytest.mark.parametrize(("cfg", "posters", "budget", "match"), [
    (None, None, 50000, "ads settings"),
    ({**TRAFFIC, "kill": True}, None, 50000, "kill"),
    (TRAFFIC, None, 200000, "daily cap"),
    ({**TRAFFIC, "daily_cap": 0}, None, 50000, "daily cap"),
    ({**TRAFFIC, "countries": []}, None, 50000, "countries"),
    ({**TRAFFIC, "lead_mode": "pixel"}, None, 50000, "Pixel"),
    ({**FORM, "lead_form": {}}, None, 50000, "privacy"),
    (TRAFFIC, {"No ping-pong": -1}, 50000, "Free plan/1"),
    (TRAFFIC, {"No ping-pong": 999999999, "Free plan": 999999999}, 50000, "no poster"),
])  # fmt: skip
def test_nothing_reaches_meta_without_what_it_needs(engine: Engine, cfg: Any, posters: Any,
                                                    budget: int, match: str) -> None:
    org, cid, rec, poster = setup(engine, cfg=cfg)
    posters = posters or {"No ping-pong": poster, "Free plan": poster}
    graph = Graph()
    with pytest.raises(meta_publish.PublishError, match=match):
        run(engine, org, cid, rec, graph, posters, budget)
    assert graph.calls == []


def test_only_an_accepted_campaign_brief_is_published(engine: Engine) -> None:
    for status, workflow in (("proposed", "campaign"), ("accepted", "copy")):
        org, cid, rec, poster = setup(engine, status, workflow)
        graph = Graph()
        with pytest.raises(meta_publish.PublishError):
            run(engine, org, cid, rec, graph, {"No ping-pong": poster, "Free plan": poster})
        assert graph.calls == []


def test_without_ads_management_nothing_is_created(engine: Engine) -> None:
    org, cid, rec, poster = setup(engine)
    graph = Graph(granted=("ads_read",))
    with pytest.raises(meta_publish.PublishError, match="ads_management"):
        run(engine, org, cid, rec, graph, {"No ping-pong": poster, "Free plan": poster})
    assert graph.posts() == []


def test_a_brief_is_published_once(engine: Engine) -> None:
    org, cid, rec, poster = setup(engine)
    posters = {"No ping-pong": poster, "Free plan": poster}
    run(engine, org, cid, rec, Graph(), posters)
    graph = Graph()
    with pytest.raises(meta_publish.PublishError, match="already"):
        run(engine, org, cid, rec, graph, posters)
    assert graph.calls == []


def test_a_refusal_part_way_is_kept_paused_and_audited(engine: Engine) -> None:
    org, cid, rec, poster = setup(engine)
    graph = Graph(fail="adcreatives")
    with pytest.raises(meta_publish.PublishError, match="paused"):
        run(engine, org, cid, rec, graph, {"No ping-pong": poster, "Free plan": poster})
    with engine.connect() as c:
        pub = c.execute(select(Recommendation.payload).where(Recommendation.id == rec)
                        ).scalar_one()["published"]  # fmt: skip
        bad = c.execute(select(MetaWrite).where(MetaWrite.connection_id == cid,
                                                MetaWrite.ok.is_(False))).all()
    assert pub["status"] == "partial" and pub["campaign_id"] == "100"
    assert len(bad) == 1 and "nope" in (bad[0].error or "")


def test_another_companys_connection_is_refused(engine: Engine) -> None:
    org, _, rec, poster = setup(engine)
    _, other_cid, _, _ = setup(engine)
    graph = Graph()
    with pytest.raises(meta_publish.PublishError):
        run(engine, org, other_cid, rec, graph, {"No ping-pong": poster, "Free plan": poster})
    assert graph.calls == []


SKILLS = {**BRIEF, "ad_sets": [{**BRIEF["ad_sets"][0], "interests": ["AutoCAD", "Knitting"]},
                               {**BRIEF["ad_sets"][1], "interests": ["IELTS"]}]}
FOUND = {"AutoCAD": [{"id": 6003, "name": "AutoCAD (software)"}],
         "Knitting": [{"id": 7, "name": "Crochet"}],
         "IELTS": [{"id": 6004, "name": "IELTS"}]}  # fmt: skip
DT = {"include": [{"id": "3", "type": "education_statuses", "name": "Alum"},
                  {"id": "601", "type": "interests", "name": "Old interest"}],
      "exclude": [{"id": "602", "type": "interests", "name": "Teachers"}]}  # fmt: skip
POSTERS = ("No ping-pong", "Free plan")


def test_brief_interests_and_settings_targeting_reach_the_ad_sets(engine: Engine) -> None:
    org, cid, rec, poster = setup(engine, cfg={**FORM, "detailed_targeting": DT}, brief=SKILLS)
    graph = Graph(interests=FOUND, invalid=frozenset({"601"}))
    got = run(engine, org, cid, rec, graph, dict.fromkeys(POSTERS, poster))
    sets = [json.loads(b["targeting"]) for k, b in graph.posts() if k == "adsets"]
    # AND between groups: the set's interests, then what the settings say must match;
    # "Knitting" found only "Crochet" (dropped); interest 601 is no longer valid at Meta.
    assert sets[0]["flexible_spec"] == [
        {"interests": [{"id": "6003", "name": "AutoCAD (software)"}]},
        {"education_statuses": [3]}]  # fmt: skip
    assert sets[1]["flexible_spec"][0] == {"interests": [{"id": "6004", "name": "IELTS"}]}
    assert sets[0]["exclusions"] == {"interests": [{"id": "602", "name": "Teachers"}]}
    assert "targeting_optimization" not in sets[0]  # strict: Meta's default for leads
    first = got["ad_sets"][0]
    assert first["dropped"] == ["Knitting"] and first["estimate"] == 50000
    assert first["expanded"] is False and got["invalid_interests"] == ["Old interest"]
    # Everything is looked up before anything is created.
    lookups = [i for i, (m, p, _, _) in enumerate(graph.calls)
               if m == "GET" and (p == "search" or p.endswith("delivery_estimate"))]
    assert max(lookups) < min(i for i, c in enumerate(graph.calls) if c[0] == "POST")


def test_too_narrow_an_audience_drops_the_brief_interests(engine: Engine) -> None:
    org, cid, rec, poster = setup(engine, cfg=FORM, brief=SKILLS)
    graph = Graph(interests=FOUND, estimate=lambda spec: 300)
    got = run(engine, org, cid, rec, graph, dict.fromkeys(POSTERS, poster))
    sets = [json.loads(b["targeting"]) for k, b in graph.posts() if k == "adsets"]
    assert all("flexible_spec" not in s for s in sets)
    assert got["ad_sets"][0]["estimate"] == 300 and "dropped" in got["ad_sets"][0]["narrowed"]


def test_meta_may_widen_detailed_targeting_for_conversions(engine: Engine) -> None:
    cfg = {**TRAFFIC, "lead_mode": "pixel", "pixel_id": "px1", "custom_event_type": "LEAD",
           "detailed_targeting": {"include": [{"id": "601", "type": "interests"}]}}
    org, cid, rec, poster = setup(engine, cfg=cfg)
    got = run(engine, org, cid, rec, Graph(), dict.fromkeys(POSTERS, poster))
    assert got["ad_sets"][0]["expanded"] is True


CITY = {"cities": [{"key": "1"}], "location_types": ["home"]}
RADIUS = {"custom_locations": [{"latitude": 12.92, "longitude": 80.12, "radius": 25,
                                "distance_unit": "kilometer"}], "location_types": ["home"]}
EXP = {"spend_cap": 150000, "locales": [1001, 75], "area_field": "area",
       "outside": "Outside Chennai"}


def experiment_brief(stage1: int = 13300) -> dict[str, Any]:
    v = BRIEF["ad_sets"][0]["variants"][0]
    return {**BRIEF, "experiment": EXP, "ad_sets": [
        {"name": "S1-P1", "angle": "", "audience_note": "", "variants": [v], "geo": CITY,
         "stage": 1, "daily_budget": stage1, "end_time": "2026-12-08T09:00:00+05:30"},
        {"name": "S2-A", "angle": "", "audience_note": "", "variants": [v], "geo": RADIUS,
         "stage": 2, "daily_budget": 20000, "start_time": "2026-12-08T10:00:00+05:30",
         "end_time": "2026-12-10T10:00:00+05:30"}]}  # fmt: skip


def test_an_experiment_brief_sets_ad_set_budgets_schedules_and_a_spend_cap(
        engine: Engine) -> None:  # fmt: skip
    org, cid, rec, poster = setup(engine, cfg=FORM, brief=experiment_brief())
    graph = Graph()
    got = run(engine, org, cid, rec, graph, {"S1-P1": poster, "S2-A": poster}, budget=40000)
    posts = graph.posts()
    camp = next(b for k, b in posts if k == "campaigns")
    assert camp["spend_cap"] == "150000" and "daily_budget" not in camp
    # Each set keeps to its own budget: the hourly moves decide, not Meta's sharing.
    assert camp["is_adset_budget_sharing_enabled"] == "false"
    s1, s2 = [b for k, b in posts if k == "adsets"]
    assert (s1["daily_budget"], s1["end_time"]) == ("13300", "2026-12-08T09:00:00+05:30")
    assert "start_time" not in s1
    assert (s2["daily_budget"], s2["start_time"], s2["end_time"]) == (
        "20000", "2026-12-08T10:00:00+05:30", "2026-12-10T10:00:00+05:30")
    t1, t2 = json.loads(s1["targeting"]), json.loads(s2["targeting"])
    assert t1["geo_locations"] == CITY and t2["geo_locations"] == RADIUS
    assert t1["locales"] == t2["locales"] == [1001, 75]
    assert got["experiment"] == {**EXP, "switched": None}
    assert (got["ad_sets"][0]["stage"], got["ad_sets"][1]["stage"]) == (1, 2)
    assert got["ad_sets"][1]["daily_budget"] == 20000
    assert got["ad_sets"][0]["end_time"] == "2026-12-08T09:00:00+05:30"


def test_an_experiment_stage_over_the_daily_budget_is_refused(engine: Engine) -> None:
    org, cid, rec, poster = setup(engine, cfg=FORM, brief=experiment_brief(stage1=50000))
    graph = Graph()
    with pytest.raises(meta_publish.PublishError, match="stage 1"):
        run(engine, org, cid, rec, graph, {"S1-P1": poster, "S2-A": poster}, budget=40000)
    assert not graph.posts()


def test_experiment_sets_need_a_schedule(engine: Engine) -> None:
    early = experiment_brief()
    early["ad_sets"][1]["start_time"] = "2026-12-08T08:00:00+05:30"  # before stage 1 ends
    bare = experiment_brief()
    del bare["ad_sets"][0]["end_time"]
    for brief, why in ((early, "after stage 1"), (bare, "end time")):
        org, cid, rec, poster = setup(engine, cfg=FORM, brief=brief)
        graph = Graph()
        with pytest.raises(meta_publish.PublishError, match=why):
            run(engine, org, cid, rec, graph, {"S1-P1": poster, "S2-A": poster}, budget=40000)
        assert not graph.posts()


def test_meta_spend_cap_may_be_higher_than_ours(engine: Engine) -> None:
    brief = experiment_brief()
    brief["experiment"] = {**EXP, "meta_spend_cap": 500000}
    org, cid, rec, poster = setup(engine, cfg=FORM, brief=brief)
    graph = Graph()
    run(engine, org, cid, rec, graph, {"S1-P1": poster, "S2-A": poster}, budget=40000)
    camp = next(b for k, b in graph.posts() if k == "campaigns")
    assert camp["spend_cap"] == "500000"


def test_the_thank_you_screen_takes_the_settings_words(engine: Engine) -> None:
    words = {"title": "Seat requested", "body": "See the agenda next.", "button_text": "Agenda"}
    cfg = {**FORM, "lead_form": {**FORM["lead_form"], "thank_you": words}}
    org, cid, rec, poster = setup(engine, cfg=cfg)
    graph = Graph()
    run(engine, org, cid, rec, graph, {"No ping-pong": poster, "Free plan": poster})
    (body,) = [b for m, p, b, _ in graph.calls if p == "p9/leadgen_forms"]
    thanks = json.loads(body["thank_you_page"])
    assert {k: thanks[k] for k in words} == words
    assert thanks["website_url"] == "https://acme.example/signup"
