"""The founder grid, battlecards and positioning map (battlecard.py)."""

import json
from typing import Any

import httpx

from gtm_crawler.battlecard import (
    BATTLE_SYSTEM,
    GRID_ROWS,
    battlecard,
    grid,
    pack_lines,
    positioning_map,
)
from gtm_crawler.config import LlmSettings, Settings
from gtm_crawler.extract.llm import PageReader
from gtm_crawler.pack import fact, unavailable


def cited(value: Any, url: str = "https://a.example/") -> dict[str, Any]:
    return fact(value, [{"url": url, "quote": str(value)}])


YOU = {"business": {"name": cited("Acme"), "offerings": cited(["Acme CRM"])},
       "pricing": {"pricing_summary": cited("From $29 a month"),
                   "private_pricing": unavailable("not public")},
       "positioning": {"tagline": cited("The CRM small teams finish setting up")}}  # fmt: skip
GLOBEX = {"business": {"name": cited("Globex", "https://globex.example/"),
                       "offerings": cited(["Globex CRM"], "https://globex.example/")},
          "pricing": {"pricing_summary": cited("$20 a month per seat",
                                               "https://globex.example/pricing")},
          "positioning": {"tagline": cited("CRM for sales teams", "https://globex.example/")},
          "funnel": {"free_trial": cited(True, "https://globex.example/"),
                     "demo": unavailable("no demo offered on its pages")},
          "reputation": {"ratings": fact([{"rating": 4.5, "scale": 5.0, "count": 120,
                                           "source": "g2.com", "as_of": "2026-11-14"}],
                                         [{"url": "https://g2.com/x", "quote": "4.5/5"}])},
          "content": {"published_90d": cited(6), "by_type": cited({"blog": 30})}}  # fmt: skip
RIVALS = [
    {"domain": "globex.example", "name": "Globex", "class": "direct", "tier": "full",
     "pack": GLOBEX, "overlap": {"buyers": "yes", "problem": "yes", "budget": "partly"}},
    {"domain": "initech.example", "name": "Initech", "class": "indirect", "tier": "light",
     "pack": {"business": {"offerings": cited(["Forecasting"])}}, "overlap": {}},
]  # fmt: skip


def test_grid_has_every_row_for_you_and_each_rival() -> None:
    g = grid(YOU, RIVALS)
    assert g["columns"] == ["you", "globex.example", "initech.example"]
    assert set(g["rows"]) == set(GRID_ROWS)
    assert g["rows"]["pricing"]["globex.example"] == "$20 a month per seat"
    assert g["rows"]["offering"]["initech.example"] == "Forecasting"
    assert g["rows"]["funnel"]["initech.example"] is None  # a light pack has no funnel
    assert g["rows"]["funnel"]["globex.example"] == "free trial"
    assert g["rows"]["reputation"]["globex.example"] == "4.5/5 (120) g2.com"
    assert g["rows"]["overlap"]["globex.example"] == "buyers yes · problem yes · budget partly"


def test_pack_lines_number_only_cited_facts() -> None:
    text, refs = pack_lines(YOU, GLOBEX, "Globex")
    lines = text.splitlines()
    assert all(line.startswith("[e") for line in lines)
    assert len(lines) == len(refs)
    assert any("(Globex) pricing.pricing_summary: $20 a month per seat" in line for line in lines)
    assert any("(you) positioning.tagline" in line for line in lines)
    assert not any("private_pricing" in line or "demo" in line for line in lines)
    assert refs["e1"]["url"] and "text" in refs["e1"]


def answering(answer: dict[str, Any]) -> PageReader:
    def handler(request: httpx.Request) -> httpx.Response:
        content = json.dumps(answer)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return PageReader(
        LlmSettings(base_url="http://localhost:11434/v1", model="m"), httpx.MockTransport(handler)
    )


SETTINGS = Settings(llm=LlmSettings(base_url="http://localhost:11434/v1", model="m"))


def test_battlecard_drops_uncited_and_unknown_numbers_and_labels_inferred() -> None:
    _, refs = pack_lines(YOU, GLOBEX, "Globex")
    price = next(k for k, r in refs.items() if "$20 a month" in r["text"])
    reader = answering({
        "their_pitch": {"value": "Globex sells a CRM for sales teams", "evidence": ["e1"]},
        "talk_tracks": [{"value": "Lead with how fast setup is", "evidence": [price]},
                        {"value": "We are 40% cheaper", "evidence": [price]}],
        "landmines": [{"value": "Uncited claim"}],
    })  # fmt: skip
    card = battlecard(reader, SETTINGS, YOU, GLOBEX, "Globex")
    assert card["status"] == "ready"
    assert [t["value"] for t in card["talk_tracks"]] == ["Lead with how fast setup is"]
    assert card["talk_tracks"][0]["status"] == "inferred"
    assert card["their_pitch"]["status"] == "found"
    assert "landmines" not in card


def test_an_unusable_answer_is_asked_again_once() -> None:
    good = {"their_pitch": {"value": "Globex sells CRM", "evidence": ["e1"]}}
    answers = iter([{"talk_tracks": [{"value": "no cite"}]}, good])
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        content = json.dumps(next(answers))
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    reader = PageReader(LlmSettings(base_url="http://localhost:11434/v1", model="m"),
                        httpx.MockTransport(handler))  # fmt: skip
    card = battlecard(reader, SETTINGS, YOU, GLOBEX, "Globex")
    assert card["status"] == "ready" and len(calls) == 2


def test_landmines_are_inferences() -> None:
    _, refs = pack_lines(YOU, GLOBEX, "Globex")
    reader = answering({"landmines": [{"value": "Ask what per-seat pricing costs at scale",
                                       "evidence": ["e1"]}]})  # fmt: skip
    card = battlecard(reader, SETTINGS, YOU, GLOBEX, "Globex")
    assert card["landmines"][0]["status"] == "inferred"


def test_the_grid_shows_a_self_published_rating_as_such() -> None:
    own = {"reputation": {"ratings": unavailable("no public rating found"),
                          "self_published": fact([{"rating": 4.9, "scale": 5.0, "count": 6100,
                                                   "source": "rival.example"}], [])}}  # fmt: skip
    g = grid(YOU, [{"domain": "rival.example", "pack": own, "overlap": {}}])
    assert g["rows"]["reputation"]["rival.example"] == "4.9/5 (6100) self-published"


def test_battlecard_with_nothing_usable_is_unavailable() -> None:
    card = battlecard(answering({"talk_tracks": [{"value": "no cite"}]}), SETTINGS, YOU, GLOBEX,
                      "Globex")  # fmt: skip
    assert card["status"] == "unavailable" and card["note"]


def test_positioning_map_labels_rivals_from_evidence() -> None:
    reader = answering({"rivals": [{"name": {"value": "Globex", "evidence": ["e1"]},
                                    "label": {"value": "CRM for sales teams",
                                              "evidence": ["e1"]}}],
                        "open_angles": [{"value": "Setup speed", "evidence": ["e1"]}]})  # fmt: skip
    got = positioning_map(reader, SETTINGS, YOU, RIVALS[:1])
    assert got["status"] == "ready"
    assert got["rivals"][0]["label"]["value"] == "CRM for sales teams"
    assert got["open_angles"][0]["status"] == "inferred"


BIG_YOU = {"business": {f"fact{i}": cited(f"You fact {i}") for i in range(200)}}


def test_a_large_company_pack_leaves_room_for_the_competitor() -> None:
    text, _ = pack_lines(BIG_YOU, GLOBEX, "Globex")
    assert sum("(Globex)" in line for line in text.splitlines()) == 8  # all of Globex's facts


def test_the_positioning_map_hears_every_competitor() -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(json.loads(request.content)["messages"][1]["content"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    reader = PageReader(LlmSettings(base_url="http://localhost:11434/v1", model="m"),
                        httpx.MockTransport(handler))  # fmt: skip
    rivals = [{"name": f"Rival{i}", "pack": GLOBEX} for i in range(5)]
    positioning_map(reader, SETTINGS, BIG_YOU, rivals)
    assert all(f"(Rival{i})" in asked[0] for i in range(5))


def test_no_battlecard_or_map_without_the_competitors_own_facts() -> None:
    reader = answering({"their_pitch": {"value": "Acme sells CRM", "evidence": ["e1"]}})
    card = battlecard(reader, SETTINGS, YOU, {"pricing": {"x": unavailable("n")}}, "Globex")
    assert card["status"] == "unavailable"
    assert positioning_map(reader, SETTINGS, YOU, [])["status"] == "unavailable"


def test_the_battle_prompt_forbids_unsupported_numbers() -> None:
    assert "number" in BATTLE_SYSTEM and "evidence" in BATTLE_SYSTEM
