"""Writing a strategy part (strategy.py): the prompt, the cache and the validator."""

import asyncio
import json
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine

from gtm_crawler import strategy
from gtm_crawler.analysis import NO_MODEL
from gtm_crawler.extract.llm import PageReader
from gtm_crawler.market.ads import FORBIDDEN
from gtm_crawler.strategy import (
    NO_VOICE,
    PARTS,
    PROMPT_VERSION,
    RULES,
    WORDS,
    _system,
    numbers,
    thin,
    validate,
    voice_note,
    write_part,
)
from gtm_crawler.strategy_facts import for_part, gather
from gtm_crawler.strategy_plays import outline_prompt, play_prompt

from .test_crawl import settings_for
from .test_strategy_facts import PACK, _bip, _field
from .test_voc import LLM, FakeModel, reader


def fact(fid: str, text: str, party: str = "you", parts: tuple[str, ...] = ("plan",),
         confirmed: bool | None = None, name: str | None = None, key: str = "k"
         ) -> dict[str, Any]:  # fmt: skip
    return {"id": fid, "party": party, "name": name or party, "parts": list(parts),
            "key": key, "label": "x", "text": text,
            "citations": [{"url": "https://x.example", "quote": text}],
            "status": "found", "confirmed": confirmed, "from": []}  # fmt: skip


def by_id(*facts: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {f["id"]: f for f in facts}


def test_numbers_ignore_names_and_join_thousands() -> None:
    assert numbers("G2 says ₹121,000/mo for 3 seats") == {"121000", "3"}
    assert numbers("cites f12 and H264, grows 1.5x") == {"1.5"}


def test_validate_drops_uncited_forbidden_and_unknown_numbers() -> None:
    allowed = by_id(fact("f1", "Brevo · price: €9/month", party="brevo.com"))
    kept, dropped = validate("plan", {"offer": [
        {"text": "Match Brevo's 9 euro entry", "facts": ["f1"]},       # kept
        {"text": "Start at 5 euro", "facts": ["f1"]},                  # unknown number
        {"text": "Lift conversions", "facts": ["f1"]},                 # forbidden
        {"text": "Offer a trial", "facts": []},                        # uncited
    ]}, allowed)  # fmt: skip
    assert [i["text"] for i in kept["offer"]] == ["Match Brevo's 9 euro entry"]
    assert dropped == 3 and kept["offer"][0]["status"] == "inferred"


def test_validate_drops_items_citing_facts_the_part_did_not_get() -> None:
    allowed = by_id(fact("f1", "Acme · pitch: email for shops", parts=("positioning",)),
                    fact("f2", "Brevo · pitch: email for all", party="brevo.com",
                         parts=("positioning",), name="Brevo"))  # fmt: skip
    good = {"rival": "Brevo", "text": "Shops, not everyone", "facts": ["f1", "f2"]}
    more = [{**good, "text": f"Shops, not everyone ({c})"} for c in "abcde"]
    kept, dropped = validate("positioning", {
        "statement": [{"text": "Email for shops", "facts": ["f1"]},
                      {"text": "Email for small shops", "facts": ["f1"]}],
        "versus": [good, {"rival": "Brevo", "text": "Cheaper", "facts": ["f1", "f9"]},
                   {"text": "No rival named", "facts": ["f2"]}, "not an item",
                   {"rival": "Brevo", "text": "Shops first", "facts": "f1"},
                   {**good, "text": " SHOPS, not everyone", "rival": "brevo"}] + more,
        "messages": "not a list",
    }, allowed)  # fmt: skip
    assert [i["text"] for i in kept["statement"]] == ["Email for shops"]  # at most one
    # the casefolded repeat of the first is not kept: the cap holds five different items
    assert [i["text"] for i in kept["versus"]] == ["Shops, not everyone"] + [
        f"Shops, not everyone ({c})" for c in "abcd"]  # fmt: skip
    assert kept["messages"] == [] and kept["proof"] == []
    assert dropped == 4  # unknown id, no rival, not a dict, facts not a list


def test_validate_rival_must_be_a_cited_competitor() -> None:
    allowed = by_id(fact("f1", "Acme · pitch: email for shops", parts=("positioning",)),
                    fact("f2", "Brevo · pitch: email for all", party="brevo.com",
                         parts=("positioning",), name="Brevo"))  # fmt: skip
    kept, dropped = validate("positioning", {"versus": [
        {"rival": "BREVO", "text": "Shops, not everyone", "facts": ["f2"]},   # kept
        {"rival": "Zoho", "text": "Zoho is for all", "facts": ["f1", "f2"]},  # invented rival
        {"rival": "Brevo", "text": "Brevo is for all", "facts": ["f1"]},      # not cited
        {"rival": "brevo.com", "text": "Brevo is for all", "facts": ["f2"]},  # not its name
    ]}, allowed)  # fmt: skip
    assert [i["rival"] for i in kept["versus"]] == ["BREVO"] and dropped == 3


def test_validate_drops_items_citing_only_who_the_company_is() -> None:
    allowed = by_id(fact("f1", "Acme · Company name: Acme", key="company_name"),
                    fact("f2", "Acme · Industry: CRM", key="market_domain"),
                    fact("f3", "Brevo · price: €9/month", party="brevo.com"))  # fmt: skip
    kept, dropped = validate("plan", {"offer": [
        {"text": "Sell the CRM", "facts": ["f1", "f2"]},       # identity only
        {"text": "Undercut Brevo's 9 euro", "facts": ["f1", "f3"]},
    ]}, allowed)  # fmt: skip
    assert [i["text"] for i in kept["offer"]] == ["Undercut Brevo's 9 euro"] and dropped == 1


def signal(fid: str, text: str, based: list[str], parts: tuple[str, ...]) -> dict[str, Any]:
    return {**fact(fid, text, parts=parts, key="signal.voice"), "status": "derived",
            "from": based}  # fmt: skip


def test_validate_items_about_you_need_a_fact_of_yours() -> None:
    # Live eval: Tartine's proof was a rival's award, iTechPanda's a rival's certificate.
    allowed = by_id(
        fact("f1", "Acme · proof: founded in 2002", parts=("positioning", "icp")),
        fact("f2", "Crumb · proof: Best Pastry Shop in Orange County", party="crumb.com",
             parts=("positioning", "icp"), name="Crumb"),
        fact("f3", "Acme · Company name: Acme", key="company_name", parts=("positioning", "icp")),
        signal("f4", "open angle: carbon labels", [], ("positioning", "icp")),
        fact("f5", "Crumb · buyer roles: parents", party="crumb.com", parts=("icp",),
             name="Crumb"),
    )  # fmt: skip
    kept, dropped = validate("positioning", {"proof": [
        {"text": "Founded in 2002", "facts": ["f1"]},                         # kept
        {"text": "Best Pastry Shop in Orange County", "facts": ["f2"]},      # a rival's
        {"text": "Best Pastry Shop in Orange County", "facts": ["f2", "f3"]},  # + identity
        {"text": "Carbon labels", "facts": ["f4", "f2"]},                     # signal + rival
    ], "versus": [{"rival": "Crumb", "text": "Crumb wins awards", "facts": ["f2"]}],
    }, allowed)  # fmt: skip
    assert [i["text"] for i in kept["proof"]] == ["Founded in 2002"] and dropped == 3
    assert len(kept["versus"]) == 1  # where you stand against a rival rests on its facts
    kept, dropped = validate("icp", {"personas": [
        {"role": "Parent", "text": "Buys for school", "facts": ["f5"]},
    ], "segments": [{"segment": "Parents", "text": "Buy for school", "facts": ["f5", "f3"]}],
    }, allowed)  # fmt: skip
    assert kept["personas"] == [] and kept["segments"] == [] and dropped == 2


def test_validate_fact_ids_in_the_text_are_cited_and_taken_out() -> None:
    allowed = by_id(fact("f1", "Acme · pitch: email for shops", parts=("positioning",)),
                    fact("f2", "Brevo · pitch: email for all", party="brevo.com",
                         parts=("positioning",), name="Brevo"))  # fmt: skip
    kept, dropped = validate("positioning", {"messages": [
        {"segment": "shops", "text": "Email for shops (f1), not for all [f2].", "facts": ["f1"]},
        {"segment": "shops", "text": "Shops first, f2 and f9", "facts": ["f1"]},  # f9 not given
    ]}, allowed)  # fmt: skip
    assert dropped == 1 and kept["messages"] == [{
        "text": "Email for shops, not for all.", "segment": "shops", "facts": ["f1", "f2"],
        "status": "inferred"}]  # fmt: skip


def test_validate_lead_pains_rest_on_customer_voice_and_say_whose() -> None:
    parts = ("icp", "positioning")
    allowed = by_id(
        fact("f1", "Acme · target market: shops", parts=parts),
        fact("f2", "On customers · support: 4 pains, 0 praise of 20 opinions", party="on.com",
             parts=parts, name="On", key="voice.support"),
        fact("f3", "Acme customers · support: 1 pains, 0 praise of 3 opinions (thin)",
             parts=parts, name="Acme", key="voice.support"),
        signal("f4", "opening: support — on.com: 20% complain about support", ["f2"], parts),
        fact("f5", "Rex · industries: software", party="rex.com", parts=parts, name="Rex"),
        signal("f6", "opening: support — on.com: complain (thin); yours: none (thin)",
               ["f3"], parts),
    )  # fmt: skip
    kept, dropped = validate("icp", {"lead_pains": [
        {"aspect": "support", "text": "Slow support at rivals", "facts": ["f4"]},   # kept
        {"aspect": "support", "text": "Support is slow", "facts": ["f3"]},          # thin only
        {"aspect": "fit", "text": "Courses miss the industry", "facts": ["f5", "f1"]},  # no voice
    ]}, allowed)  # fmt: skip
    assert [(i["text"], i["whose"]) for i in kept["lead_pains"]] == [
        ("Slow support at rivals", ["On"])] and dropped == 2  # fmt: skip
    kept, dropped = validate("positioning", {"proof": [
        {"text": "No complaints about support", "facts": ["f6", "f3"]},  # thin voice only
        {"text": "Shops say support is slow", "facts": ["f3", "f1"]},     # kept: f1 too
    ]}, allowed)  # fmt: skip
    assert [i["text"] for i in kept["proof"]] == ["Shops say support is slow"] and dropped == 1


def test_validate_channels_say_no_cadence_and_rivals_there_needs_their_posts() -> None:
    allowed = by_id(
        {**fact("f1", "Nike · channels: YouTube 25 posts/90 days; Instagram linked, posts not "
                "collected", party="nike.com", parts=("channels",), name="Nike",
                key="marketing.channels"),
         "value": {"YouTube": {"items_90d": 25, "last_post": "2026-11-01"},
                   "Instagram": {"note": "linked; no post collected", "items_90d": 0}}},
        fact("f2", "Acme · topics: shoes (12)", parts=("channels",)),
    )  # fmt: skip
    kept, dropped = validate("channels", {
        "channels": [{"channel": "YouTube", "cadence": "Daily", "text": "Show the shoes",
                      "facts": ["f2"]}],
        "rivals_there": [
            {"channel": "youtube", "text": "Nike posts product films", "facts": ["f1"]},
            {"channel": "Instagram", "text": "Nike posts carousels", "facts": ["f1"]},
        ]}, allowed)  # fmt: skip
    assert "cadence" not in kept["channels"][0] and "cadence" not in _system("channels")
    assert [i["channel"] for i in kept["rivals_there"]] == ["youtube"] and dropped == 1


IDENTITY = [_field("company_name", "Company name", "Acme"),
            _field("company_description", "Description", "A CRM for shops"),
            _field("customer_type", "Customer type", "b2b"),
            _field("market_domain", "Industry", "CRM software")]  # fmt: skip
WHY = {"positioning": "no positioning read for you or for any competitor",
       "icp": "no target customer known: confirm the profile's target market",
       "channels": "no channel of yours or any competitor's was found",
       "plan": "no pricing or sales motion found for you or any competitor"}  # fmt: skip


def thin_of(facts: list[dict[str, Any]]) -> dict[str, str | None]:
    return {p: thin(p, for_part(facts, p), None) for p in PARTS}


def test_thin_parts_are_unavailable_with_reason() -> None:
    # Who the company is, every part's context, is no part's topic.
    assert thin_of(gather(_bip(IDENTITY), {}, [], {}, None)["facts"]) == WHY
    # Rivals' channels and prices are enough for channels and plan, not for who to sell to
    # (their segments next to your customer type).
    rival = [{"domain": "p.com", "name": "Pipedrive", "pack": PACK}]
    assert thin_of(gather(_bip(IDENTITY), {}, rival, {}, None)["facts"]) == {
        **WHY, "channels": None, "plan": None}  # fmt: skip
    mine = _bip([*IDENTITY, _field("tagline", "Tagline", "Sell more"),
                 _field("target_segments", "Stated target market",
                        ["SMB sales teams"])])  # fmt: skip
    assert thin_of(gather(mine, {}, rival, {}, None)["facts"]) == dict.fromkeys(PARTS)
    # plan's set also holds the facts parts 1-3 cite: only a plan fact counts
    tagline = fact("f1", "Acme · pitch: email", parts=("positioning", "icp"))
    assert thin("plan", [tagline], None) == WHY["plan"]


def test_prompts_use_no_forbidden_word_outside_the_rules() -> None:
    plays = ({"who": [{"label": "shops", "text": "t"}], "pains": [], "channels": []}, [])
    outline = {"segment": "shops", "pain": None, "message": "m", "channel": "LinkedIn",
               "kpi": "k", "facts": []}  # fmt: skip
    for part, system in [*((p, _system(p)) for p in PARTS[:3]),
                         ("outline", outline_prompt(*plays)[0]),
                         ("offer", outline_prompt({**plays[0], "who": []}, [])[0]),
                         ("play", play_prompt(outline, [])[0])]:  # fmt: skip
        assert RULES in system and WORDS in system
        assert FORBIDDEN.search(system.replace(RULES, "").replace(WORDS, "")) is None, part
        assert "A fact marked (unconfirmed) is a guess: say so when you use it." in system
        assert '"f1"' not in system  # the shape example cites no real fact
    assert PROMPT_VERSION == "strategy-4"


def test_voice_older_than_the_analysis_says_so() -> None:
    assert voice_note(5, None) == NO_VOICE
    assert voice_note(5, 6) is None and voice_note(5, 5) is None
    assert voice_note(6, 4) == "the voice of customer is older than the latest analysis (job 4)"


@pytest.mark.db
def test_write_part_retries_a_wrong_shape_and_unwraps_the_part(engine: Engine) -> None:
    tag = uuid.uuid4().hex[:6]
    p1 = [fact("f1", f"Acme · pitch: email for shops ({tag})", parts=("positioning",))]
    lists = {"statement": [{"text": "Email for shops", "facts": ["f1"]}]}
    model = FakeModel(json.dumps({"positioning": {"answer": "x"}}), json.dumps({"answer": {}}))
    got = write_part(reader(model), engine, "positioning", p1, LLM)
    assert len(model.requests) == 2 and got["note"] == "the model gave no usable answer"
    model = FakeModel(json.dumps({"positioning": {"answer": "x"}}),
                      json.dumps({"positioning": lists}))  # fmt: skip
    got = write_part(reader(model), engine, "positioning", p1, LLM)  # nothing was cached
    assert len(model.requests) == 2 and got["status"] == "inferred"
    assert [i["text"] for i in got["statement"]] == ["Email for shops"]
    # Lists sent as objects are a wrong shape too: asked again, not all dropped.
    p1 = [fact("f1", f"Acme · pitch: email for shops ({tag}b)", parts=("positioning",))]
    model = FakeModel(json.dumps({"statement": lists["statement"][0]}), json.dumps(lists))
    got = write_part(reader(model), engine, "positioning", p1, LLM)
    assert len(model.requests) == 2 and got["status"] == "inferred"


@pytest.mark.db
def test_write_part_retries_once_and_caches(engine: Engine) -> None:
    tag = uuid.uuid4().hex[:6]  # fresh facts: nothing cached from an earlier run
    p1 = [fact("f1", f"Acme · pitch: email for shops ({tag})", parts=("positioning",)),
          fact("f2", f"Brevo · pitch: email for all ({tag})", party="brevo.com",
               parts=("positioning",), confirmed=False, name="Brevo")]  # fmt: skip
    answer = {
        "statement": [{"text": "Email for shops", "facts": ["f1"]}],
        "messages": [{"segment": "shops", "text": "Built for shops", "facts": ["f1"]}],
        "versus": [{"rival": "Brevo", "text": "Brevo is for all", "facts": ["f2"]}],
    }
    model = FakeModel("<think>hmm</think>not json", json.dumps(answer))
    part1 = write_part(reader(model), engine, "positioning", p1, LLM)
    assert len(model.requests) == 2 and part1["status"] == "inferred"
    assert part1["note"] is None and part1["dropped"] == 0
    assert [i["text"] for i in part1["messages"]] == ["Built for shops"]
    user = model.requests[0]["messages"][1]["content"]
    assert f"[f2] Brevo · pitch: email for all ({tag}) (unconfirmed)" in user
    assert f"[f1] Acme · pitch: email for shops ({tag})\n" in user + "\n"
    system = model.requests[0]["messages"][0]["content"]
    assert system.startswith("Use ONLY the numbered facts.") and '"versus"' in system

    again = FakeModel()
    assert write_part(reader(again), engine, "positioning", p1, LLM) == part1
    assert again.requests == []  # cached


@pytest.mark.db
def test_write_part_unavailable_without_model_on_error_and_when_all_dropped(
        engine: Engine) -> None:  # fmt: skip
    facts = [fact("f1", f"Acme · price: €5 ({uuid.uuid4().hex[:6]})")]
    assert write_part(None, engine, "plan", facts, LLM) == {
        "status": "unavailable",
        "note": NO_MODEL,
        "dropped": 0,
    }
    down = PageReader(LLM, httpx.MockTransport(lambda r: httpx.Response(400)))
    assert write_part(down, engine, "plan", facts, LLM)["note"] == "the model was unavailable"
    model = FakeModel(json.dumps({"offer": [{"text": "Cut to 2 euro", "facts": ["f1"]}]}))
    got = write_part(reader(model), engine, "plan", facts, LLM)
    assert got == {
        "status": "unavailable",
        "dropped": 1,
        "note": "every suggestion was dropped: none was backed by a fact",
    }
    # An answer with nothing kept is not cached: a regenerate asks again.
    model = FakeModel(json.dumps({"offer": [{"text": "Price at 5 euro", "facts": ["f1"]}]}))
    got = write_part(reader(model), engine, "plan", facts, LLM)
    assert len(model.requests) == 1 and got["status"] == "inferred"


@pytest.mark.db
def test_after_the_model_fails_no_part_asks_it_again(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tag = uuid.uuid4().hex[:6]  # nothing cached
    bip = _bip([*IDENTITY, _field("tagline", "Tagline", f"Sell more {tag}"),
                _field("target_segments", "Stated target market",
                       [f"SMB teams {tag}"])])  # fmt: skip
    inputs = {"bip": bip, "you": {}, "rivals": [{"domain": "p.com", "name": "Pipedrive",
                                                 "pack": PACK}],
              "analysis": {"analysed_by_job": None}, "voice": None}  # fmt: skip
    asked: list[httpx.Request] = []

    def down(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(400)

    monkeypatch.setattr(strategy, "load_inputs", lambda *_: inputs)
    monkeypatch.setattr(strategy, "PageReader",
                        lambda s, *_: PageReader(s, httpx.MockTransport(down)))  # fmt: skip

    async def stage(name: str) -> None:
        return None

    settings = replace(settings_for(tmp_path), llm=LLM)
    out = asyncio.run(strategy.run_strategy(engine, settings, SimpleNamespace(
        id=0, organization_id=0), "test", stage))  # fmt: skip
    assert len(asked) == 1 and out["job_status"] == "failed"
    assert out["stats"]["stop_reason"] == "the model was unavailable"
