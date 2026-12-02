"""The reasoning workflows (reasoning.py): unavailable without their evidence and then no
model call; with it, an answer validated item by item; invented numbers, guesses stated
as facts and competitor performance claims dropped; unchanged inputs never asked twice."""

import json
import re
from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, insert

from gtm_crawler import campaigns, inference, reasoning
from gtm_crawler.config import LlmSettings, Settings
from gtm_crawler.db.models import Organization
from gtm_crawler.extract.llm import PageReader
from gtm_crawler.strategy_facts import _fact

SETTINGS = replace(Settings(), llm=LlmSettings(base_url="http://localhost:11434/v1",
                                               model="qwen3:8b", context_tokens=16384))  # fmt: skip
CLICK_ONLY = {"counting": "one_per_click", "includes_view_through": False,
              "attribution_model": "last_click", "event_name": "signup"}  # fmt: skip
END = date(2026, 11, 28)
WF = {w.name: w for w in reasoning.WORKFLOWS}


def rows(**extra: Any) -> list[dict[str, Any]]:
    def day(i: int, clicks: int) -> dict[str, Any]:
        return {"platform": "google", "campaign_id": "c1", "ad_group_id": "", "ad_id": "",
                "creative_id": None, "currency": "USD", "conversion_definition_id": 1,
                "import_id": "i", "definition": CLICK_ONLY, "day": END - timedelta(days=i),
                "impressions": 1000, "clicks": clicks, "spend": 50.0, "conversions": 5,
                "revenue": None, **extra}  # fmt: skip
    return [day(i, 30 if i < 14 else 20) for i in range(28)]


BIP: dict[str, Any] = {"company_id": 1, "domain": "acme.example", "sections": []}


def inputs(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"rows": [], "signals": {"items": []}, "bip": BIP,
                            "you": {}, "you_social": None, "voice": None, "themes": None,
                            "funnel_table": None,
                            "strategy": {}}  # fmt: skip
    base.update(over)
    if base["rows"] and not base["signals"]["items"]:
        base["signals"] = campaigns.signals(base["rows"], SETTINGS.reasoning)
    return base


ASPECTS = {"status": "found", "value": {"price": {"pain": 9, "praise": 3, "quotes": []}}}
VOICE: dict[str, Any] = {"parties": {"you": {"opinions": 24, "thin": False, "aspects": ASPECTS}},
                         "names": {"you": "Acme"}}  # fmt: skip
FUNNEL = {"funnel": {"free_trial": {"status": "found", "value": True, "citations": []}}}
EVIDENCE: dict[str, dict[str, Any]] = {"performance": {"rows": rows()},
            "creative": {"rows": rows(creative_id="cr7")},
            "audience": {"voice": VOICE},
            "funnel": {"you": FUNNEL}}  # fmt: skip


class Model:
    """A fake endpoint: counts requests and answers ``answer`` (a dict, as JSON)."""

    def __init__(self, answer: Any = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.answer = answer

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {
            "content": json.dumps(self.answer)}}], "usage": {"prompt_tokens": 50}})  # fmt: skip

    def reader(self) -> PageReader:
        return PageReader(SETTINGS.llm, httpx.MockTransport(self))


@pytest.fixture
def company(engine: Engine) -> int:
    with engine.begin() as c:
        return int(c.execute(insert(Organization).values(name="Reason Co")
                             .returning(Organization.id)).scalar_one())  # fmt: skip


@pytest.mark.parametrize("name", ["performance", "creative", "audience", "funnel"])
def test_missing_evidence_is_unavailable_with_no_call(engine: Engine, company: int,
                                                      name: str) -> None:  # fmt: skip
    model = Model()
    got = reasoning.run_workflow(engine, SETTINGS, model.reader(), company, WF[name], inputs())
    assert got["status"] == "unavailable" and got["missing"] and model.sent == []


@pytest.mark.parametrize("name", ["performance", "creative", "audience", "funnel"])
def test_with_its_evidence_a_workflow_runs_and_validates(engine: Engine, company: int,
                                                          name: str) -> None:  # fmt: skip
    model = Model({"facts": [{"text": "What the first fact states.", "facts": ["f1"]}],
                   "missing": [{"data": "revenue per order", "why": "to judge payback"}]})
    got = reasoning.run_workflow(engine, SETTINGS, model.reader(), company, WF[name],
                                 inputs(**EVIDENCE[name]))  # fmt: skip
    assert len(model.sent) == 1
    assert got["status"] == "inferred" and got["facts"][0]["facts"] == ["f1"]
    assert got["missing"] == [{"data": "revenue per order", "why": "to judge payback"}]
    assert got["facts_used"][0]["id"] == "f1"
    body = model.sent[0]
    assert body["max_tokens"] == SETTINGS.reasoning.max_tokens
    assert "Write no number that is not in a fact you cite" in body["messages"][0]["content"]


def test_facts_over_the_cap_are_counted_and_the_signals_kept(engine: Engine,
                                                              company: int) -> None:  # fmt: skip
    many = [r for n in range(30) for r in rows(campaign_id=f"c{n}")]
    model = Model({"facts": [{"text": "What the first fact states.", "facts": ["f1"]}]})
    got = reasoning.run_workflow(engine, SETTINGS, model.reader(), company, WF["performance"],
                                 inputs(rows=many))  # fmt: skip
    assert len(got["facts_used"]) == reasoning.MAX_FACTS
    # totals + CTR, CVR, CPC, CPA and CPM per campaign
    assert got["facts_omitted"] == 30 + 5 * 30 - reasoning.MAX_FACTS
    assert got["missing"][-1]["data"].startswith(f"{got['facts_omitted']} more facts")
    order = [0 if f.get("stats", {}).get("status") == "signal" else 1 for f in got["facts_used"]]
    assert order == sorted(order)  # the significant signals first, none dropped for totals
    assert len(re.findall(r"^\[f\d+\]", model.sent[0]["messages"][1]["content"], re.M)) == 60


def test_the_creative_workflow_reads_each_creatives_words() -> None:
    texts = [{"platform": "google", "creative_id": "cr7", "headline": "Save 20% today",
              "primary_text": None, "cta": "Sign up", "format": "image"},
             {"platform": "google", "creative_id": "old", "headline": "Not in the window"}]
    facts = WF["creative"].facts(inputs(rows=rows(creative_id="cr7"), creatives=texts),
                                 SETTINGS)  # fmt: skip
    words = [f for f in facts if f["key"] == "creative.text"]
    assert [f["text"] for f in words] == [
        'your google creative cr7 · headline: "Save 20% today"; call to action: "Sign up"; '
        'format: "image"']
    assert words[0]["status"] == "found"


def test_performance_facts_are_computed_not_estimated() -> None:
    facts = WF["performance"].facts(inputs(**EVIDENCE["performance"]), SETTINGS)
    totals = facts[0]["text"]
    assert totals.startswith("your google campaign c1, 2026-11-01 to 2026-11-28: 28,000 "
                             "impressions, 700 clicks, CTR 2.5%")  # fmt: skip
    assert "CVR 20%" in totals and "spend 1,400 USD" in totals and "ROAS" not in totals
    ctr = next(f for f in facts if f["key"] == "signal.campaign" and f["label"] == "CTR")
    assert "2% (2026-11-01 to 2026-11-14) then 3% (2026-11-15 to 2026-11-28)" in ctr["text"]
    assert "a change of 50%" in ctr["text"] and "a signal" in ctr["text"]
    cpc = next(f for f in facts if f["label"] == "CPC")
    assert "not tested (a ratio)" in cpc["text"]
    assert cpc["text"].startswith("your google campaign c1: CPC 2.5 USD (")
    ad = [{**r, "ad_group_id": "g1", "ad_id": "a1"} for r in rows()]
    ad_ctr = [f for f in WF["performance"].facts(inputs(rows=ad), SETTINGS)
              if f["label"] == "CTR" and "ad a1" in f["text"]]  # fmt: skip
    assert ad_ctr[0]["text"].startswith("your google ad a1 (campaign c1): CTR 2% (")
    fell = [{**r, "impressions": 500} if r["day"] > END - timedelta(days=14) else r
            for r in rows()]  # fmt: skip
    vol = [f for f in WF["performance"].facts(inputs(rows=fell), SETTINGS)
           if f["label"] == "impressions"]  # fmt: skip
    assert vol and vol[0]["text"].endswith("a change of -50%; a notable change in volume "
                                           "(described, not tested)")


ALLOWED = {f["id"]: f for f in [
    {**_fact("you", "you", [], "signal.campaign", "CTR",
             "your google campaign c1: CTR 2% then 3%, a change of 50%", None, [], "derived"),
     "id": "f1"},
    {**_fact("you", "you", [], "business.customer_type", "customer type",
             "you · customer type: b2b", None, [], "inferred"), "id": "f2"},
    {**_fact("rival.com", "Rival", [], "ads.ads", "ads", "Rival · ads: 4 ads read", None, [],
             "found"), "id": "f3"},
]}  # fmt: skip


# What every recommendation must also carry (the output contract).
CONTRACT = {"title": "Keep what works", "problem": "Results could slip", "risk": "low",
            "confidence": "medium", "measurement": "CTR over the next period"}  # fmt: skip


def test_an_invented_number_drops_the_item() -> None:
    kept, dropped = reasoning.validate({"facts": [
        {"text": "CTR rose 50% to 3%.", "facts": ["f1"]},
        {"text": "CTR rose 50%, worth 1,200 more clicks.", "facts": ["f1"]},
    ], "recommendations": [
        {**CONTRACT, "action": "Raise bids 20%", "rationale": "CTR rose", "facts": ["f1"],
         "direction": "increase", "metric": "CTR", "effort": "low", "needs_experiment": True},
        {**CONTRACT, "action": "Keep bids", "rationale": "CTR rose", "facts": ["f1"],
         "direction": "hold", "effort": "low", "needs_experiment": False,
         "measurement": "CTR above 4%"},
    ], "missing": [{"data": "spend of 500", "why": "x"}]}, ALLOWED)  # fmt: skip
    assert [i["text"] for i in kept["facts"]] == ["CTR rose 50% to 3%."]
    assert kept["recommendations"] == [] and kept["missing"] == [] and dropped == 4


def test_a_recommendation_carries_the_whole_contract() -> None:
    whole = {**CONTRACT, "action": "Keep the c1 ads running", "rationale": "CTR rose",
             "facts": ["f1"], "direction": "hold", "effort": "low", "needs_experiment": False,
             "missing": ["revenue per click"]}  # fmt: skip
    kept, dropped = reasoning.validate({"recommendations": [
        whole, {k: v for k, v in whole.items() if k != "measurement"},
        {**whole, "risk": "huge"}]}, ALLOWED)  # fmt: skip
    assert dropped == 2 and kept["recommendations"][0]["missing"] == ["revenue per click"]
    assert kept["recommendations"][0]["title"] == "Keep what works"
    # With a rival's fact cited, the company's own measure may still name CTR, never the rival.
    both = {**whole, "facts": ["f1", "f3"], "rationale": "Setup help is asked for"}
    kept, dropped = reasoning.validate({"recommendations": [
        both, {**both, "measurement": "Rival's CTR"}]}, ALLOWED)  # fmt: skip
    assert len(kept["recommendations"]) == 1 and dropped == 1


def test_a_hypothesis_keeps_the_facts_against_it() -> None:
    hyp = {"text": "Buyers are businesses.", "facts": ["f2", "f1"], "confidence": "low",
           "would_confirm": "a survey"}  # fmt: skip
    kept, dropped = reasoning.validate({"hypotheses": [
        {**hyp, "contradicting": ["f3"]}, {**hyp, "contradicting": ["f9"]}]}, ALLOWED)
    assert dropped == 1 and kept["hypotheses"][0]["contradicting"] == ["f3"]
    assert reasoning.evidence(kept) == {"supporting_evidence": ["f2", "f1"],
                                        "contradicting_evidence": ["f3"]}


def test_a_guess_presented_as_a_fact_is_dropped_but_kept_as_a_hypothesis() -> None:
    kept, dropped = reasoning.validate({
        "facts": [{"text": "Buyers are businesses.", "facts": ["f2"]}],
        "hypotheses": [{"text": "Buyers are businesses.", "facts": ["f2", "f1"],
                        "confidence": "low", "would_confirm": "a survey"}],
    }, ALLOWED)  # fmt: skip
    assert kept["facts"] == [] and len(kept["hypotheses"]) == 1 and dropped == 1


def test_competitor_performance_claims_are_dropped_own_metrics_kept() -> None:
    kept, dropped = reasoning.validate({"facts": [
        {"text": "Rival's ads reach more people.", "facts": ["f3"]},
        {"text": "Rival ran 4 ads.", "facts": ["f3"]},
        {"text": "Your CTR rose to 3%.", "facts": ["f1"]},
    ], "hypotheses": [
        {"text": "Bad shape", "facts": ["f1"], "confidence": "certain", "would_confirm": "x"},
        {"text": "Unknown id", "facts": ["f99"], "confidence": "low", "would_confirm": "x"},
    ]}, ALLOWED)  # fmt: skip
    assert [i["text"] for i in kept["facts"]] == ["Rival ran 4 ads.", "Your CTR rose to 3%."]
    assert kept["hypotheses"] == [] and dropped == 3


def test_an_answer_with_nothing_backed_is_unavailable_and_logged_invalid(
        engine: Engine, company: int) -> None:  # fmt: skip
    model = Model({"facts": [{"text": "CTR is 9%.", "facts": ["f1"]}]})
    with inference.bind(engine, company, 1, "reasoning"):
        got = reasoning.run_workflow(engine, SETTINGS, model.reader(), company,
                                     WF["performance"],
                                     inputs(**EVIDENCE["performance"]))  # fmt: skip
    assert got["status"] == "unavailable" and got["note"] == reasoning.NO_ANSWER
    assert got["dropped"] == 1


def test_unchanged_inputs_reuse_the_last_valid_output_with_no_call(
        engine: Engine, company: int) -> None:  # fmt: skip
    answer = {"facts": [{"text": "What the first fact states.", "facts": ["f1"]}]}
    first, second = Model(answer), Model(answer)
    with inference.bind(engine, company, 11, "reasoning"):
        one = reasoning.run_workflow(engine, SETTINGS, first.reader(), company,
                                     WF["funnel"], inputs(you=FUNNEL))  # fmt: skip
    with inference.bind(engine, company, 12, "reasoning"):
        two = reasoning.run_workflow(engine, SETTINGS, second.reader(), company,
                                     WF["funnel"], inputs(you=FUNNEL))  # fmt: skip
    assert len(first.sent) == 1 and second.sent == []
    assert two["reused_from_job"] == 11 and two["facts"] == one["facts"]
    # Another model misses the cache.
    other = Model(answer)
    reader = PageReader(replace(SETTINGS.llm, model="qwen3:14b"), httpx.MockTransport(other))
    with inference.bind(engine, company, 13, "reasoning"):
        reasoning.run_workflow(engine, SETTINGS, reader, company, WF["funnel"],
                               inputs(you=FUNNEL))  # fmt: skip
    assert len(other.sent) == 1


def test_model_down_is_unavailable(engine: Engine, company: int) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    reader = PageReader(SETTINGS.llm, httpx.MockTransport(down))
    got = reasoning.run_workflow(engine, SETTINGS, reader, company, WF["funnel"],
                                 inputs(you=FUNNEL))  # fmt: skip
    assert got["status"] == "unavailable" and got["note"] == reasoning.MODEL_DOWN
    assert reasoning.run_workflow(engine, SETTINGS, None, company, WF["funnel"],
                                  inputs(you=FUNNEL))["note"] == reasoning.NO_MODEL  # fmt: skip


def test_the_strategy_is_read_not_rerun() -> None:
    assert reasoning.gtm_strategy({"strategy": {"strategy_by_job": None}})["status"] \
        == "unavailable"  # fmt: skip
    got = reasoning.gtm_strategy({"strategy": {"strategy_by_job": 9, "parts": {"icp": {}}}})
    assert got["status"] == "found" and got["strategy_by_job"] == 9


def test_a_confirmed_customer_profile_is_enough_for_audience() -> None:
    field = {"key": "target_segments", "label": "Target segments", "value": ["clinics"],
             "status": "Found", "sources": []}  # fmt: skip
    guessed = {**BIP, "sections": [{"key": "icp", "fields": [field]}]}
    assert WF["audience"].requires(inputs(bip=guessed), SETTINGS)  # not confirmed: missing
    mine = {**BIP, "sections": [{"key": "icp", "fields": [{**field, "verified_by": "user"}]}]}
    assert WF["audience"].requires(inputs(bip=mine), SETTINGS) == []
    thin = {"parties": {"you": {**VOICE["parties"]["you"], "thin": True}}}
    assert WF["audience"].requires(inputs(voice=thin), SETTINGS)


def test_the_funnel_is_read_from_the_latest_analysis() -> None:
    table = {"rows": {"demo": {"you": {"status": "found", "value": "yes", "sources": 1},
                               "rival.com": {"status": "found", "value": "yes"}},
                      "free_trial": {"you": {"status": "unavailable", "value": None}}}}  # fmt: skip
    got = inputs(funnel_table=table)
    assert WF["funnel"].requires(got, SETTINGS) == []
    texts = [f["text"] for f in WF["funnel"].facts(got, SETTINGS)]
    assert texts == ["your site · demo: yes"]
    none = {"rows": {"demo": {"you": {"status": "unavailable", "value": None}}}}
    assert WF["funnel"].requires(inputs(funnel_table=none), SETTINGS)


def test_a_recommendation_is_the_companys_own_action() -> None:
    def rec(facts: list[str]) -> dict[str, Any]:
        return {**CONTRACT, "action": "Lead with setup help", "rationale": "Rival ran ads",
                "facts": facts,
                "direction": "increase", "metric": "replies", "effort": "low",
                "needs_experiment": False}  # fmt: skip

    kept, dropped = reasoning.validate({"recommendations": [rec(["f3"]), rec(["f3", "f1"])]},
                                       ALLOWED)  # fmt: skip
    # Only a rival's fact behind it: advice for the rival, not for the company.
    assert [r["facts"] for r in kept["recommendations"]] == [["f3", "f1"]] and dropped == 1
    assert "never something to fix for the competitor" in reasoning.RULES


def test_an_action_aimed_at_a_competitor_is_dropped() -> None:
    def rec(action: str) -> dict[str, Any]:
        return {**CONTRACT, "action": action, "rationale": "Setup help is asked for",
                "facts": ["f1", "f3"],
                "direction": "increase", "metric": None, "effort": "low",
                "needs_experiment": False}  # fmt: skip

    kept, dropped = reasoning.validate({"recommendations": [
        rec("Enhance ease of use for competing platforms"), rec("Copy Rival's offer"),
        rec("Fix the rivals' onboarding"), rec("Lead with setup help in your ads")]}, ALLOWED)
    assert [r["action"] for r in kept["recommendations"]] == ["Lead with setup help in your ads"]
    assert dropped == 3


def test_the_funnels_catch_all_label_never_reaches_the_model() -> None:
    def you(value: str) -> dict[str, Any]:
        return {"you": {"status": "found", "value": value}}

    table = {"rows": {"forms": you("signup, newsletter, other, contact"),
                      "journey": you("home → other → signup"),
                      "page_kinds": you("other"), "demo": you("yes")}}  # fmt: skip
    texts = [f["text"] for f in WF["funnel"].facts(inputs(funnel_table=table), SETTINGS)]
    assert texts == ["your site · forms: signup, newsletter, contact",
                     "your site · journey: home → an unnamed page → signup",
                     "your site · demo: yes"]  # fmt: skip
    assert not any(re.search(r"\bother\b", t) for t in texts)
