"""Ad copy: the variant check (adcopy.py)."""

from typing import Any

from gtm_crawler.adcopy import check_variant, promises
from gtm_crawler.strategy_facts import YOU, _fact


def _facts() -> dict[str, Any]:
    made = [
        _fact(YOU, "Acme", ["positioning"], "value_propositions", "value propositions",
              "Acme · value propositions: Book meetings without back and forth; free plan",
              None, [], "found"),
        _fact(YOU, "Acme", [], "voice.praise", "praise",
              "your customers say: 'saves me an hour every week'", None, [], "found"),
        _fact("calendly.com", "Calendly", [], "ads.ad", "ad",
              "Calendly ad · headline: Easy scheduling ahead", None, [], "found"),
    ]  # fmt: skip
    for i, f in enumerate(made, 1):
        f["id"] = f"f{i}"
    return {f["id"]: f for f in made}


ALLOWED = _facts()
RIVALS = ["Calendly", "calendly.com"]


def good(**change: Any) -> dict[str, Any]:
    return {"ad_id": "a1", "angle": "no back and forth",
            "headline": "Book meetings without the back and forth",
            "primary_text": "Share one link and let people pick a time that works.",
            "description": "", "cta": "SIGN_UP", "rationale": "the value proposition",
            "facts": ["f1"], **change}  # fmt: skip


def test_a_good_variant_passes() -> None:
    got = check_variant(good(), ALLOWED, RIVALS, None)
    assert got is not None
    assert (got["headline"], got["cta"], got["facts"]) == (
        "Book meetings without the back and forth", "SIGN_UP", ["f1"])


def test_limits_and_cta_drop_it() -> None:
    assert check_variant(good(headline="x" * 41), ALLOWED, RIVALS, None) is None
    assert check_variant(good(primary_text="x" * 126), ALLOWED, RIVALS, None) is None
    assert check_variant(good(description="x" * 31), ALLOWED, RIVALS, None) is None
    assert check_variant(good(cta="BUY_NOW_PLEASE"), ALLOWED, RIVALS, None) is None


def test_unbacked_numbers_and_claims_drop_it() -> None:
    assert check_variant(good(headline="Save 50% today"), ALLOWED, RIVALS, None) is None
    assert check_variant(good(headline="The best scheduler"), ALLOWED, RIVALS, None) is None
    assert check_variant(good(headline="Guaranteed to fill your week"), ALLOWED, RIVALS,
                         None) is None  # fmt: skip
    # "free" is backed when a cited fact says it.
    assert check_variant(good(headline="Start on the free plan"), ALLOWED, RIVALS,
                         None) is not None  # fmt: skip
    assert check_variant(good(headline="Start free", facts=["f2"]), ALLOWED, RIVALS,
                         None) is None  # fmt: skip
    # A number a cited fact states is fine.
    assert check_variant(good(primary_text="Customers say it saves an hour every week.",
                              facts=["f2"]), ALLOWED, RIVALS, None) is not None  # fmt: skip


def test_placeholders_and_rivals_drop_it() -> None:
    assert check_variant(good(headline="{first_name}, book now"), ALLOWED, RIVALS,
                         None) is None  # fmt: skip
    assert check_variant(good(primary_text="Book now [link]"), ALLOWED, RIVALS, None) is None
    assert check_variant(good(headline="Better than Calendly"), ALLOWED, RIVALS, None) is None
    assert check_variant(good(headline="Unlike competitors, no fuss"), ALLOWED, RIVALS,
                         None) is None  # fmt: skip


def test_it_must_rest_on_the_company() -> None:
    assert check_variant(good(facts=["f3"]), ALLOWED, RIVALS, None) is None
    assert check_variant(good(facts=["f9"]), ALLOWED, RIVALS, None) is None
    assert check_variant(good(facts=[]), ALLOWED, RIVALS, None) is None


def test_same_as_current_is_dropped() -> None:
    current = {"headline": "Book Meetings  without the back and forth",
               "primary_text": "share one link and let people pick a time that works."}
    assert check_variant(good(), ALLOWED, RIVALS, current) is None
    assert check_variant(good(headline="Pick a time in one click"), ALLOWED, RIVALS,
                         current) is not None  # fmt: skip


# --- the Copy workflow -------------------------------------------------------------------

import json  # noqa: E402
from datetime import date, timedelta  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy import Engine, insert  # noqa: E402

from gtm_crawler import campaigns  # noqa: E402
from gtm_crawler.adcopy import copy_targets, copy_workflow, split_test_plan  # noqa: E402
from gtm_crawler.db.models import Organization  # noqa: E402

from .test_reasoning import SETTINGS, Model, inputs  # noqa: E402


@pytest.fixture
def company(engine: Engine) -> int:
    with engine.begin() as c:
        return int(c.execute(insert(Organization).values(name="Copy Co")
                             .returning(Organization.id)).scalar_one())  # fmt: skip


LAST = date(2026, 11, 28)
TEXT = {"a1": ("Schedule smarter", "One link for every meeting."),
        "a2": ("Meetings, sorted", "Let people pick a time."),
        "a3": ("Stop the email ping-pong", "Share a link, get booked."),
        "a4": ("Your calendar, open", "Book time with you in a click.")}


def ad_rows(ad: str, clicks: int, platform: str = "meta", creative: str | None = None,
            impressions: int = 1000, n: int = 14) -> list[dict]:  # fmt: skip
    return [{"platform": platform, "campaign_id": "c1", "ad_group_id": "s1", "ad_id": ad,
             "creative_id": creative or f"cr-{ad}", "currency": "USD",
             "conversion_definition_id": None, "import_id": "i", "definition": None,
             "day": LAST - timedelta(days=i), "impressions": impressions, "clicks": clicks,
             "spend": 5.0, "conversions": None, "revenue": None} for i in range(n)]  # fmt: skip


def creative(ad: str, platform: str = "meta", text: bool = True) -> dict:
    head, body = TEXT.get(ad, ("", ""))
    return {"platform": platform, "creative_id": f"cr-{ad}", "ad_id": ad,
            "headline": head if text else None, "primary_text": body if text else None,
            "description": None, "cta": "LEARN_MORE", "destination_url": "https://acme.example/",
            "format": "SHARE", "asset_ref": None, "import_id": "i"}  # fmt: skip


def ads_inputs() -> dict:
    # CTR 0.5%, 1%, 2%, 3%; a5 has no text, g1 is a Google ad.
    rows = (ad_rows("a1", 5) + ad_rows("a2", 10) + ad_rows("a3", 20) + ad_rows("a4", 30)
            + ad_rows("a5", 1) + ad_rows("g1", 1, platform="google"))
    return inputs(rows=rows, creatives=[creative("a1"), creative("a2"), creative("a3"),
                                        creative("a4"), creative("a5", text=False),
                                        creative("g1", platform="google")],
                  voice={"parties": {}, "names": {}}, rivals=[])  # fmt: skip


def test_targets_are_weak_meta_ads_with_text() -> None:
    targets, best = copy_targets(ads_inputs(), SETTINGS)
    assert [t["ad_id"] for t in targets] == ["a1", "a2"]
    assert best is not None and best["ad_id"] == "a4"
    assert targets[0]["text"]["headline"] == "Schedule smarter"


def test_no_text_means_unavailable_without_a_call(engine: Engine, company: int) -> None:
    only_images = inputs(rows=ad_rows("a5", 1), creatives=[creative("a5", text=False)],
                         rivals=[])  # fmt: skip
    model = Model({"variants": []})
    got = copy_workflow(engine, SETTINGS, model.reader(), company, only_images)
    assert got["status"] == "unavailable" and model.sent == []
    assert "text" in got["missing"][0]


VARIANT = {"ad_id": "a1", "angle": "one link", "headline": "One link, no email ping-pong",
           "primary_text": "Share a link and let people book you.", "description": "",
           "cta": "SIGN_UP", "rationale": "your best ad's angle"}  # fmt: skip


def _answer(fact_of_a1: str) -> dict:
    v = [{**VARIANT, "facts": [fact_of_a1]},
         {**VARIANT, "headline": "Book meetings in one click", "facts": [fact_of_a1]},
         {**VARIANT, "headline": "Your time, booked for you", "facts": [fact_of_a1]},
         {**VARIANT, "ad_id": "a9", "facts": [fact_of_a1]}]  # not a target
    return {"variants": v}


def _ids(sent: dict) -> dict[str, str]:
    """Fact id of each line the model was shown, by its text."""
    user = sent["messages"][1]["content"]
    return {line.split("] ", 1)[1]: line[1:].split("]")[0] for line in user.splitlines()
            if line.startswith("[f")}


def test_copy_facts_carry_no_daily_numbers(engine: Engine, company: int) -> None:
    model = Model({"variants": []})
    copy_workflow(engine, SETTINGS, model.reader(), company, ads_inputs())
    shown = model.sent[0]["messages"][1]["content"]
    assert "Schedule smarter" in shown and "below the account's median" in shown
    assert not any(w in shown for w in ("impressions", "clicks", "CTR", "0.5%", "1,000"))


def test_variants_become_one_rec_per_ad_with_a_test_plan(engine: Engine, company: int) -> None:
    probe = Model({"variants": []})
    copy_workflow(engine, SETTINGS, probe.reader(), company, ads_inputs())
    fid = next(i for t, i in _ids(probe.sent[0]).items() if "ad a1" in t)
    model = Model(_answer(fid))
    got = copy_workflow(engine, SETTINGS, model.reader(), company, ads_inputs())
    (rec,) = got["recommendations"]
    assert got["status"] == "inferred" and rec["key"] == "copy:meta:a1"
    assert [v["headline"] for v in rec["variants"]] == [
        "One link, no email ping-pong", "Book meetings in one click", "Your time, booked for you"]
    plan = rec["test_plan"]
    need = campaigns.sample_size(0.005, SETTINGS.reasoning.min_relative_effect)
    assert (plan["baseline_ctr"], plan["sample_per_variant"]) == (0.005, need)
    assert plan["days"] == -(-need // 1000)  # 1,000 a day, as the design sizes it
    assert plan["randomisation"] == "platform_split_test"
    assert plan["status"] == ("underpowered" if plan["days"] >
                              SETTINGS.reasoning.max_experiment_days else "ready")
    assert rec["needs_experiment"] is True and rec["metric"] == "ctr"


def test_all_variants_dropped_means_no_rec(engine: Engine, company: int) -> None:
    probe = Model({"variants": []})
    copy_workflow(engine, SETTINGS, probe.reader(), company, ads_inputs())
    fid = next(i for t, i in _ids(probe.sent[0]).items() if "ad a1" in t)
    bad = {"variants": [{**VARIANT, "headline": "The best tool, guaranteed", "facts": [fid]}]}
    got = copy_workflow(engine, SETTINGS, Model(bad).reader(), company, ads_inputs())
    assert got["status"] == "unavailable" and got.get("recommendations", []) == []


def test_no_baseline_test_plan() -> None:
    assert split_test_plan([], "a1", SETTINGS.reasoning) == {
        "status": "no_baseline", "note": "the first run sets the baseline"}
    json.dumps(split_test_plan(ad_rows("a1", 5), "a1", SETTINGS.reasoning))  # storable


# --- the Campaign workflow ---------------------------------------------------------------

from gtm_crawler.adcopy import campaign_workflow, competitor_ad_facts  # noqa: E402

from .test_strategy_facts import _bip, _field  # noqa: E402

OFFER = _bip([_field("company_name", "Company name", "Acme", "Verified", "user"),
              _field("selling_points", "Selling points",
                     ["Book meetings without back and forth", "free plan"])])  # fmt: skip
NO_OFFER = _bip([_field("company_name", "Company name", "Acme", "Verified", "user")])
SITE = {"funnel": {"page_kinds": {"status": "found", "value": {
    "signup": ["https://acme.example/signup"], "home": ["https://acme.example/"]},
    "citations": []}}}  # fmt: skip


def rival(i: int, ads: int = 2) -> dict:
    values = [{"platform": "meta", "headline": f"Easy scheduling {chr(65 + k)}",
               "body": "Scheduling made simple", "cta": "Sign up",
               "landing_page": f"https://rival{i}.example/"} for k in range(ads)]
    return {"domain": f"rival{i}.example", "name": f"Rival{chr(65 + i)}",
            "pack": {"ads": {"ads": {"status": "found", "value": values, "citations": []}}}}


def brief_inputs(**over: Any) -> dict:
    return inputs(**{"bip": OFFER, "you": SITE, "rivals": [rival(0)], "creatives": [],
                     "voice": {"parties": {}, "names": {}}, "positioning_map": None, **over})


def test_needs_an_offer(engine: Engine, company: int) -> None:
    model = Model({})
    got = campaign_workflow(engine, SETTINGS, model.reader(), company,
                            brief_inputs(bip=NO_OFFER))  # fmt: skip
    assert got["status"] == "unavailable" and model.sent == []


def test_a_profile_only_brief_says_what_it_lacks(engine: Engine, company: int) -> None:
    alone = brief_inputs(rivals=[])
    ids = _shown(engine, company, alone)
    assert not any("RivalA ad" in t for t in ids)
    angle = {**_brief_own(ids)["angle"]}
    got = campaign_workflow(engine, SETTINGS, Model(_brief_own(ids, angle=angle)).reader(),
                            company, alone)  # fmt: skip
    (rec,) = got["recommendations"]
    assert rec["brief"]["evidence"] == "profile only: no competitor ads or customer reviews"
    assert rec["confidence"] == "low"
    assert set(rec["missing"]) == {"competitors' imported ads", "your customers' own words"}


def test_competitor_ad_facts_cap_and_shape() -> None:
    facts = competitor_ad_facts([rival(i, ads=7) for i in range(7)])
    assert len(facts) == 25
    assert facts[0]["party"] == "rival0.example" and facts[0]["key"] == "ads.ad"
    assert facts[0]["text"] == ("RivalA ad · headline: Easy scheduling A; text: Scheduling "
                                "made simple; call to action: Sign up")


def _shown(engine: Engine, company: int, data: dict) -> dict[str, str]:
    probe = Model({})
    campaign_workflow(engine, SETTINGS, probe.reader(), company, data)
    return _ids(probe.sent[0])


def _brief(ids: dict[str, str], **over: Any) -> dict:
    own = next(i for t, i in ids.items() if "Selling points" in t)
    ad = next(i for t, i in ids.items() if "RivalA ad" in t)
    good = {"ad_id": "", "angle": "no back and forth", "headline": "Book without back and forth",
            "primary_text": "Share one link and let people pick a time.", "description": "",
            "cta": "SIGN_UP", "rationale": "own value", "facts": [own]}
    out = {"objective": "signups", "audience": {"text": "Busy teams who book meetings",
                                                "facts": [own]},
           "angle": {"text": "No back and forth", "versus": "RivalA says 'easy scheduling'",
                     "facts": [own, ad]},
           "ad_sets": [{"name": "No ping-pong", "angle": "time saved", "audience_note": "",
                        "variants": [good, {**good, "headline": "One link, booked"}]},
                       {"name": "Free plan", "angle": "start free", "audience_note": "",
                        "variants": [{**good, "headline": "Start on the free plan"}]},
                       {"name": "Bad", "angle": "x", "audience_note": "",
                        "variants": [{**good, "headline": "Better than RivalA"}]}],
           "landing_page": "https://acme.example/signup", "test_first": "No ping-pong",
           "watch": ["ctr", "cvr", "reach"], "facts": [own]}
    out.update(over)
    return out


def _brief_own(ids: dict[str, str], **over: Any) -> dict:
    """A brief citing the company's own facts only (no rival ad was shown)."""
    own = next(i for t, i in ids.items() if "Selling points" in t)
    angle = {"text": "No back and forth", "versus": "", "facts": [own]}
    good = {"angle": "no back and forth", "headline": "Book without back and forth",
            "primary_text": "Share one link and let people pick a time.", "description": "",
            "cta": "SIGN_UP", "rationale": "own value", "facts": [own]}
    out = {"objective": "signups", "audience": {"text": "Busy teams", "facts": [own]},
           "angle": angle, "ad_sets": [{"name": "No ping-pong", "angle": "time saved",
                                        "audience_note": "", "variants": [good]}],
           "landing_page": "https://acme.example/signup", "test_first": "No ping-pong",
           "watch": ["ctr"], "facts": [own]}
    out.update(over)
    return out


def test_a_brief_passes_with_what_survives(engine: Engine, company: int) -> None:
    ids = _shown(engine, company, brief_inputs())
    got = campaign_workflow(engine, SETTINGS, Model(_brief(ids)).reader(), company,
                            brief_inputs())  # fmt: skip
    (rec,) = got["recommendations"]
    brief = rec["brief"]
    assert rec["key"] == "campaign" and got["status"] == "inferred"
    assert [s["name"] for s in brief["ad_sets"]] == ["No ping-pong", "Free plan"]
    assert brief["watch"] == ["ctr", "cvr"] and brief["test_first"] == "No ping-pong"
    assert brief["objective"] == "signups"


def test_a_sales_objective_without_a_pricing_page_is_traffic(engine: Engine,
                                                             company: int) -> None:  # fmt: skip
    ids = _shown(engine, company, brief_inputs())
    got = campaign_workflow(engine, SETTINGS, Model(_brief(ids, objective="sales")).reader(),
                            company, brief_inputs())  # fmt: skip
    assert got["recommendations"][0]["brief"]["objective"] == "traffic"


def test_a_landing_page_not_on_the_site_drops_the_brief(engine: Engine, company: int) -> None:
    ids = _shown(engine, company, brief_inputs())
    bad = _brief(ids, landing_page="https://elsewhere.example/")
    got = campaign_workflow(engine, SETTINGS, Model(bad).reader(), company, brief_inputs())
    assert got["status"] == "unavailable" and not got.get("recommendations")


def test_angle_versus_may_name_rivals_but_not_their_results(engine: Engine,
                                                            company: int) -> None:  # fmt: skip
    ids = _shown(engine, company, brief_inputs())
    angle = {**_brief(ids)["angle"], "versus": "RivalA's ads perform well"}
    got = campaign_workflow(engine, SETTINGS, Model(_brief(ids, angle=angle)).reader(),
                            company, brief_inputs())  # fmt: skip
    assert got["status"] == "unavailable"


def test_no_ad_history_means_no_baseline(engine: Engine, company: int) -> None:
    ids = _shown(engine, company, brief_inputs())
    got = campaign_workflow(engine, SETTINGS, Model(_brief(ids)).reader(), company,
                            brief_inputs())  # fmt: skip
    assert got["recommendations"][0]["test_plan"] == {
        "status": "no_baseline", "note": "the first run sets the baseline"}


# --- final review fixes ---------------------------------------------------------------------


def test_rival_and_derived_facts_never_back_a_claim() -> None:
    made = [_fact(YOU, YOU, [], "site.pages", "site pages", "your site · https://acme.example/",
                  None, [], "found"),
            _fact(YOU, YOU, ["positioning"], "signal.theme", "rival differentiator",
                  "only Calendly claims: free 14-day trial", None, [], "derived"),
            _fact("calendly.com", "Calendly", [], "ads.ad", "ad",
                  "Calendly ad · headline: Free 14-day trial", None, [], "found")]
    allowed = dict(ALLOWED)
    for i, f in enumerate(made, 4):
        f["id"] = f"f{i}"
        allowed[f["id"]] = f
    claim = good(headline="Start your 14-day trial")
    for facts in (["f1", "f6"], ["f1", "f5"], ["f4"], ["f5"]):
        assert check_variant({**claim, "facts": facts}, allowed, RIVALS, None) is None, facts
    # The site-pages fact alone is not the company's message.
    assert check_variant(good(facts=["f4"]), allowed, RIVALS, None) is None


def test_a_numeric_ad_id_is_read_as_text() -> None:
    got = check_variant(good(ad_id=120211), ALLOWED, RIVALS, None)
    assert got is not None and got["ad_id"] == "120211"


def test_the_test_plan_matches_the_experiment_design() -> None:
    from gtm_crawler.experiments import baseline

    rows = ad_rows("a1", 5)
    plan = split_test_plan(rows, "a1", SETTINGS.reasoning)
    start = LAST + timedelta(days=1)
    base = baseline(rows, [{"platform": "meta", "campaign_id": "c1", "ad_group_id": "s1",
                            "ad_id": "a1"}], "ctr", start, None)  # fmt: skip
    assert base is not None
    need = campaigns.sample_size(base["rate"], SETTINGS.reasoning.min_relative_effect)
    assert (plan["sample_per_variant"], plan["days"]) == (need, -(-need // int(base["daily"])))
    # Fewer than 14 days of rows: no baseline, as the design would refuse.
    assert split_test_plan(ad_rows("a1", 5, n=5), "a1", SETTINGS.reasoning)["status"] == (
        "no_baseline")


def test_a_cached_answer_gets_a_fresh_test_plan(engine: Engine, company: int) -> None:
    from gtm_crawler import inference

    probe = Model({"variants": []})
    copy_workflow(engine, SETTINGS, probe.reader(), company, ads_inputs())
    fid = next(i for t, i in _ids(probe.sent[0]).items() if "ad a1" in t)
    with inference.bind(engine, company, 21, "reasoning"):  # the job's cache, as in a run
        copy_workflow(engine, SETTINGS, Model(_answer(fid)).reader(), company, ads_inputs())
    more = ads_inputs()
    more["rows"] = [{**r, "impressions": 4000} if r["ad_id"] == "a1" else r
                    for r in more["rows"]]  # same text: the cache answers
    again = Model({"variants": []})
    with inference.bind(engine, company, 22, "reasoning"):
        got = copy_workflow(engine, SETTINGS, again.reader(), company, more)
    assert again.sent == [] and got.get("reused_from_job", "x") != "x"
    assert got["recommendations"][0]["test_plan"]["baseline_ctr"] == round(5 / 4000, 6)


def test_a_falling_ad_above_the_median_is_said_to_be_falling(engine: Engine,
                                                              company: int) -> None:  # fmt: skip
    data = ads_inputs()
    long = "x" * 120
    data["creatives"] = [{**c, "primary_text": long} if c["ad_id"] == "a3" else c
                         for c in data["creatives"]]  # fmt: skip
    data["signals"] = {"items": [{"entity_level": "ad", "entity_id": "a3", "metric": "ctr",
                                  "status": "signal", "change": -0.4}]}
    model = Model({"variants": []})
    copy_workflow(engine, SETTINGS, model.reader(), company, data)
    shown = {t for t in _ids(model.sent[0])}
    a3 = next(t for t in shown if "ad a3" in t)
    assert "click rate fell" in a3 and "median" not in a3


def test_a_landing_page_without_its_trailing_slash_is_the_same_page(engine: Engine,
                                                                     company: int) -> None:
    ids = _shown(engine, company, brief_inputs())
    got = campaign_workflow(engine, SETTINGS,
                            Model(_brief(ids, landing_page="https://acme.example/signup/")
                                  ).reader(), company, brief_inputs())  # fmt: skip
    assert got["status"] == "inferred"


def test_competitor_ads_are_read_live(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from gtm_crawler import reasoning
    from gtm_crawler.market.ads import AdView

    fresh = AdView("meta", "77", "adv", "https://www.facebook.com/ads/library/?id=77",
                   "rival0.example", [{"fields": {"headline": "Brand new ad", "body": "b"}}])
    monkeypatch.setattr(reasoning, "load_ads", lambda e, domains: [fresh]
                        if list(domains) == ["rival0.example"] else [])  # fmt: skip
    stale = [{"domain": "rival0.example", "name": "RivalA", "pack": {"ads": {"ads": {
        "status": "unavailable"}}}}]  # fmt: skip
    (got,) = reasoning.live_ads(engine, stale)
    (fact,) = competitor_ad_facts([got])
    assert "Brand new ad" in fact["text"]


def test_an_audience_may_rest_on_who_the_company_serves(engine: Engine, company: int) -> None:
    serves = _bip([_field("company_name", "Company name", "Acme", "Verified", "user"),
                   _field("selling_points", "Selling points", ["Book meetings fast"]),
                   _field("customer_type", "Customer type", "b2b")])  # fmt: skip
    data = brief_inputs(bip=serves, rivals=[])
    ids = _shown(engine, company, data)
    who = next(i for t, i in ids.items() if "Customer type" in t)
    out = _brief_own(ids, audience={"text": "B2B teams", "facts": [who]})
    got = campaign_workflow(engine, SETTINGS, Model(out).reader(), company, data)
    assert got["status"] == "inferred"


def test_a_versus_line_without_competitor_evidence_is_dropped(engine: Engine,
                                                              company: int) -> None:
    alone = brief_inputs(rivals=[])
    ids = _shown(engine, company, alone)
    own = next(i for t, i in ids.items() if "Selling points" in t)
    out = _brief_own(ids, angle={"text": "No back and forth",
                                 "versus": "Competitors focus on feature lists", "facts": [own]})
    got = campaign_workflow(engine, SETTINGS, Model(out).reader(), company, alone)
    assert "versus" not in got["recommendations"][0]["brief"]["angle"]


def test_fact_ids_written_in_the_text_are_citations_not_placeholders() -> None:
    got = check_variant(good(primary_text="Share one link [f1]. People pick a time (f2).",
                             facts=["f1"]), ALLOWED, RIVALS, None)  # fmt: skip
    assert got is not None
    assert got["primary_text"] == "Share one link. People pick a time."
    assert got["facts"] == ["f1", "f2"]
    # A real placeholder is still refused, and so is an id no fact has.
    assert check_variant(good(primary_text="Hi [name], book now"), ALLOWED, RIVALS, None) is None
    assert check_variant(good(primary_text="Book now [f9]"), ALLOWED, RIVALS, None) is None


def test_variants_promising_outcomes_are_dropped_even_when_the_site_says_so() -> None:
    site = _fact(YOU, "Acme", ["positioning"], "value_propositions", "value propositions",
                 "Acme · value propositions: 90% placement rate; job placement in Canada; "
                 "we help students secure visas and jobs; placement assistance",
                 None, [], "found")  # fmt: skip
    site["id"] = "f9"
    allowed = {**ALLOWED, "f9": site}
    for change in ({"headline": "90% Placement Rate"},
                   {"primary_text": "We help students secure visas and jobs abroad."},
                   {"primary_text": "IELTS training and job placement in Canada."},
                   {"headline": "Get hired in 60 days"}, {"headline": "100% job guarantee"},
                   {"primary_text": "Gain hands-on experience and job placements."}):
        assert check_variant(good(facts=["f9"], **change), allowed, RIVALS, None) is None, change
    kept = check_variant(good(facts=["f9"], primary_text="Courses with placement assistance."),
                         allowed, RIVALS, None)  # fmt: skip
    assert kept is not None
    assert promises("Placed students: 95%") and not promises("Placement assistance included")


def test_ad_sets_keep_a_few_plain_interest_keywords(engine: Engine, company: int) -> None:
    ids = _shown(engine, company, brief_inputs())
    answer = _brief(ids)
    answer["ad_sets"][0]["interests"] = [" AutoCAD ", "", 7, "x" * 61, "IELTS", "Revit",
                                         "SolidWorks", "CATIA", "Python"]
    got = campaign_workflow(engine, SETTINGS, Model(answer).reader(), company, brief_inputs())
    sets = got["recommendations"][0]["brief"]["ad_sets"]
    assert sets[0]["interests"] == ["AutoCAD", "IELTS", "Revit", "SolidWorks", "CATIA"]
    assert sets[1]["interests"] == []
