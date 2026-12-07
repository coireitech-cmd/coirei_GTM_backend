from __future__ import annotations

import json
import uuid

import httpx
import pytest
from sqlalchemy import Engine

from gtm_crawler import strategy
from gtm_crawler.extract.llm import PageReader
from gtm_crawler.strategy_plays import (
    NO_PLAY,
    PROFILE_WHO,
    choices,
    claims_ok,
    contacts_ok,
    draft_format,
    field_ok,
    observation,
    outline_prompt,
    outside_rivals,
    placeholders_ok,
    play_prompt,
    profile_who,
    quotes_ok,
    validate_outlines,
    validate_play,
    write_plan,
)

from . import test_analysis as ana
from .test_strategy_write import by_id, fact
from .test_voc import LLM, FakeModel, reader


def test_draft_format_by_channel() -> None:
    assert [draft_format(c) for c in ("Cold email", "LinkedIn", "X (formerly Twitter)",
            "Landing page", "Website", "WhatsApp", "Instagram DM", "Podcast")] == [
        "email", "post", "post", "landing", "landing", "message", "message", "post"]  # fmt: skip


def test_claims_need_a_fact_that_says_them() -> None:
    facts = [fact("f1", "Acme · pricing: free plan; 14-day trial")]
    assert claims_ok("Start on the free plan", facts)
    assert claims_ok("Try the 14-day trial", facts)
    assert not claims_ok("Money-back guarantee", facts)
    assert not claims_ok("The best CRM for shops", facts)
    assert not claims_ok("20% off this month", facts)


def test_quotes_contacts_and_placeholders() -> None:
    facts = [fact("f1", 'Acme · testimonial: "saved us ten hours a week" — mail hi@acme.io')]
    assert quotes_ok('As one shop said, "saved us ten hours a week".', facts)
    assert not quotes_ok('"Doubled our sales in a month" says a shop.', facts)
    assert contacts_ok("Write to hi@acme.io", facts, set())
    assert not contacts_ok("Call +1 415 555 0100", facts, set())
    assert contacts_ok("See https://acme.io/pricing", facts, {"acme.io"})
    assert not contacts_ok("See https://other.example", facts, {"acme.io"})
    assert placeholders_ok("Hi {first_name}, {company} sells shoes")
    assert not placeholders_ok("Hi {name}")


def test_a_step_that_describes_a_rival_is_an_observation() -> None:
    names = {"nike", "acme"}
    assert observation("Nike posts films weekly", names)
    assert observation("Competitors are active on YouTube", names)
    assert not observation("Publish a fitting guide on YouTube", names)
    assert not observation("on YouTube, publish a guide", {"On"})  # a short name as written
    assert observation("On posts films weekly", {"On"})


def test_field_ok_checks_numbers_and_rival_names() -> None:
    facts = [fact("f1", "Acme · 3 plans from 29 a month")]
    assert field_ok("Three plans, from 29 a month", facts, {"nike"}, set())
    assert not field_ok("Plans from 49 a month", facts, {"nike"}, set())
    assert not field_ok("Better than Nike", facts, {"nike"}, set())
    assert field_ok("Nikelodeon fans welcome", facts, {"nike"}, set())
    assert not field_ok("Our spend is low", facts, set(), set())
    assert field_ok("Comment on rival videos", facts, {"On", "Rothy's"}, set())
    assert not field_ok("Better than On", facts, {"On"}, set())
    assert not field_ok("Unlike rothy's flats", facts, {"Rothy's"}, set())


def test_a_rival_a_shown_fact_names_is_no_outsider() -> None:
    facts = [fact("f1", "Acme · shoes", name="Acme"),
             fact("f2", "YouTube: Nike 25 posts, Baabuk 1 post", key="signal.channel"),
             fact("f3", "Nike · price", party="nike.com", name="Nike"),
             fact("f4", "Baabuk · price", party="baabuk.com", name="Baabuk"),
             fact("f5", "On · price", party="on.com", name="On")]  # fmt: skip
    assert outside_rivals(facts, facts[:2]) == {"On"}
    assert outside_rivals(facts, [facts[0], facts[3]]) == {"Nike", "On"}


def test_contacts_match_addresses_and_phones_precisely() -> None:
    facts = [fact("f1", "Acme · mail hi@acme.io, call (415) 555-0100")]
    assert contacts_ok("Write (hi@acme.io)", facts, set())
    assert contacts_ok('Write "hi@acme.io".', facts, set())
    assert contacts_ok("Open 2025 - 2026, since 2024-11-28", facts, set())
    assert contacts_ok("Call (415) 555-0100", facts, set())
    assert not contacts_ok("Call (415) 555-0199", facts, set())
    assert not contacts_ok("Call +1 415 555 0100", facts, set())


def test_claims_and_quotes_match_whole_words_and_punctuation() -> None:
    assert not claims_ok("Try the trial", [fact("f1", "industrial supplies")])
    assert not claims_ok("Be free", [fact("f1", "freedom to roam")])
    assert not claims_ok("The best shoes", [fact("f1", "best-selling shoes")])
    assert claims_ok("20%  off today", [fact("f1", "20% off")])
    facts = [fact("f1", 'one said "saved us ten hours a week" and it’s true')]
    assert quotes_ok('"saved us ten hours a week."', facts)
    assert quotes_ok('"saved us ten hours a week," they said', facts)
    assert quotes_ok("“it's true so far”", [fact("f2", 'yes: "it’s true so far", and more')])


def test_a_hyphenated_claim_needs_a_fact_that_says_it() -> None:
    none = [fact("f1", "Acme sells shoes")]
    for text in ("our best-selling course", "risk-free", "award-winning", "fastest-growing"):
        assert not claims_ok(text, none)
    assert not claims_ok("Try it free", [fact("f1", "sugar-free")])
    assert not claims_ok("The best shoes", [fact("f1", "best-selling shoes")])
    assert claims_ok("best-selling", [fact("f1", "our best-selling shoes")])
    assert claims_ok("Money-back guarantee", [fact("f1", "A money-back guarantee")])


def _kept(pains: bool = True) -> tuple[dict, dict]:
    parts = {
        "icp": {"segments": [{"segment": "SMB shops", "text": "Small shops", "facts": ["f2"],
                              "status": "inferred"}],
                "personas": [], "lead_pains": [{"aspect": "support", "text": "Slow replies",
                                                "whose": ["On"], "facts": ["f3"],
                                                "status": "inferred"}] if pains else []},
        "channels": {"channels": [{"channel": "LinkedIn", "text": "B2B", "facts": ["f4"],
                                   "status": "inferred"}], "content": []},
    }  # fmt: skip
    allowed = by_id(fact("f1", "Acme · 14 day setup"), fact("f2", "Shops"), fact("f3", "Voice"),
                    fact("f4", "LinkedIn"))  # fmt: skip
    return choices(parts), allowed


def _play(**kw: object) -> dict:
    return {"segment": "SMB shops", "pain": "support", "channel": "LinkedIn",
            "message": "Setup in a day", "kpi": "demo requests", "measure": "requests a week",
            "facts": ["f1"], **kw}  # fmt: skip


def test_outlines_pick_who_pain_and_channel_from_the_kept_parts() -> None:
    ch, allowed = _kept()
    assert [i["label"] for i in ch["who"]] == ["SMB shops"]
    system, user = outline_prompt(ch, list(allowed.values()))
    assert (
        "[f1] Acme" in user
        and 'who: "SMB shops" (Small shops)' in user
        and 'pain: "support"' in user
    )
    assert 'channel: "LinkedIn"' in user and "up to 3 plays" in system
    plays, dropped = validate_outlines({"plays": [
        _play(channel="linkedin ", facts=["f1", "f9"]),
        _play(segment="Enterprises", pain=None),
        _play(pain="price", channel="Email"),
    ]}, ch, allowed)  # fmt: skip
    assert [(p["segment"], p["pain"], p["whose"], p["channel"]) for p in plays] == [
        ("SMB shops", "support", ["On"], "LinkedIn")]  # fmt: skip
    assert dropped == 2 and plays[0]["facts"] == ["f1", "f2", "f3"]


def test_a_play_needs_no_customer_voice() -> None:
    ch, allowed = _kept(pains=False)
    plays, dropped = validate_outlines({"plays": [
        _play(pain="none"), _play(pain=None, channel="LinkedIn (x)"), _play(pain="Slow replies"),
    ]}, ch, allowed)  # fmt: skip
    assert [(p["pain"], p["whose"]) for p in plays] == [(None, None)] and dropped == 2
    # with no pain to pick from, a pain the model makes up is left out, not the play
    plays, _ = validate_outlines({"plays": [_play(pain="Slow replies")]}, ch, allowed)
    assert [(p["segment"], p["pain"]) for p in plays] == [("SMB shops", None)]


def test_outline_text_needs_its_facts_and_a_bad_baseline_drops_alone() -> None:
    ch, allowed = _kept()
    assert validate_outlines({"plays": [_play(message="Setup in 3 days")]}, ch, allowed)[1] == 1
    assert validate_outlines({"plays": [_play(measure="")]}, ch, allowed)[1] == 1
    plays, _ = validate_outlines({"plays": [_play(baseline="9 a week")]}, ch, allowed)
    assert plays and "baseline" not in plays[0]
    plays, _ = validate_outlines({"plays": [_play(message="Setup in 14 days (f1)", baseline="14")]},
                                 ch, allowed)  # fmt: skip
    assert plays[0]["message"] == "Setup in 14 days" and plays[0]["baseline"] == "14"
    no_channels = {**ch, "channels": []}
    assert validate_outlines(
        {"plays": [_play(channel="LinkedIn", facts=["f4"])]}, no_channels, allowed
    )[0]
    assert not validate_outlines({"plays": [_play(channel="Radio")]}, no_channels, allowed)[0]


def test_outline_shapes_dedupe_and_cap() -> None:
    ch, allowed = _kept()
    ch["who"] += [{"label": f"S{n}", "facts": ["f2"], "text": "t"} for n in range(4)]
    plays, dropped = validate_outlines(
        {"plays": {"1": _play(), "2": _play(pain=None)}}, ch, allowed
    )
    assert len(plays) == 1 and dropped == 1
    five = [_play(segment=f"S{n}") for n in range(4)] + [_play()]
    plays, _ = validate_outlines({"plays": five}, ch, allowed)
    assert [p["segment"] for p in plays] == ["S0", "S1", "S2"]
    assert validate_outlines("junk", ch, allowed) == ([], 0)


def test_outlines_match_labels_the_way_the_model_writes_them() -> None:
    ch, allowed = _kept()
    ch["who"][0]["label"] = "Small sales teams (SMB)"
    for seg in ("Small sales teams", "Small sales teams (SMB)", "Small sales teams - Small shops"):
        assert validate_outlines({"plays": [_play(segment=seg)]}, ch, allowed)[0]
    ch, allowed = _kept()
    for seg, pain in (
        ("SMB shops - Small shops", "support - Slow replies"),
        ("SMB shops", "Slow replies"),
    ):
        plays, _ = validate_outlines({"plays": [_play(segment=seg, pain=pain)]}, ch, allowed)
        assert plays and plays[0]["segment"] == "SMB shops" and plays[0]["whose"] == ["On"]
    assert not validate_outlines({"plays": [_play(segment="SMB")]}, ch, allowed)[0]


def test_an_exact_label_wins_and_a_shortened_one_needs_to_be_unambiguous() -> None:
    ch, allowed = _kept()
    ch["who"] = [{**ch["who"][0], "label": f"Small sales teams ({r})"} for r in ("SMB", "EMEA")]
    got = validate_outlines({"plays": [_play(segment="Small sales teams (EMEA)")]}, ch, allowed)
    assert got[0][0]["segment"] == "Small sales teams (EMEA)"
    assert validate_outlines({"plays": [_play(segment="Small sales teams")]}, ch, allowed)[1] == 1
    ch["who"] = ch["who"][:1]
    assert validate_outlines({"plays": [_play(segment="Small sales teams")]}, ch, allowed)[0]


def _outline() -> dict:
    return {"segment": "SMB shops", "pain": None, "whose": None, "message": "m",
            "channel": "Cold email", "kpi": "k", "measure": "x", "facts": ["f1"]}  # fmt: skip


def _answer(**kw: object) -> dict:
    draft = {"subject": "Setup in 14 days", "body": "Hi {first_name}, setup takes 14 days."}
    return {"first_step": "Email 20 shops this week", "days_30": "Publish a setup guide",
            "days_60": "Add a pricing page", "days_90": "Run a webinar (f2)", "draft": draft,
            **kw}  # fmt: skip


def _plays(answer: object, **kw: object) -> tuple[dict | None, int]:
    allowed = by_id(fact("f1", "Acme · 14 day setup, 20 shops"), fact("f2", "Voice"),
                    fact("f3", "Zoho · free plan", party="zoho", name="Zoho"))  # fmt: skip
    return validate_play(answer, _outline(), allowed, kw.get("rivals", set()),  # type: ignore
                         {"acme.io"}, {"nike", "acme"})  # fmt: skip


def test_a_play_keeps_good_steps_and_drops_bad_fields() -> None:
    play, dropped = _plays(_answer(days_30="Nike posts daily", days_60="Sign 50 shops"))
    assert play and play["first_step"].startswith("Email")
    assert play["days_30"] is None and play["days_60"] is None and play["days_90"]
    assert play["draft"]["format"] == "email" and set(play["draft"]) == {
        "format",
        "subject",
        "body",
    }
    assert dropped == 2 and play["note"] is None and play["status"] == "inferred"
    assert play["facts"] == ["f1", "f2"] and play["segment"] == "SMB shops"


def test_inline_ids_are_cited_stripped_and_must_be_known() -> None:
    play, dropped = _plays(_answer(days_30="Add a guide (f2)", days_60="Add a page (f9)",
                                   facts=["f1", "f2", "f9"]))  # fmt: skip
    assert play and play["days_30"] == "Add a guide" and play["days_60"] is None
    assert play["facts"] == ["f1", "f2"] and dropped == 1


def test_a_draft_that_claims_too_much_is_dropped_not_cut() -> None:
    for body in ("Unlike Zoho we are quick", "Hi {name}", "Hi " + "word " * 200,
                 "Setup with job placements for every shop",
                 "The best setup"):  # fmt: skip
        draft = {"subject": "Hello", "body": body}
        play, dropped = _plays(_answer(draft=draft), rivals={"zoho"})
        assert play and play["draft"] is None and dropped == 1
        assert play["note"] == "no draft was backed by the facts"
    play, _ = _plays(_answer(draft={"subject": "Hello"}))
    assert play and play["draft"] is None


def test_a_play_without_a_first_step_is_dropped() -> None:
    assert _plays(_answer(first_step="Rivals post daily"))[0] is None
    assert _plays("junk") == (None, 0) or _plays("junk")[0] is None


def test_play_prompt_asks_for_steps_and_the_format() -> None:
    system, user = play_prompt(_outline(), [fact("f1", "Acme · 14 day setup")])
    assert "first_step is for this week" in system and "email.body" not in system
    assert "150 words" in system and "{first_name}" in system and "[f1] Acme" in user


def test_a_draft_may_rest_on_a_fact_the_answer_lists() -> None:
    allowed = by_id(fact("f1", "Acme · 14 day setup"), fact("f2", "Acme · free trial"))
    draft = {"subject": "Hello", "body": "Try our free trial"}
    answer = _answer(first_step="Email shops this week", draft=draft)
    args = (_outline(), allowed, set(), {"acme.io"}, {"nike"})
    assert validate_play(answer, *args)[0]["draft"] is None  # type: ignore[index]
    got = validate_play({**answer, "facts": ["f2"]}, *args)[0]
    assert got and got["draft"]["body"] == "Try our free trial" and got["facts"] == ["f1", "f2"]
    assert '"facts"' in play_prompt(_outline(), list(allowed.values()))[0]


def test_a_draft_with_a_stray_placeholder_or_an_unknown_id_drops() -> None:
    for body in (
        "Hi [First Name], hello",
        "Hello [Your Name], try Acme.",
        "Hi <name>, hello",
        "Hi {{first_name}}, hello",
        "Hi {first_name}, setup takes 14 days (f9)",
    ):
        play, dropped = _plays(_answer(draft={"subject": "Hello", "body": body}))
        assert play and play["draft"] is None and dropped == 1
    assert "no brackets" in play_prompt(_outline(), [])[0]
    assert _plays(_answer(draft={"subject": "Hi {company}", "body": "Hi {first_name}"}))[0]["draft"]  # type: ignore[index]


def test_a_step_names_the_company_and_holds_no_placeholder() -> None:
    allowed = by_id(fact("f1", "Acme · 14 day setup, 20 shops", name="Acme"))
    args = (_outline(), allowed, set(), {"acme.io"}, {"nike"})
    play, dropped = validate_play(_answer(first_step="Publish {company}'s setup guide",
                                          days_30="Email {first_name} a guide"), *args)  # fmt: skip
    assert play and play["first_step"] == "Publish Acme's setup guide"
    assert play["days_30"] is None and play["days_60"] == "Add a pricing page"


def test_a_draft_names_no_rival_but_a_step_may() -> None:
    zoho = fact("f2", "Zoho · setup in 30 days", party="zoho.com", name="Zoho")
    allowed = by_id(fact("f1", "Acme · 14 day setup, 20 shops", name="Acme"), zoho)
    draft = {"subject": "Setup", "body": "Unlike Zoho, setup takes 14 days"}
    answer = _answer(days_30="Publish a guide that beats Zoho's setup", draft=draft)
    play, _ = validate_play(answer, _outline(), allowed, set(), {"acme.io"}, {"Acme", "Zoho"})
    assert play and play["days_30"] and play["draft"] is None


def test_an_id_written_as_a_word_becomes_its_party_name() -> None:
    allowed = by_id(fact("f1", "Acme · 14 day setup, 20 shops", name="Acme"),
                    fact("f2", "you · LinkedIn: 2 of 2 rivals", key="signal.channel"))  # fmt: skip
    args = (_outline(), allowed, set(), {"acme.io"}, {"nike"})
    play, _ = validate_play(_answer(first_step="Publish f1's setup guide (facts f1, f2)",
                                    days_30="Add f2's channel data"), *args)  # fmt: skip
    assert play and play["first_step"] == "Publish Acme's setup guide"
    assert play["days_30"] is None  # a signal has no name to put in
    play, _ = validate_play(_answer(first_step="Email shops, citing f1, f1 and f1"), *args)
    assert play and play["first_step"] == "Email shops, citing Acme"
    assert "never write a fact id" in play_prompt(_outline(), [])[0]


def test_a_public_draft_has_no_placeholder() -> None:
    allowed = by_id(fact("f1", "Acme · 14 day setup, 20 shops", name="Acme"))
    post = {**_outline(), "channel": "LinkedIn"}
    answer = _answer(draft={"body": "{company} sets you up in 14 days"})
    play, _ = validate_play(answer, post, allowed, set(), {"acme.io"}, {"nike"})
    assert play and play["draft"] is None
    system = play_prompt(post, [])[0]
    assert "no placeholders" in system and "{first_name}" not in system
    assert "the reader's company" in play_prompt(_outline(), [])[0]
    assert "does today" in system and "no rival" in system


def test_a_draft_quotes_no_review_or_signal_numbers() -> None:
    allowed = by_id(fact("f1", "Acme · 14 day setup, 20 shops", name="Acme"),
                    fact("f2", "Acme customers · quality: 21% complain", key="voice.quality"),
                    fact("f3", "risk: nike.com 42% praise", key="signal.voice"))  # fmt: skip
    args = (_outline(), allowed, set(), {"acme.io"}, {"nike"})
    bad = _answer(draft={"subject": "Quality", "body": "Only 21% complain, setup in 14 days"},
                  days_30="Fix the 21% quality complaints", facts=["f2", "f3"])  # fmt: skip
    play, _ = validate_play(bad, *args)
    assert play and play["draft"] is None and play["days_30"]  # steps may use them
    assert "review" in play_prompt(_outline(), [])[0]


def _job(tag: str, icp: bool = True) -> tuple[list[dict], dict]:
    """All the facts and parts 1-3 of a company with two kept segments and two channels."""
    facts = [
        fact("f1", f"Acme · price: 9 euro a month ({tag})"),
        fact("f2", f"Acme · target market: shops ({tag})", parts=("icp",)),
        fact("f3", f"Acme · pitch: setup in a day ({tag})", parts=("positioning",)),
        fact("f4", f"Zoho · price: free plan ({tag})", party="zoho.com", name="Zoho"),
    ]
    seg = {"text": "Small shops", "facts": ["f2"], "status": "inferred"}
    parts = {
        "positioning": strategy._unavailable("none"),
        "icp": {"status": "inferred", "segments": [{**seg, "segment": "SMB shops"},
                                                   {**seg, "segment": "Agencies"}],
                "personas": [], "lead_pains": []} if icp else strategy._unavailable("no icp"),
        "channels": {"status": "inferred", "content": [], "channels": [
            {"channel": c, "text": "t", "facts": ["f1"], "status": "inferred"}
            for c in ("Cold email", "LinkedIn")]},
    }  # fmt: skip
    return facts, parts


OUTLINE = {
    "offer": [{"text": "Undercut Zoho with the 9 euro plan", "facts": ["f1", "f4"]}],
    "plays": [{"segment": seg, "pain": None, "message": "Setup in a day", "channel": ch,
               "kpi": "replies", "measure": "replies a week", "facts": ["f1"]}
              for seg, ch in (("SMB shops", "Cold email"), ("Agencies", "LinkedIn"))],
}  # fmt: skip
STEP = {"first_step": "Email ten shops", "days_30": "Publish a setup guide",
        "days_60": "Add a pricing page", "days_90": "Run a webinar", "facts": ["f3"]}  # fmt: skip


@pytest.mark.db
def test_write_plan_outlines_then_one_call_per_play(engine: Engine) -> None:
    facts, parts = _job(uuid.uuid4().hex[:6])
    model = FakeModel(
        json.dumps(OUTLINE),
        json.dumps({**STEP, "draft": {"subject": "Setup in a day",
                                      "body": "Hi {first_name}, Acme sets up in a day."}}),
        json.dumps({**STEP, "draft": {"body": "Agencies: set up a shop in a day."}}),
    )  # fmt: skip
    got = write_plan(reader(model), engine, facts, parts, LLM)
    assert len(model.requests) == 3 and got["status"] == "inferred" and got["note"] is None
    assert [i["text"] for i in got["offer"]] == ["Undercut Zoho with the 9 euro plan"]
    assert [p["rank"] for p in got["plays"]] == [1, 2]
    assert [p["draft"]["format"] for p in got["plays"]] == ["email", "post"]
    assert got["plays"][0]["facts"] == ["f1", "f2", "f3"]
    outline_user = model.requests[0]["messages"][1]["content"]
    assert 'who: "SMB shops"' in outline_user and "[f3]" not in outline_user
    assert "[f3] Acme · pitch" in model.requests[1]["messages"][1]["content"]  # own positioning
    again = FakeModel()
    assert write_plan(reader(again), engine, facts, parts, LLM) == got
    assert again.requests == []  # every call cached


@pytest.mark.db
def test_write_plan_without_segments_keeps_the_offer_and_says_why(engine: Engine) -> None:
    facts, parts = _job(uuid.uuid4().hex[:6], icp=False)
    model = FakeModel(json.dumps({"offer": OUTLINE["offer"]}))
    got = write_plan(reader(model), engine, facts, parts, LLM)
    assert len(model.requests) == 1 and '"plays"' not in model.requests[0]["messages"][0]["content"]
    assert got["status"] == "inferred" and got["offer"] and got["plays"] == []
    assert got["note"] == NO_PLAY == "no play was backed by the facts"


def test_profile_who_reads_the_company_own_customer_fields() -> None:
    facts = [
        fact("f1", "Acme · Customer type (B2B, B2C): b2c", key="customer_type"),
        fact("f2", "Acme · x: SMB shops; Agencies", key="target_segments"),
        fact("f3", "Zoho · x: Enterprises", party="zoho.com", key="target_segments"),
        fact("f4", "Acme · x: 9 euro", key="price"),
    ]
    facts[0]["label"] = "Customer type (B2B, B2C)"
    who = profile_who(facts)
    assert [w["label"] for w in who] == ["SMB shops", "Agencies", "b2c"]
    assert who[0]["facts"] == ["f2"] and who[2]["facts"] == ["f1"]
    assert profile_who(facts[2:]) == []


@pytest.mark.db
def test_write_plan_without_segments_aims_at_the_profile_customers(engine: Engine) -> None:
    facts, parts = _job(uuid.uuid4().hex[:6], icp=False)
    facts.append(fact("f5", "Acme · x: SMB shops", key="target_segments", parts=("icp",)))
    model = FakeModel(
        json.dumps(OUTLINE),
        json.dumps(
            {
                **STEP,
                "draft": {
                    "subject": "Setup in a day",
                    "body": "Hi {first_name}, Acme sets up in a day.",
                },
            }
        ),
    )
    got = write_plan(reader(model), engine, facts, parts, LLM)
    assert 'who: "SMB shops"' in model.requests[0]["messages"][1]["content"]
    assert [p["segment"] for p in got["plays"]] == ["SMB shops"]  # "Agencies" is no pick
    assert "f5" in got["plays"][0]["facts"] and got["note"] == PROFILE_WHO


@pytest.mark.db
def test_write_plan_stops_asking_after_the_model_fails(engine: Engine) -> None:
    facts, parts = _job(uuid.uuid4().hex[:6])
    asked: list[httpx.Request] = []

    def model(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        if len(asked) > 1:
            return httpx.Response(400)
        return ana.reply(OUTLINE)

    got = write_plan(PageReader(LLM, httpx.MockTransport(model)), engine, facts, parts, LLM)
    assert len(asked) == 2 and got["plays"] == [] and got["offer"]
    assert got["note"] == "the model was unavailable"


def _one_play(engine: Engine, step: str, body: str) -> dict:
    """write_plan over ``_job`` plus a signal of yours citing Zoho's page, one play citing
    Zoho's fact, its first step ``step`` and its draft body ``body``."""
    tag = uuid.uuid4().hex[:6]
    facts, parts = _job(tag)
    sig = {**fact("f5", f"you vs rivals · price ({tag})", key="signal.price"),
           "status": "derived", "citations": [{"url": "https://www.zoho.com/pricing"}]}  # fmt: skip
    outline = {**OUTLINE, "plays": [{**OUTLINE["plays"][0], "facts": ["f1", "f4"]}]}
    play = {**STEP, "first_step": step, "draft": {"subject": "Setup in a day", "body": body}}
    model = FakeModel(json.dumps(outline), json.dumps(play))
    return write_plan(reader(model), engine, [*facts, sig], parts, LLM)


@pytest.mark.db
def test_a_signal_citing_a_rival_does_not_make_its_host_your_own(engine: Engine) -> None:
    got = _one_play(engine, "Email ten shops", "Compare at https://zoho.com/compare")
    assert got["plays"] and got["plays"][0]["draft"] is None


@pytest.mark.db
def test_a_step_opening_with_you_is_no_observation(engine: Engine) -> None:
    got = _one_play(engine, "You email ten shops", "Hi {first_name}, setup in a day")
    assert got["plays"] and got["plays"][0]["first_step"] == "You email ten shops"


def test_outlines_take_a_written_null_pain_and_a_plural_segment() -> None:
    # Skill Across, 2026-12-02: "pain": "Null" and "Small business owners" for the listed
    # "Small business owner" dropped every play.
    ch, allowed = _kept()
    ch["who"][0]["label"] = "Small business owner in engineering"
    for pain in ("Null", "none", "N/A", None):
        seg = "Small business owners in engineering"
        plays, _ = validate_outlines({"plays": [_play(segment=seg, pain=pain)]}, ch, allowed)
        assert plays and plays[0]["pain"] is None, pain
    plays, _ = validate_outlines({"plays": [_play(segment=seg, pain="Training quality")]}, ch,
                                 allowed)  # Skill Across, 2026-12-03: a made-up pain
    assert [(p["segment"], p["pain"]) for p in plays] == [("Small business owner in engineering",
                                                          None)]
