"""The two-stage experiment (meta_experiment.py): scoring and budget maths, then the
hourly step that switches posters and moves budget between locations."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import Engine, select

from gtm_crawler import meta_ads, meta_run
from gtm_crawler import meta_experiment as mx
from gtm_crawler.db.models import Recommendation
from gtm_crawler.meta_publish import _save

from .test_meta_ads import SETTINGS
from .test_meta_publish import FORM, setup


def test_p_best_favours_the_cheaper_arm_and_sums_to_one() -> None:
    p = mx.p_best([(6, 133), (1, 133), (1, 133)])
    assert p[0] > 0.8
    assert abs(sum(p) - 1) < 1e-9


def test_p_best_is_repeatable_with_a_seed() -> None:
    arms = [(3, 100), (2, 100)]
    assert mx.p_best(arms, seed=7) == mx.p_best(arms, seed=7)


def test_pick_one_when_clear_two_when_close() -> None:
    assert mx.pick({"1": (8, 133), "2": (1, 133), "3": (1, 133)}) == ["1"]
    close = mx.pick({"1": (4, 133), "2": (3, 133), "3": (3, 133)})
    assert len(close) == 2 and close[0] == "1"


def test_day_budget_never_plans_past_the_cap() -> None:
    assert mx.day_budget(140000, 20, 6000, 40000, 150000, 1.0) == 10000
    assert mx.day_budget(140000, 30, 6000, 40000, 150000, 0.05) == 10000  # last hours
    assert mx.day_budget(150000, 20, 6000, 40000, 150000, 1.0) == 0
    assert mx.day_budget(160000, 20, 6000, 40000, 150000, 1.0) == 0
    assert mx.day_budget(40000, 20, 6000, 40000, 150000, 0) == 0


def test_day_budget_raises_only_under_target() -> None:
    assert mx.day_budget(40000, 10, 6000, 40000, 150000, 2.0) == 55000
    assert mx.day_budget(40000, 5, 6000, 40000, 150000, 2.0) == 40000  # ₹80 a sign-up
    assert mx.day_budget(40000, 10, None, 40000, 150000, 2.0) == 40000
    assert mx.day_budget(40000, 0, 6000, 40000, 150000, 2.0) == 40000


def test_split_keeps_a_floor_for_the_weaker_set() -> None:
    assert mx.split(0.95, 40000) == (30000, 10000)
    assert mx.split(0.5, 40000) == (20000, 20000)
    assert mx.split(0.95, 40000, minimum=12000) == (28000, 12000)
    assert mx.split(0.9, 20000, minimum=15000) == (10000, 10000)


def test_outside_chennai_is_not_a_real_signup() -> None:
    leads: list[dict[str, Any]] = [
        {"ad_id": "a", "fields": {"full_name": "A", "area": "South Chennai"}},
        {"ad_id": "a", "fields": {"full_name": "B", "area": "Outside Chennai"}},
        {"ad_id": "a", "fields": {"full_name": "C"}},
        {"ad_id": None, "fields": {"area": "North Chennai"}}]  # fmt: skip
    assert mx.real_signups(leads, "area", "Outside Chennai") == {"a": 2}


# -- the hourly step ----------------------------------------------------------------------

T0 = datetime(2026, 12, 8, 3, 30, tzinfo=UTC)  # 9 AM IST
S1_END, S2_START, S2_END = T0 + timedelta(hours=24), T0 + timedelta(hours=25), \
    T0 + timedelta(hours=73)  # fmt: skip
SETS = {"s1": ("S1-P1", 1, 1), "s2": ("S1-P2", 1, 2), "s3": ("S1-P3", 1, 3),
        "sA": ("S2-A", 2, None), "sB": ("S2-B", 2, None)}  # id: (name, stage, poster)


def _pub() -> dict[str, Any]:
    sets = [{"id": i, "name": n, "stage": st, "daily_budget": 13300 if st == 1 else 20000,
             **({"end_time": S1_END.isoformat()} if st == 1 else
                {"start_time": S2_START.isoformat(), "end_time": S2_END.isoformat()})}
            for i, (n, st, _) in SETS.items()]  # fmt: skip
    ads = [{"ad_set": f"S1-P{p}", "variant": 1, "id": f"a{p}", "poster": p}
           for p in (1, 2, 3)]
    ads += [{"ad_set": f"S2-{x}", "variant": p, "id": f"{x}{p}", "poster": p}
            for x in "AB" for p in (1, 2, 3)]  # fmt: skip
    return {"status": "ACTIVE", "ad_account": "act_11", "campaign_id": "C1",
            "lead_form_id": "F1", "daily_budget": 40000, "ad_sets": sets, "ads": ads,
            "experiment": {"spend_cap": 150000, "locales": [], "area_field": "area",
                           "outside": "Outside Chennai", "switched": None},
            "published_at": T0.isoformat()}  # fmt: skip


class Live:
    """Graph answering the campaign's live reads; records writes."""

    def __init__(self) -> None:
        self.sets = {i: {"id": i, "status": "ACTIVE", "effective_status": "ACTIVE",
                         "daily_budget": "13300" if st == 1 else "20000"}
                     for i, (_, st, _) in SETS.items()}  # fmt: skip
        self.ads = {a["id"]: {"id": a["id"], "status": "ACTIVE", "effective_status": "ACTIVE",
                              "adset_id": next(i for i, v in SETS.items()
                                               if v[0] == a["ad_set"])}
                    for a in _pub()["ads"]}  # fmt: skip
        self.spend: dict[str, tuple[float, int, int]] = {}  # ad: (rupees, shown, clicks)
        self.minimum = 0
        self.posts: list[tuple[str, dict[str, str]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/", 2)[-1]
        if request.method == "POST":
            body = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.posts.append((path, body))
            return httpx.Response(200, json={"success": True})
        if path == "C1/adsets":
            return httpx.Response(200, json={"data": list(self.sets.values())})
        if path == "C1/ads":
            return httpx.Response(200, json={"data": list(self.ads.values())})
        if path == "C1/insights":
            return httpx.Response(200, json={"data": [
                {"ad_id": a, "adset_id": self.ads[a]["adset_id"], "spend": str(r),
                 "impressions": str(n), "inline_link_clicks": str(k)}
                for a, (r, n, k) in self.spend.items()]})  # fmt: skip
        if path == "act_11":
            return httpx.Response(200, json={"min_daily_budget": self.minimum, "id": "act_11"})
        raise AssertionError(path)

    def paused(self) -> list[str]:
        return sorted(p for p, b in self.posts if b.get("status") == "PAUSED")

    def budgets(self) -> dict[str, int]:
        return {p: int(b["daily_budget"]) for p, b in self.posts if "daily_budget" in b}


def _start(engine: Engine, cfg: dict[str, Any] | None = None) -> tuple[int, int, int]:
    org, cid, rec, _ = setup(engine, cfg={**FORM, **(cfg or {})})
    pub = _pub()
    pub["connection_id"] = cid
    _save(engine, rec, pub)
    return org, cid, rec


def _leads(engine: Engine, org: int, cid: int, per_ad: dict[str, int],
           area: str | None = "South Chennai") -> None:  # fmt: skip
    rows = [{"id": f"{org}-{ad}-{(area or 'none')[:3]}-{n}", "form_id": "F1", "ad_id": ad,
             "campaign_id": "C1", "created_time": "2026-12-08T10:00:00+0000",
             "field_data": [{"name": "area", "values": [area]}] if area else
             [{"name": "full_name", "values": ["X"]}]}
            for ad, k in per_ad.items() for n in range(k)]  # fmt: skip
    meta_run._keep_leads(engine, SETTINGS, org, cid, rows)


def _step(engine: Engine, org: int, graph: Live, now: datetime, ok: bool = True) -> list[str]:
    return asyncio.run(mx.step(engine, SETTINGS, org, now, httpx.MockTransport(graph), ok))


def _exp(engine: Engine, rec: int) -> dict[str, Any]:
    with engine.connect() as c:
        return c.execute(select(Recommendation.payload).where(Recommendation.id == rec)
                         ).scalar_one()["published"]["experiment"]  # fmt: skip


def _day1(graph: Live) -> None:
    graph.spend = {"a1": (133, 4000, 30), "a2": (133, 4000, 20), "a3": (133, 4000, 10)}


def test_switch_keeps_the_clear_winner_and_pauses_the_rest(engine: Engine) -> None:
    org, cid, rec = _start(engine)
    _leads(engine, org, cid, {"a1": 8, "a2": 1, "a3": 1})
    _leads(engine, org, cid, {"a2": 9}, area="Outside Chennai")  # not real: no help to P2
    graph = Live()
    _day1(graph)
    lines = _step(engine, org, graph, S1_END + timedelta(minutes=5))
    assert graph.paused() == ["A2", "A3", "B2", "B3"]
    sw = _exp(engine, rec)["switched"]
    assert sw["winners"] == [1] and sw["by"] == "real sign-ups"
    assert "poster 1" in "\n".join(lines)
    _step(engine, org, graph, S1_END + timedelta(hours=1))  # decided once
    assert graph.paused() == ["A2", "A3", "B2", "B3"]


def test_switch_keeps_two_posters_when_close(engine: Engine) -> None:
    org, cid, rec = _start(engine)
    _leads(engine, org, cid, {"a1": 4, "a2": 3, "a3": 3})
    graph = Live()
    _day1(graph)
    _step(engine, org, graph, S1_END + timedelta(minutes=5))
    assert len(_exp(engine, rec)["switched"]["winners"]) == 2
    assert len(graph.paused()) == 2  # one poster's ads, in A and in B


def test_switch_without_signups_uses_link_clicks_and_says_so(engine: Engine) -> None:
    org, _, rec = _start(engine)
    graph = Live()
    graph.spend = {"a1": (133, 4000, 80), "a2": (133, 4000, 10), "a3": (133, 4000, 10)}
    lines = _step(engine, org, graph, S1_END + timedelta(minutes=5))
    assert _exp(engine, rec)["switched"] == {**_exp(engine, rec)["switched"],
                                             "by": "link clicks", "winners": [1]}
    assert "link clicks" in "\n".join(lines)


def test_nothing_happens_before_stage_one_ends_or_after_the_run(engine: Engine) -> None:
    org, cid, rec = _start(engine)
    _leads(engine, org, cid, {"a1": 8})
    graph = Live()
    _day1(graph)
    _step(engine, org, graph, S1_END - timedelta(minutes=5))
    _step(engine, org, graph, S2_END + timedelta(minutes=5))
    assert graph.posts == [] and _exp(engine, rec)["switched"] is None


def test_no_decision_when_the_lead_pull_failed(engine: Engine) -> None:
    org, cid, rec = _start(engine)
    _leads(engine, org, cid, {"a1": 8})
    graph = Live()
    _day1(graph)
    lines = _step(engine, org, graph, S1_END + timedelta(minutes=5), ok=False)
    assert graph.posts == [] and _exp(engine, rec)["switched"] is None
    assert "wait" in "\n".join(lines)


def _switched(engine: Engine, rec: int, winners: list[int]) -> None:
    with engine.connect() as c:
        pub = c.execute(select(Recommendation.payload).where(Recommendation.id == rec)
                        ).scalar_one()["published"]  # fmt: skip
    pub["experiment"]["switched"] = {"at": S1_END.isoformat(), "winners": winners,
                                     "by": "real sign-ups", "p_best": {}}  # fmt: skip
    _save(engine, rec, pub)


def _day2(graph: Live, winners: tuple[int, ...] = (1,)) -> None:
    for x in "AB":
        for p in (1, 2, 3):
            if p not in winners:
                graph.ads[f"{x}{p}"].update(status="PAUSED", effective_status="PAUSED")
    graph.spend = {"a1": (133, 4000, 30), "a2": (133, 4000, 20), "a3": (134, 4000, 10),
                   "A1": (200, 5000, 40), "B1": (200, 5000, 40)}  # fmt: skip


def test_rebalance_moves_budget_to_the_cheaper_location_with_a_floor(engine: Engine) -> None:
    org, cid, rec = _start(engine)
    _switched(engine, rec, [1])
    _leads(engine, org, cid, {"A1": 6})
    graph = Live()
    _day2(graph)
    _step(engine, org, graph, S2_START + timedelta(hours=10))
    assert graph.budgets() == {"sA": 30000, "sB": 10000}
    (move,) = _exp(engine, rec)["moves"]
    assert (move["A"], move["B"]) == (30000, 10000) and move["p_a"] > 0.9


def test_rebalance_skips_small_changes(engine: Engine) -> None:
    org, _, rec = _start(engine)
    _switched(engine, rec, [1])
    graph = Live()
    _day2(graph)  # no sign-ups in either: an even split, as now
    _step(engine, org, graph, S2_START + timedelta(hours=10))
    assert graph.budgets() == {}


def test_rebalance_respects_the_spend_cap(engine: Engine) -> None:
    org, cid, rec = _start(engine, {"target_cpa": 100000})
    _switched(engine, rec, [1])
    _leads(engine, org, cid, {"A1": 6})
    graph = Live()
    _day2(graph)
    graph.spend["A1"] = (1490 - 133 * 2 - 134 - 200, 5000, 40)  # ₹1,490 spent in all
    graph.minimum = 8900
    lines = _step(engine, org, graph, S2_START + timedelta(hours=10))
    assert graph.budgets() == {}
    assert graph.paused() == ["sA", "sB"]  # our cap: Meta's minimum spend cap is higher
    assert "spend cap" in "\n".join(lines)


def test_rebalance_raises_toward_the_cap_while_cheap(engine: Engine) -> None:
    org, cid, rec = _start(engine, {"target_cpa": 6000})
    _switched(engine, rec, [1])
    _leads(engine, org, cid, {"A1": 10, "B1": 10})
    graph = Live()
    _day2(graph)  # ₹800 spent, 20 real: ₹40 each, under ₹60
    _step(engine, org, graph, S2_END - timedelta(hours=24))
    got = graph.budgets()
    assert sum(got.values()) == 70000  # (₹1,500 − ₹800) over the 1 day left


def test_weaker_poster_is_paused_once_both_spent_enough(engine: Engine) -> None:
    org, cid, rec = _start(engine)
    _switched(engine, rec, [1, 2])
    _leads(engine, org, cid, {"A1": 12, "A2": 1})
    graph = Live()
    _day2(graph, winners=(1, 2))
    graph.spend.update({"A1": (160, 5000, 40), "A2": (160, 5000, 10)})
    _step(engine, org, graph, S2_START + timedelta(hours=10))
    assert "A2" in graph.paused() and "A1" not in graph.paused()
    assert "B2" not in graph.paused()  # B's posters spent nothing yet


def test_a_person_paused_ad_set_is_left_alone(engine: Engine) -> None:
    org, cid, rec = _start(engine)
    _switched(engine, rec, [1])
    _leads(engine, org, cid, {"A1": 6})
    graph = Live()
    _day2(graph)
    graph.sets["sB"].update(status="PAUSED", effective_status="PAUSED")
    lines = _step(engine, org, graph, S2_START + timedelta(hours=10))
    assert not [p for p, _ in graph.posts if p == "sB"] and graph.budgets() == {}
    assert "S2-B" in "\n".join(lines)


def test_kill_switch_stops_every_write(engine: Engine) -> None:
    org, cid, rec = _start(engine, {"kill": True})
    _leads(engine, org, cid, {"a1": 8})
    graph = Live()
    _day1(graph)
    _step(engine, org, graph, S1_END + timedelta(minutes=5))
    assert graph.posts == [] and _exp(engine, rec)["switched"] is None


def test_sweep_runs_the_experiment_after_pulling_leads(
        engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    seen: list[Any] = []

    async def pull(*a: Any) -> bool:
        seen.append("pull")
        return False

    async def step(engine: Engine, settings: Any, org: int, now: datetime, transport: Any,
                   leads_ok: bool) -> list[str]:  # fmt: skip
        seen.append(("step", org, leads_ok))
        return ["Experiment line"]

    async def sync(*a: Any, **k: Any) -> dict[str, int]:
        return {"added": 0, "superseded": 0}

    monkeypatch.setattr(meta_ads, "_pull_leads", pull)
    monkeypatch.setattr(mx, "step", step)
    monkeypatch.setattr(meta_ads, "sync_company", sync)
    monkeypatch.setattr(meta_ads, "running_companies", lambda e: {42})
    monkeypatch.setattr(meta_ads, "due_companies", lambda e, now, age=None: [42])
    monkeypatch.setattr(meta_ads, "scoreboard", lambda e, o, s: "")
    asyncio.run(meta_ads.sweep(engine, SETTINGS, None, T0))
    assert seen == ["pull", ("step", 42, False)]


def test_scoreboard_shows_the_experiment_decision(engine: Engine) -> None:
    org, _, rec = _start(engine)
    board = meta_ads.scoreboard(engine, org, SETTINGS)
    assert "Stage 1" in board and "Can the optimizer act?" not in board
    _switched(engine, rec, [1, 3])
    board = meta_ads.scoreboard(engine, org, SETTINGS)
    assert "Stage 2" in board and "posters 1, 3" in board and "by real sign-ups" in board


def test_p_best_does_not_crown_an_arm_with_no_exposure() -> None:
    assert mx.p_best([(5, 133), (3, 133), (0, 0)])[2] < 0.5


def test_switch_never_keeps_a_poster_that_did_not_spend(engine: Engine) -> None:
    org, cid, rec = _start(engine)
    _leads(engine, org, cid, {"a1": 5, "a2": 3})
    graph = Live()
    graph.spend = {"a1": (133, 4000, 30), "a2": (133, 4000, 20)}  # poster 3 never ran
    lines = _step(engine, org, graph, S1_END + timedelta(minutes=5))
    assert 3 not in _exp(engine, rec)["switched"]["winners"]
    assert {"A3", "B3"} <= set(graph.paused())
    assert "poster 3" in "\n".join(lines)


def test_a_bad_campaign_record_does_not_stop_the_step(engine: Engine) -> None:
    org, _, rec = _start(engine)
    with engine.connect() as c:
        pub = c.execute(select(Recommendation.payload).where(Recommendation.id == rec)
                        ).scalar_one()["published"]  # fmt: skip
    pub["ad_sets"][0]["end_time"] = "2026-12-09T10:00:00"  # no offset
    _save(engine, rec, pub)
    lines = _step(engine, org, Live(), S1_END + timedelta(minutes=5))
    assert any("could not" in x for x in lines)


def test_rebalance_keeps_to_the_daily_cap(engine: Engine) -> None:
    org, cid, rec = _start(engine, {"target_cpa": 6000, "daily_cap": 50000})
    _switched(engine, rec, [1])
    _leads(engine, org, cid, {"A1": 10, "B1": 10})
    graph = Live()
    _day2(graph)
    _step(engine, org, graph, S2_END - timedelta(hours=24))
    assert sum(graph.budgets().values()) == 50000


def test_step_keeps_what_was_saved_meanwhile(engine: Engine,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    org, cid, rec = _start(engine)
    _leads(engine, org, cid, {"a1": 8, "a2": 1, "a3": 1})
    with engine.connect() as c:
        stale = c.execute(select(Recommendation.payload).where(Recommendation.id == rec)
                          ).scalar_one()["published"]  # fmt: skip
    _save(engine, rec, {**stale, "status": "PAUSED", "killed_at": "now"})  # a kill, meanwhile
    monkeypatch.setattr(mx, "_running", lambda e, o: [(rec, json.loads(json.dumps(stale)))])
    graph = Live()
    _day1(graph)
    _step(engine, org, graph, S1_END + timedelta(minutes=5))
    with engine.connect() as c:
        pub = c.execute(select(Recommendation.payload).where(Recommendation.id == rec)
                        ).scalar_one()["published"]  # fmt: skip
    assert pub["status"] == "PAUSED" and pub["killed_at"] == "now"
    assert pub["experiment"]["switched"]["winners"] == [1]


def test_no_decision_when_no_lead_has_the_area_answer(engine: Engine) -> None:
    org, cid, rec = _start(engine)
    _leads(engine, org, cid, {"a1": 8, "a2": 1}, area=None)
    graph = Live()
    _day1(graph)
    lines = _step(engine, org, graph, S1_END + timedelta(minutes=5))
    assert graph.posts == [] and _exp(engine, rec)["switched"] is None
    assert "area" in "\n".join(lines)
