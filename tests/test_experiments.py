"""Ranking and experiment design (experiments.py): Python ranks, the same input ranks the
same; only an accepted recommendation becomes an experiment; exactly one control and
one treatment with no shared id; the sizing follows the control's own baseline."""

import math
from datetime import date, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, insert, select

from gtm_crawler import campaigns, experiments
from gtm_crawler.config import IntegrationsSettings, ReasoningSettings
from gtm_crawler.connect import providers
from gtm_crawler.db.models import Organization, Recommendation
from gtm_crawler.experiments import ExperimentError

S = ReasoningSettings()
START = date(2026, 12, 1)
CLICK_ONLY = {"platform": "google", "event_name": "signup", "counting": "one_per_click",
              "attribution_model": "last_click", "click_window_days": 7}  # fmt: skip


def rec(action: str, facts: list[str], **kw: Any) -> dict[str, Any]:
    return {"action": action, "rationale": "r", "facts": facts, "direction": "increase",
            "metric": "CTR", "effort": "low", "needs_experiment": True, **kw}  # fmt: skip


def used(i: str, status: str = "signal", p: float = 0.01, change: float = 0.3,
         counts: int = 500) -> dict[str, Any]:  # fmt: skip
    return {"id": i, "key": "signal.campaign", "text": "t", "status": "derived", "citations": [],
            "stats": {"metric": "ctr", "status": status, "p_adjusted": p, "change": change,
                      "practical": True,
                      "counts": {"before": [counts, 10 * counts],
                                 "now": [counts, 10 * counts]}}}  # fmt: skip


OUTPUTS: dict[str, dict[str, Any]] = {
    "performance": {"status": "inferred", "facts_used": [used("f1"), used("f2", p=0.001),
                                                          used("f3", status="no_signal")],
                    "recommendations": [rec("Raise bids on c1", ["f1"]),
                                        rec("Pause c2", ["f2"]),
                                        rec("Test a new headline", ["f3"])]},
    "funnel": {"status": "inferred", "facts_used": [{"id": "f1", "key": "funnel.free_trial",
                                                      "text": "t", "status": "found",
                                                      "citations": []}],
               "recommendations": [rec("Shorten the trial form", ["f1"])]},
    "audience": {"status": "unavailable"},
}  # fmt: skip


def test_ranking_is_python_and_deterministic() -> None:
    got = experiments.rank(OUTPUTS)
    assert [(r["rank"], r["payload"]["action"]) for r in got] == [
        (1, "Pause c2"), (2, "Raise bids on c1"), (3, "Shorten the trial form"),
        (4, "Test a new headline")]  # fmt: skip
    assert got[0]["score"] == {"signal": True, "significance": 0.999, "effect": 0.3,
                               "volume": 500, "evidence": 1}  # fmt: skip
    assert experiments.rank(OUTPUTS) == got
    assert experiments.rank(dict(reversed(list(OUTPUTS.items())))) == got


def test_on_equal_evidence_lower_effort_then_lower_risk_ranks_first() -> None:
    recs = [rec("A costly change", ["f1"], effort="high", risk="low"),
            rec("A risky change", ["f1"], effort="low", risk="high"),
            rec("A safe change", ["f1"], effort="low", risk="low")]  # fmt: skip
    got = experiments.rank({"performance": {"status": "inferred", "facts_used": [used("f1")],
                                            "recommendations": recs}})  # fmt: skip
    assert [r["payload"]["action"] for r in got] == ["A safe change", "A risky change",
                                                      "A costly change"]  # fmt: skip


def test_done_only_follows_acceptance(engine: Engine, company: int) -> None:
    ids = experiments.store(engine, company, 9, experiments.rank(OUTPUTS))
    with pytest.raises(ExperimentError, match="no accepted recommendation"):
        experiments.decide(engine, company, ids[0], "done", "ops")
    experiments.decide(engine, company, ids[0], "accepted", "ops")
    assert experiments.decide(engine, company, ids[0], "done", "ops")["status"] == "done"
    with pytest.raises(ExperimentError, match="no accepted recommendation"):
        experiments.decide(engine, company + 1, ids[1], "done", "ops")


@pytest.fixture
def company(engine: Engine) -> int:
    with engine.begin() as c:
        return int(c.execute(insert(Organization).values(name="Experiment Co")
                             .returning(Organization.id)).scalar_one())  # fmt: skip


def baseline_csv(daily_impressions: int, daily_clicks: int, ads: tuple[str, ...] = ("a1", "a2")
                 ) -> bytes:  # fmt: skip
    head = ("platform,campaign_id,ad_group_id,ad_id,day,impressions,clicks,spend,conversions,"
            "currency")
    lines = [f"google,c1,g1,{ad},{START - timedelta(days=d)},{daily_impressions},{daily_clicks},"
             f"10,{daily_clicks // 10},USD" for d in range(1, 15) for ad in ads]  # fmt: skip
    return (head + "\n" + "\n".join(lines) + "\n").encode()


def accepted(engine: Engine, company: int) -> int:
    ids = experiments.store(engine, company, 1, experiments.rank(OUTPUTS))
    experiments.decide(engine, company, ids[0], "accepted", "ops")
    return ids[0]


def spec(**over: Any) -> dict[str, Any]:
    base = {"primary_metric": "ctr", "measure_start": START,
            "randomisation": "platform_split_test", "randomisation_source": "Google Ads "
            "experiments, 50/50 cookie split", "variants": [
        {"role": "control", "name": "old", "allocation_share": 0.5,
         "mappings": [{"platform": "google", "campaign_id": "c1", "ad_id": "a1"}]},
        {"role": "treatment", "name": "new", "allocation_share": 0.5,
         "mappings": [{"platform": "google", "campaign_id": "c1", "ad_id": "a2"}]}]}  # fmt: skip
    base.update(over)
    return base


def test_a_proposed_recommendation_is_decided_once_by_a_person(engine: Engine,
                                                                company: int) -> None:  # fmt: skip
    ids = experiments.store(engine, company, 7, experiments.rank(OUTPUTS))
    with engine.connect() as c:
        assert {r.status for r in c.execute(select(Recommendation).where(
            Recommendation.organization_id == company))} == {"proposed"}  # fmt: skip
    got = experiments.decide(engine, company, ids[1], "rejected", "ops")
    assert got["status"] == "rejected" and got["decided_by"] == "ops"
    with pytest.raises(ExperimentError, match="no proposed"):
        experiments.decide(engine, company, ids[1], "accepted", "ops")
    with pytest.raises(ExperimentError, match="no proposed"):
        experiments.decide(engine, company + 1, ids[0], "accepted", "ops")  # another company's
    with pytest.raises(ExperimentError, match="only a recommendation a person accepted"):
        experiments.design(engine, company, ids[0], spec(), S)


def test_the_design_is_sized_from_the_controls_own_baseline(engine: Engine,
                                                             company: int) -> None:  # fmt: skip
    campaigns.import_campaigns(engine, baseline_csv(20_000, 400), "ops", company, CLICK_ONLY)
    rid = accepted(engine, company)
    got = experiments.design(engine, company, rid, spec(), S)
    n = campaigns.sample_size(0.02, 0.10)
    assert got["baseline"] == pytest.approx(0.02) and got["min_sample_per_variant"] == n
    assert got["design"]["expected_days"] == math.ceil(n / 20_000)
    assert got["status"] == "designed" and got["verdict"] == "pending"
    assert got["measure_end"] == START + timedelta(days=got["design"]["expected_days"] - 1)
    assert got["attribution_lag_days"] == 0 and got["alpha"] == 0.05 and got["power"] == 0.8
    assert got["hypothesis"].startswith("If we pause c2, CTR will rise by at least 10%")
    assert [v["role"] for v in got["variants"]] == ["control", "treatment"]
    assert got["variants"][0]["mappings"][0]["ad_id"] == "a1"
    assert got["design"]["randomised"] is True
    assert got["design"]["randomisation_source"].startswith("Google Ads experiments")


def test_randomisation_is_declared(engine: Engine, company: int) -> None:
    campaigns.import_campaigns(engine, baseline_csv(20_000, 400), "ops", company, CLICK_ONLY)
    rid = accepted(engine, company)
    no_method = spec()
    del no_method["randomisation"]
    with pytest.raises(ExperimentError, match="randomisation"):
        experiments.design(engine, company, rid, no_method, S)
    with pytest.raises(ExperimentError, match="randomisation_source"):
        experiments.design(engine, company, rid, spec(randomisation_source=" "), S)
    got = experiments.design(engine, company, rid, spec(randomisation="none",
                                                        randomisation_source=""), S)  # fmt: skip
    assert got["design"]["randomised"] is False


def test_a_design_that_needs_too_long_is_underpowered(engine: Engine, company: int) -> None:
    campaigns.import_campaigns(engine, baseline_csv(200, 4), "ops", company, CLICK_ONLY)
    got = experiments.design(engine, company, accepted(engine, company), spec(), S)
    assert got["status"] == "underpowered" and got["max_days"] == S.max_experiment_days
    assert got["design"]["detectable_at_planned_days"] > S.min_relative_effect


def test_cvr_needs_a_click_only_definition_and_a_baseline_is_required(
        engine: Engine, company: int) -> None:  # fmt: skip
    got = campaigns.import_campaigns(engine, baseline_csv(20_000, 400), "ops", company,
                                     {**CLICK_ONLY, "counting": "every"})  # fmt: skip
    rid = accepted(engine, company)
    with pytest.raises(ExperimentError, match="CVR is tested only"):
        experiments.design(engine, company, rid, spec(
            primary_metric="cvr", conversion_definition_id=got["conversion_definition_id"]), S)
    with pytest.raises(ExperimentError, match="no baseline"):
        experiments.design(engine, company, rid, spec(measure_start=START + timedelta(days=30)),
                           S)  # fmt: skip


@pytest.mark.parametrize(("variants", "error"), [
    ([], "exactly one control and one treatment"),
    ([("control", "a1"), ("control", "a2")], "exactly one control and one treatment"),
    ([("control", "a1")], "exactly one control and one treatment"),
    ([("treatment", "a1"), ("treatment", "a2")], "exactly one control and one treatment"),
    ([("control", "a1"), ("treatment", "a1")], "mapped to both variants"),
    ([("control", ""), ("treatment", "a2")], "must be mapped ad by ad"),
])  # fmt: skip
def test_bad_variants_are_refused(engine: Engine, company: int,
                                  variants: list[tuple[str, str]], error: str) -> None:  # fmt: skip
    vs = [{"role": role, "name": f"v{i}", "allocation_share": 0.5,
           "mappings": [{"platform": "google", "campaign_id": "c1", "ad_id": ad}]}
          for i, (role, ad) in enumerate(variants)]  # fmt: skip
    with pytest.raises(ExperimentError, match=error):
        experiments.design(engine, company, 1, spec(variants=vs), S)


def test_no_connected_account_can_write_to_an_ad_platform() -> None:
    scopes = [s for p in providers(IntegrationsSettings()).values() for s in p.scopes]
    writes = ("ads_management", "manage_pages", "pages_manage", "publish", "adwords",
              "w_organization", "w_member", "youtube.upload")  # fmt: skip
    assert scopes and not [s for s in scopes for w in writes if w in s]
    google = [s for s in scopes if s.startswith("https://")]
    assert all(s.endswith(".readonly") for s in google)
