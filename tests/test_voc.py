"""Voice of Customer reading (voc.py): aspects, tagging, aggregation, the voc job."""

import asyncio
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, insert, select

from gtm_crawler import voc
from gtm_crawler.config import LlmSettings
from gtm_crawler.db.models import CrawlJob
from gtm_crawler.extract.llm import PageReader
from gtm_crawler.voc import (
    BUSINESS_ASPECTS,
    CONSUMER_ASPECTS,
    TAG_SYSTEM,
    aspect_list,
    openings_and_risks,
    party_voice,
    tag,
    voice_table,
)
from gtm_crawler.voice import text_hash
from gtm_crawler.worker import failure_text

from . import test_analysis as ana
from .test_crawl import FakeSite, settings_for
from .test_onboarding_api import crawled

LLM = LlmSettings(base_url="http://localhost:11434/v1", model="qwen3:8b")


def review(text: str) -> dict[str, Any]:
    return {"party_domain": "acme.example", "source": "g2.com", "origin": "search",
            "url": "https://www.g2.com/products/acme/reviews", "posted_at": None,
            "rating": None, "scale": None, "text": text, "snippet": True}  # fmt: skip


class FakeModel:
    """An OpenAI-compatible endpoint answering each request with ``answers`` in turn."""

    def __init__(self, *answers: str) -> None:
        self.answers, self.requests = list(answers), []  # type: list[dict[str, Any]]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        content = self.answers.pop(0) if self.answers else '{"tags": []}'
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def reader(model: FakeModel) -> PageReader:
    return PageReader(LLM, httpx.MockTransport(model))


def test_aspect_list_follows_customer_type() -> None:
    b2c = {"business": {"customer_type": {"value": "b2c", "status": "found"}}}
    assert aspect_list(b2c) is CONSUMER_ASPECTS
    assert aspect_list({}) is BUSINESS_ASPECTS
    generic = {"price and value", "quality", "support", "staff and service"}
    assert generic <= set(CONSUMER_ASPECTS) & set(BUSINESS_ASPECTS)
    assert list(BUSINESS_ASPECTS)[:3] == ["price and value", "ease of use", "missing features"]
    assert "fit and size" in CONSUMER_ASPECTS and "integrations" not in CONSUMER_ASPECTS


@pytest.mark.db
def test_tag_drops_unfaithful_quotes_and_off_list_aspects(engine: Engine) -> None:
    tag_ = uuid.uuid4().hex[:6]  # fresh texts: nothing cached from an earlier run
    items = [review(f"Support never answers our tickets ({tag_})."),
             review(f"Support is slow but the product is fine ({tag_})."),
             review(f"The vibes are immaculate in this tool ({tag_})."),
             review(f"Read our blog for product news ({tag_}).")]  # fmt: skip
    model = FakeModel("<think>hmm</think>" + json.dumps({"tags": [
        {"e": "e1", "polarity": "pain", "aspect": "support", "quote": "SUPPORT NEVER ANSWERS"},
        {"e": "e2", "polarity": "pain", "aspect": "support", "quote": "made up words"},
        {"e": "e3", "polarity": "praise", "aspect": "vibes", "quote": "vibes are immaculate"},
        {"e": "e4", "polarity": "neutral"},
        {"e": "e9", "polarity": "pain", "aspect": "support", "quote": "x"},
    ]}))  # fmt: skip
    got = tag(reader(model), engine, items, BUSINESS_ASPECTS, 120, LLM)
    h = [text_hash(i["text"]) for i in items]
    assert got == {h[0]: {"polarity": "pain", "aspect": "support",
                          "quote": "SUPPORT NEVER ANSWERS"},
                   h[3]: {"polarity": "neutral", "aspect": None, "quote": None}}  # fmt: skip
    system = model.requests[0]["messages"][0]["content"]
    assert system == TAG_SYSTEM.format(aspects=", ".join(BUSINESS_ASPECTS))
    user = model.requests[0]["messages"][1]["content"]
    assert user.splitlines()[1].startswith("[e1] Support never answers")

    # The same items again: the valid answers come from the cache, the rest are asked.
    again = FakeModel(
        json.dumps(
            {
                "tags": [
                    {"e": "e1", "polarity": "pain", "aspect": "support", "quote": "Support is slow"}
                ]
            }
        )
    )
    got2 = tag(reader(again), engine, items, BUSINESS_ASPECTS, 120, LLM)
    assert got2[h[0]] == got[h[0]] and got2[h[1]]["quote"] == "Support is slow"
    lines = again.requests[0]["messages"][1]["content"].splitlines()[1:]
    assert [ln.split("]")[0] for ln in lines] == ["[e1", "[e2"]  # items 2 and 3 only


@pytest.mark.db
def test_tag_retries_bad_json_once_and_caps_items(engine: Engine) -> None:
    items = [review(f"Billing charged us twice in one month {uuid.uuid4().hex}.")
             for _ in range(3)]  # fmt: skip
    model = FakeModel("not json at all", json.dumps({"tags": [
        {"e": "e1", "polarity": "pain", "aspect": "billing and contract",
         "quote": "charged us twice"}]}))  # fmt: skip
    got = tag(reader(model), engine, items, BUSINESS_ASPECTS, 1, LLM)
    assert len(model.requests) == 2 and list(got) == [text_hash(items[0]["text"])]
    assert len(model.requests[0]["messages"][1]["content"].splitlines()) == 2  # header + 1 line


@pytest.mark.db
def test_tag_without_a_model_answer_keeps_what_is_cached(engine: Engine) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    items = [review(f"Setup took three weeks {uuid.uuid4().hex}.")]
    assert tag(PageReader(LLM, httpx.MockTransport(down)), engine, items, BUSINESS_ASPECTS,
               120, LLM) == {}  # fmt: skip


# -- pains and praise per party ------------------------------------------------------


def opinion(text: str, when: str | None = None, url: str = "https://www.g2.com/r") -> dict:
    it = review(text)
    it.update(url=url, posted_at=datetime.fromisoformat(when) if when else None)
    return it


def tags_for(*pairs: tuple[dict[str, Any], str, str | None, str | None]) -> dict[str, Any]:
    return {text_hash(it["text"]): {"polarity": p, "aspect": a, "quote": q}
            for it, p, a, q in pairs}  # fmt: skip


def test_party_voice_counts_shares_and_quotes() -> None:
    a = opinion("Support never answers us.", "2026-10-01T00:00:00+00:00")
    b = opinion("Support took a week to reply.", "2026-11-01T00:00:00+00:00")
    c = opinion("Great support team, quick.", None)
    d = opinion("Too expensive for what it does.", "2026-09-01T00:00:00+00:00")
    e = opinion("Visit our booth at the expo.")
    f = opinion("Untagged review text here.")
    tags = tags_for((a, "pain", "support", "never answers"), (b, "pain", "support", "a week"),
                    (c, "praise", "support", "Great support team"),
                    (d, "pain", "price and value", "Too expensive"),
                    (e, "neutral", None, None))  # fmt: skip
    v = party_voice([a, b, c, d, e, f], tags, BUSINESS_ASPECTS, 3, [])
    assert (v["items"], v["tagged"], v["opinions"], v["thin"]) == (6, 5, 4, False)
    assert (v["from"], v["to"]) == ("2026-09-01", "2026-11-01")
    assert v["sources"] == ["g2.com"] and v["aspects"]["status"] == "found"
    support = v["aspects"]["value"]["support"]
    assert (support["pain"], support["praise"]) == (2, 1)
    assert (support["pain_share"], support["praise_share"]) == (0.5, 0.25)
    # Newest first, undated last.
    assert [q["quote"] for q in support["quotes"]] == ["a week", "never answers",
                                                       "Great support team"]  # fmt: skip
    assert list(v["aspects"]["value"]) == ["support", "price and value"]
    assert {"url": "https://www.g2.com/r", "quote": "a week"} in v["aspects"]["citations"]


def test_party_voice_thin_and_empty() -> None:
    v = party_voice([], {}, BUSINESS_ASPECTS, 10, ["www.g2.com: robots.txt forbids reading it; "
                                                   "snippet only"])  # fmt: skip
    assert v["thin"] and v["aspects"]["status"] == "unavailable"
    assert "robots" in v["aspects"]["note"] and v["notes"]
    a = opinion("Support never answers us.")
    thin = party_voice([a], tags_for((a, "pain", "support", "never")), BUSINESS_ASPECTS, 10, [])
    assert thin["thin"] and thin["aspects"]["status"] == "found"
    assert "1 customer opinion" in thin["aspects"]["note"]
    junk = opinion("Read our blog.")
    none = party_voice([junk], tags_for((junk, "neutral", None, None)), BUSINESS_ASPECTS, 10, [])
    assert none["aspects"]["status"] == "unavailable"
    assert none["aspects"]["note"] == "no customer opinion among 1 review read"


def voice(**shares: tuple[float, float]) -> dict[str, Any]:
    """A party_voice with the given (pain_share, praise_share) per aspect, 10 opinions."""
    value = {a.replace("_", " "): {"pain": round(p * 10), "praise": round(q * 10),
                                   "pain_share": p, "praise_share": q, "quotes": []}
             for a, (p, q) in shares.items()}  # fmt: skip
    return {"aspects": {"value": value, "citations": [], "status": "found", "note": None},
            "thin": False, "opinions": 10}  # fmt: skip


def test_openings_and_risks() -> None:
    parties = {"you": voice(support=(0.0, 0.3), price_and_value=(0.3, 0.0)),
               "globex.example": voice(support=(0.4, 0.0), price_and_value=(0.0, 0.25)),
               "initech.example": voice(support=(0.1, 0.0))}  # fmt: skip
    openings, risks = openings_and_risks(parties)
    assert [(o["aspect"], o["rivals"]) for o in openings] == [("support", ["globex.example"])]
    assert "40%" in openings[0]["why"]
    assert [(r["aspect"], r["rivals"]) for r in risks] == [("price and value",
                                                            ["globex.example"])]  # fmt: skip


def test_openings_when_you_have_no_reviews_say_so() -> None:
    none = {"value": None, "citations": [], "status": "unavailable", "note": "none found"}
    empty = {"aspects": none, "thin": True, "opinions": 0}
    thin_rival = {**voice(support=(0.5, 0.0)), "thin": True, "opinions": 4}
    openings, risks = openings_and_risks({"you": empty, "globex.example": thin_rival})
    [o] = openings
    assert o["aspect"] == "support" and "thin" in o["why"] and "no reviews of yours" in o["why"]
    assert risks == []


def test_voice_table_columns_you_first() -> None:
    parties = {"you": voice(support=(0.0, 0.3)), "globex.example": voice(support=(0.4, 0.0)),
               "initech.example": {"aspects": {"value": None, "citations": [],
                                               "status": "unavailable", "note": "none found"},
                                   "thin": True, "opinions": 0}}  # fmt: skip
    t = voice_table(parties, BUSINESS_ASPECTS)
    assert t["columns"] == ["you", "globex.example", "initech.example"]
    assert list(t["rows"]) == ["support"]  # only aspects someone talks about
    row = t["rows"]["support"]
    assert row["globex.example"]["value"]["pain_share"] == 0.4
    assert row["initech.example"]["status"] == "unavailable"


# -- the voc job, end to end -----------------------------------------------------------

G2 = "https://www.g2.com/products/globex/reviews"
SAID = "Globex support never answers our tickets, we waited three weeks."


def voc_search(request: httpx.Request) -> httpx.Response:
    """The discovery test's search, plus review-site results: one g2 snippet about Globex."""
    body = json.loads(request.content)
    include = body.get("includeDomains") or []
    if "g2.com" in include or "reddit.com" in include:
        hits = ([{"url": G2, "title": "Globex Reviews 2026", "text": SAID}]
                if '"Globex"' in body["query"] else [])  # fmt: skip
        return httpx.Response(200, json={"results": hits})
    return ana.disc.exa(request)


def voc_model(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    system, user = body["messages"][0]["content"], body["messages"][1]["content"]
    if system != TAG_SYSTEM.format(aspects=", ".join(BUSINESS_ASPECTS)):
        return ana.model(request)
    tags = [{"e": ln[1:].split("]")[0], "polarity": "pain", "aspect": "support",
             "quote": "never answers"}
            for ln in user.splitlines() if "never answers" in ln]  # fmt: skip
    return ana.reply({"tags": tags})


@pytest.mark.db
def test_voice_api_needs_approved_competitors(engine: Engine, tmp_path: Path) -> None:
    api, company = crawled(engine, settings_for(tmp_path), "voc-none")
    refused = api.post(f"/v1/companies/{company}/voice")
    assert refused.status_code == 409
    assert "approve at least one competitor" in refused.json()["detail"]
    assert api.get(f"/v1/companies/{company}/voice").json()["job"] is None


@pytest.mark.db
def test_voc_job_collects_tags_and_serves_view(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api, company, settings = ana.discovered(engine, tmp_path, monkeypatch, "voc-acme")
    monkeypatch.setattr(voc, "PageReader",
                        lambda s, *_: PageReader(s, httpx.MockTransport(voc_model)))  # fmt: skip
    robots = ("text/plain", b"User-agent: *\nDisallow: /\n")  # g2 forbids every page
    site = FakeSite({**ana.disc.ROUTES, "https://www.g2.com/robots.txt": robots})
    posted = api.post(f"/v1/companies/{company}/voice")
    assert posted.status_code == 202 and posted.json()["kind"] == "voc"
    job = posted.json()["crawl_id"]
    assert ana.run(engine, settings, site, job, api, voc_search) == "COMPLETED"

    body = api.get(f"/v1/companies/{company}/voice").json()
    assert body["voiced_by_job"] == job and body["job"]["status"] == "completed"
    assert {"you", "globex.example", "initech.example"} <= set(body["parties"])
    globex = body["parties"]["globex.example"]
    assert globex["aspects"]["value"]["support"]["pain"] == 1
    assert "www.g2.com: robots.txt forbids reading it; snippet only" in globex["notes"]
    assert body["names"]["globex.example"] == "Globex"
    assert body["parties"]["initech.example"]["aspects"]["status"] == "unavailable"
    assert body["voice_table"]["columns"][0] == "you"
    assert [o["aspect"] for o in body["openings"]] == ["support"]
    with engine.connect() as conn:
        kept = conn.execute(select(CrawlJob.result).where(CrawlJob.id == job)).scalar_one()
        chained = conn.execute(select(CrawlJob.id, CrawlJob.status).where(
            CrawlJob.organization_id == company, CrawlJob.kind == "strategy")).one()  # fmt: skip
    assert "voice" in kept
    # The completed voc job queued the strategy (the chain): cancelled, so no later test's
    # worker claims it.
    assert chained.status == "queued"
    api.post(f"/v1/crawls/{chained.id}/cancel")

    # Stopped while collecting: paused, as an analysis is.
    stop = asyncio.Event()
    stop.set()

    async def stage(name: str) -> None:
        return None

    paused = asyncio.run(voc.run_voice(engine, settings, SimpleNamespace(
        id=job, organization_id=company), "test", stage, stop))  # fmt: skip
    assert paused["job_status"] == "paused"


def test_worker_failure_text_names_the_job_kind() -> None:
    assert failure_text("voc", {}) == "voc failed: unknown"
    crawl = {"stats": {"stop_reason": "robots"}}
    assert failure_text("crawl", crawl) == "site crawl failed: robots"
    assert failure_text("refresh", {}) == "site crawl failed: unknown"


# -- review fixes ----------------------------------------------------------------------


def test_untagged_reviews_are_not_reported_as_no_opinions() -> None:
    a, b = opinion("Support never answers us."), opinion("Billing doubled overnight.")
    v = party_voice([a, b], {}, BUSINESS_ASPECTS, 10, [])  # the model was down
    assert v["aspects"]["status"] == "unavailable"
    assert v["aspects"]["note"] == ("2 reviews not tagged: the model was unavailable or "
                                    "gave no valid answer")  # fmt: skip
    rival = voice(support=(0.5, 0.0))
    openings, _ = openings_and_risks({"you": v, "globex.example": rival})
    [o] = openings
    assert "no reviews of yours" not in o["why"]
    assert "yours unknown: 2 reviews not tagged" in o["why"]


@pytest.mark.db
def test_tag_accepts_a_quote_across_a_line_break(engine: Engine) -> None:
    it = review(f"Support never\nanswers   our tickets {uuid.uuid4().hex}.")
    model = FakeModel(json.dumps({"tags": [{"e": "e1", "polarity": "pain", "aspect": "support",
                                            "quote": "Support never answers our"}]}))  # fmt: skip
    got = tag(reader(model), engine, [it], BUSINESS_ASPECTS, 120, LLM)
    assert got[text_hash(it["text"])]["aspect"] == "support"


@pytest.mark.db
def test_prune_tags_drops_cached_quotes_past_retention(engine: Engine) -> None:
    from gtm_crawler.db.models import LlmPageResult
    from gtm_crawler.voc import _CACHE_MODEL, prune_tags

    old, new = uuid.uuid4().hex, uuid.uuid4().hex
    with engine.begin() as conn:
        for key, days in ((old, 31), (new, 1)):
            conn.execute(insert(LlmPageResult).values(
                text_sha256=key, model=_CACHE_MODEL, prompt_version="voice-tag-1",
                result={"quote": "x"},
                created_at=datetime.now(UTC) - timedelta(days=days)))  # fmt: skip
    assert prune_tags(engine, 30) >= 1
    with engine.connect() as conn:
        kept = set(conn.execute(select(LlmPageResult.text_sha256).where(
            LlmPageResult.text_sha256.in_((old, new)))).scalars())  # fmt: skip
    assert kept == {new}


@pytest.mark.db
def test_a_stop_while_collecting_pauses_before_tagging(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop = asyncio.Event()
    party = {"domain": "acme.example", "name": "Acme", "address": None, "b2c": False,
             "profiles": {}}  # fmt: skip
    monkeypatch.setattr(voc, "_parties", lambda *_: ({}, {"you": party}))

    async def collect(*_: Any) -> list[str]:
        stop.set()  # a pause asked for while this party was collected
        return []

    monkeypatch.setattr(voc, "_collect", collect)
    asked: list[Any] = []
    monkeypatch.setattr(voc, "tag", lambda *a: asked.append(a) or {})
    settings = replace(settings_for(tmp_path), llm=LLM)

    async def stage(name: str) -> None:
        return None

    out = asyncio.run(voc.run_voice(engine, settings, SimpleNamespace(id=0, organization_id=0),
                                    "test", stage, stop))  # fmt: skip
    assert out["job_status"] == "paused" and asked == []
