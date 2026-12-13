"""GTM strategy engine (approved 2026-11-27): four parts (positioning, icp, channels,
plan) written by the model from numbered facts (strategy_facts.py), one call per part;
the plan, the offer and up to three plays, is written in strategy_plays.py.

The model may only use the facts it is shown and cites their ids on every item. Code
then keeps an item only when it cites facts the part was given (one at least beyond who
the company is; a fact ids written into the text count as cited, and are taken out),
names as ``rival`` only a competitor a cited fact is about, writes no number those facts
do not hold, and says nothing of ad spend, reach or performance (``market.ads.FORBIDDEN``).
What it says of the company itself (statement, messages, proof, segments, personas) rests
on a fact of the company's own; a buyer pain rests on customer voice and names whose; no
item rests on thin voice alone; what rivals post is said only where their posts were read.
Every kept item is a recommendation: ``status: "inferred"``.
KPIs are a metric and how to measure it, with a baseline only when a cited fact holds
one; never a target (the customer sets those)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import replace
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from . import inference
from .analysis import NO_MODEL, _latest, _rival, _rows, analysis_view, you_pack
from .business_profile import build_business_profile
from .config import LlmSettings, Settings
from .db.models import LlmPageResult
from .domain import JobState
from .extract.llm import LlmError, PageReader
from .jobs import JobStore
from .market.ads import FORBIDDEN
from .profile import _json
from .strategy_facts import PARTS, YOU, _collected, _signal, for_part, gather, identity
from .voc import _THINK, voice_view

Fact = dict[str, Any]

PROMPT_VERSION = "strategy-4"
# The cache's namespace in llm_page_result; the key holds the real model and its build.
_CACHE_MODEL = "strategy"
NO_VOICE = "no completed voice-of-customer job: buyer pains are not used"
MODEL_DOWN = "the model was unavailable"
NO_ANSWER = "the model gave no usable answer"
ALL_DROPPED = "every suggestion was dropped: none was backed by a fact"
# Lists that say something of the company itself: one fact of its own must back each item.
ABOUT_YOU = {("positioning", "statement"), ("positioning", "messages"),
             ("positioning", "proof"), ("icp", "segments"), ("icp", "personas")}  # fmt: skip
_IDS = re.compile(r"\bf\d+\b")
_INLINE = re.compile(r"\s*[(\[]\s*f\d+(?:\s*[,;]\s*f\d+)*\s*[)\]]|\bf\d+\b")
# Per part, its lists and each item's required string fields besides "text" and "facts".
# Ranked lists are in the model's order, the first the strongest.
SCHEMA: dict[str, dict[str, tuple[str, ...]]] = {
    "positioning": {"statement": (), "versus": ("rival",), "messages": ("segment",),
                    "proof": ()},
    "icp": {"segments": ("segment",), "personas": ("role",), "lead_pains": ("aspect",)},
    "channels": {"channels": ("channel",), "content": ("channel", "theme"),
                 "rivals_there": ("channel",)},
    "plan": {"offer": ()},  # and the plays: strategy_plays
}  # fmt: skip
MAX_ITEMS = 5
RULES = """Use ONLY the numbered facts. Every item gives the ids of the facts it rests on in "facts".
Write no number that is not in a fact you cite. Never speak of ad spend, budgets, reach,
impressions, conversions or performance. Name competitors by name. Nothing generic:
every item must be about this company and these competitors. Answer with JSON only."""  # noqa: E501
TASKS = {
    "positioning": "Write the company's positioning: one positioning statement, where it "
                   "stands against each named rival, the core messages for each priority "
                   "segment, and the proof points to use.",
    "icp": "Write who the company should sell to: its segments ranked, the strongest first, "
           "each saying why; the buyer personas; and the customer pains to lead with.",
    "channels": "Write where the company should show up: channels ranked, the strongest "
                "first, each saying why; content themes per channel; and what rivals post "
                "on each channel where their posts were read.",
    "plan": "Write the offer against rivals' plans and trials, and up to 3 plays, the "
            "strongest first. A play is one motion to start this week: who (one of the "
            "listed who), the pain to lead with (one of the listed pains, or null), the "
            "message, the channel (one of the listed channels), a KPI and how to measure it.",
}  # fmt: skip
KPI_RULE = ("A KPI is a metric name and how to measure it; give a baseline only when a cited "
            "fact states it; never give a goal number. Write no count or percentage in a "
            "step that a cited fact does not state.")  # fmt: skip
# Spelled out: the model reads RULES' short list as examples, and FORBIDDEN drops more.
WORDS = ("Never use these words: target, audience, conversion, convert, performance, "
         "effective, success, winning, reach, spend, budget, impressions, ROI, ROAS, CTR. "
         "Do not write day counts in text; the list name says when.")  # fmt: skip
UNCONFIRMED = "A fact marked (unconfirmed) is a guess: say so when you use it."
_NUMBER = re.compile(r"(?<![A-Za-z\d])\d[\d,]*(?:\.\d+)?")  # not the 2 of "G2" or "f12"


def numbers(text: str) -> set[str]:
    """The numbers in ``text``, thousands separators dropped ("121,000" is "121000")."""
    return {m.replace(",", "") for m in _NUMBER.findall(text)}


def _voices(cited: list[Fact], allowed: dict[str, Fact]) -> list[Fact]:
    """The customer-voice facts behind ``cited``: voice facts, and those a voice signal
    rests on (the signal itself when they were not given)."""
    out = []
    for f in cited:
        if f.get("key") == "signal.voice":
            out += [allowed[i] for i in f.get("from") or [] if i in allowed] or [f]
        elif str(f.get("key", "")).startswith("voice."):
            out.append(f)
    return out


def posted(allowed: dict[str, Fact]) -> set[str]:
    """The channels (casefolded) where a rival's posts were read in 90 days."""
    maps = [f["value"] for f in allowed.values() if f["party"] != YOU and
            f.get("key") == "marketing.channels" and isinstance(f.get("value"), dict)]  # fmt: skip
    return {ch.casefold() for m in maps for ch, e in m.items()
            if _collected(e) and (e.get("items_90d") or 0) > 0}  # fmt: skip


def _unquote(s: str) -> str:
    """``s`` without the fact ids the model wrote into it ("athletes (f41)")."""
    return re.sub(r"\s+([.,;:!?])", r"\1", re.sub(r"\s{2,}", " ", _INLINE.sub("", s))).strip()


def _item(raw: Any, part: str, name: str, allowed: dict[str, Fact],
          channels: set[str]) -> dict[str, Any] | None:  # fmt: skip
    """The item, kept fields only, when its facts back it; else None."""
    fields = SCHEMA[part][name]
    if not isinstance(raw, dict):
        return None
    keys = ("text", *fields)
    if not all(isinstance(raw.get(k), str) and raw[k].strip() for k in keys):
        return None
    cited = raw.get("facts")
    if not isinstance(cited, list) or not cited or not all(isinstance(i, str) for i in cited):
        return None
    cited = list(dict.fromkeys([*cited, *(i for k in keys for i in _IDS.findall(raw[k]))]))
    if not all(i in allowed for i in cited):  # an id in the text is a citation too
        return None
    facts = [allowed[i] for i in cited]
    if all(identity(f) for f in facts):  # "HubSpot · Company name" backs nothing
        return None
    if (part, name) in ABOUT_YOU and not any(  # a rival's award is no proof of yours
            f["party"] == YOU and not identity(f) and not _signal(f) for f in facts):  # fmt: skip
        return None
    voices = _voices(facts, allowed)
    if voices and all("(thin)" in v["text"] for v in voices) and all(
            _voices([f], allowed) or identity(f) for f in facts):  # fmt: skip
        return None  # a handful of opinions alone backs nothing
    if name == "lead_pains" and not voices:  # a pain is what customers said
        return None
    item: dict[str, Any] = {k: _unquote(raw[k]) for k in keys}
    if "rival" in item and not any(  # a competitor the facts name, not one the model invents
            f["party"] != YOU and str(f.get("name")).casefold() == item["rival"].casefold()
            for f in facts):  # fmt: skip
        return None
    if name == "rivals_there" and item["channel"].split(" (")[0].casefold() not in channels:
        return None  # what rivals post where none of their posts was read is a guess
    known = set().union(*(numbers(f["text"]) for f in facts))
    said = list(item.values())
    if any(numbers(s) - known for s in said) or any(FORBIDDEN.search(s) for s in said):
        return None
    if name == "lead_pains":  # whose customers said it, named by code
        item["whose"] = list(dict.fromkeys(str(v["name"]) for v in voices))
    return {**item, "facts": cited, "status": "inferred"}


def validate(part: str, answer: Any, allowed: dict[str, Fact]
             ) -> tuple[dict[str, list[dict[str, Any]]], int]:  # fmt: skip
    """The part's lists, each holding only the items its cited facts back, each once (at
    most ``MAX_ITEMS``, the statement one), and how many items were dropped."""
    data = answer if isinstance(answer, dict) else {}
    kept: dict[str, list[dict[str, Any]]] = {}
    dropped = 0
    channels = posted(allowed) if part == "channels" else set()
    for name, fields in SCHEMA[part].items():
        raw = data[name] if isinstance(data.get(name), list) else []
        items = [_item(r, part, name, allowed, channels) for r in raw]
        dropped += items.count(None)
        once: dict[tuple[str, ...], dict[str, Any]] = {}
        for i in items:  # the first of each repeat
            if i is not None:
                once.setdefault(tuple(i.get(k, "").casefold()
                                      for k in ("text", *fields)), i)  # fmt: skip
        kept[name] = list(once.values())[: 1 if name == "statement" else MAX_ITEMS]
    return kept, dropped


def thin(part: str, facts: list[Fact], voice: dict[str, Any] | None) -> str | None:
    """Why the part cannot be written from ``facts`` (the part's own), or None: who the
    company is (name, industry, customer type...) is no part's topic. ``voice`` is not
    needed by any rule yet: a part without customer voice is still written."""
    # plan's set also holds parts 1-3's
    own = [f for f in facts if part in f["parts"] and not identity(f)]
    if part == "positioning" and not (any(f["party"] == YOU for f in own)
                                      and any(f["party"] != YOU for f in own)):  # fmt: skip
        return "no positioning read for you or for any competitor"
    # A signal is "you" whoever it is about: rivals' segments are no target customer of yours.
    if part == "icp" and not any(f["party"] == YOU and not _signal(f) for f in own):
        return "no target customer known: confirm the profile's target market"
    if part == "channels" and not own:
        return "no channel of yours or any competitor's was found"
    if part == "plan" and not own:
        return "no pricing or sales motion found for you or any competitor"
    return None


def _system(part: str) -> str:
    shape = {name: [{**{f: "..." for f in fields}, "text": "...", "facts": ["f?"]}]
             for name, fields in SCHEMA[part].items()}  # fmt: skip
    lines = [RULES, WORDS, UNCONFIRMED, TASKS[part],
             f"At most {MAX_ITEMS} items a list, the best first; one statement.",
             "Answer " + json.dumps(shape)]  # fmt: skip
    return "\n".join(lines)


def _user(facts: list[Fact]) -> str:
    lines = [f"[{f['id']}] {f['text']}" + (" (unconfirmed)" if f.get("confirmed") is False else "")
             for f in facts]  # fmt: skip
    return "Facts:\n" + "\n".join(lines)


def cache_key(reader: PageReader, system: str, user: str) -> str:
    """A prompt's cache key, for the model (and build) that answers it."""
    return hashlib.sha256((inference.model_tag(reader.s) + system + user).encode()).hexdigest()


def _cached(engine: Engine, key: str) -> Any:
    r = LlmPageResult
    with engine.connect() as conn:
        return conn.execute(select(r.result).where(
            r.text_sha256 == key, r.model == _CACHE_MODEL,
            r.prompt_version == PROMPT_VERSION)).scalar()  # fmt: skip


def _store(engine: Engine, key: str, answer: Any) -> None:
    row = {"text_sha256": key, "model": _CACHE_MODEL, "prompt_version": PROMPT_VERSION,
           "result": answer}  # fmt: skip
    with engine.begin() as conn:
        conn.execute(pg_insert(LlmPageResult).values(row).on_conflict_do_nothing(
            index_elements=["text_sha256", "model", "prompt_version"]))  # fmt: skip


def _ask(reader: PageReader, part: str, system: str, user: str, settings: LlmSettings,
         lists: tuple[str, ...] = ()) -> Any:  # fmt: skip
    """The model's answer, holding at least one of the part's lists as a list, or of
    ``lists`` as a list or an object (the plan's calls: ``plays`` may come as an object,
    a play's ``draft`` is one), unwrapped from ``{part: {...}}``, asked once more on an
    unusable one; None."""
    shapes = (list, dict) if lists else (list,)
    for _ in range(2):
        answer = reader.complete(system, user, settings.profile_max_tokens,
                                 settings.profile_reasoning_effort)  # fmt: skip
        try:
            data = _json(_THINK.sub("", answer).strip())
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get(part), dict):
            data = data[part]
        if isinstance(data, dict) and any(isinstance(data.get(k), shapes)
                                          for k in lists or SCHEMA[part]):  # fmt: skip
            return data
    return None


def _unavailable(note: str, dropped: int = 0) -> dict[str, Any]:
    return {"status": "unavailable", "note": note, "dropped": dropped}


def write_part(reader: PageReader | None, engine: Engine, part: str, facts: list[Fact],
               settings: LlmSettings) -> dict[str, Any]:  # fmt: skip
    """One part written from ``facts`` (the part's allowed set), each item validated. An
    answer with an item kept is cached by prompt, so the same facts are never asked twice;
    one with none is asked again on a regenerate. The plan is ``strategy_plays.write_plan``."""
    if reader is None:
        return _unavailable(NO_MODEL)
    system, user = _system(part), _user(facts)
    key = cache_key(reader, system, user)
    answer = cached = _cached(engine, key)
    if answer is None:
        try:
            answer = _ask(reader, part, system, user, settings)
        except LlmError:
            return _unavailable(MODEL_DOWN)
        if answer is None:
            return _unavailable(NO_ANSWER)
    kept, dropped = validate(part, answer, {f["id"]: f for f in facts})
    if not any(kept.values()):
        return _unavailable(ALL_DROPPED, dropped)
    if cached is None:
        _store(engine, key, answer)
    return {"status": "inferred", "note": None, "dropped": dropped, **kept}


def load_inputs(engine: Engine, settings: Settings, organization_id: int) -> dict[str, Any]:
    """What the strategy rests on: the profile, the company's own pack, the latest
    completed analysis, its rivals with their packs, and the voice of customer (None
    without a completed voc job; the company's own imports only, as ``voice_view``)."""
    view = analysis_view(engine, organization_id)
    rows = _rows(engine, view["analysed_by_job"]) if view["analysed_by_job"] is not None else []
    voice = voice_view(engine, organization_id)
    return {"bip": build_business_profile(engine, settings, organization_id),
            "you": you_pack(engine, settings, organization_id), "analysis": view,
            "rivals": [{k: r[k] for k in ("domain", "name", "pack")}
                       for r in (_rival(row, True) for row in rows)],
            "voice": voice if voice["voiced_by_job"] is not None else None}  # fmt: skip


def _plan_facts(facts: list[Fact], parts: dict[str, Any]) -> list[Fact]:
    """The plan's own facts, then each fact the kept items of parts 1-3 cite, once each."""
    by_id = {f["id"]: f for f in facts}
    cited = [by_id[i] for p in PARTS[:3] for name in SCHEMA[p]
             for item in parts[p].get(name) or [] for i in item["facts"]]  # fmt: skip
    return list({f["id"]: f for f in [*for_part(facts, "plan"), *cited]}.values())


def voice_note(analysed_by_job: int | None, voiced_by_job: int | None) -> str | None:
    """Why the voice of customer is missing or stale, or None."""
    if voiced_by_job is None:
        return NO_VOICE
    if analysed_by_job is not None and voiced_by_job < analysed_by_job:
        return f"the voice of customer is older than the latest analysis (job {voiced_by_job})"
    return None


def model_down(parts: dict[str, Any]) -> bool:
    """No part written, and at least one for want of the model (not of inputs)."""
    notes = [p["note"] for p in parts.values() if p["status"] != "inferred"]
    return len(notes) == len(parts) and any(n in (NO_MODEL, MODEL_DOWN, NO_ANSWER) for n in notes)


async def run_strategy(
    engine: Engine,
    settings: Settings,
    job: Any,
    owner: str,
    stage: Any,
    stop: asyncio.Event | None = None,
    transport: Any = None,
    search_transport: Any = None,
) -> dict[str, Any]:
    """Run one strategy job: gather the numbered facts, then write each part from them
    (a part with thin inputs is ``unavailable`` with its reason). The job's result
    (``strategy``) is the whole view. Nothing is fetched."""
    out: dict[str, Any] = {"job_id": job.id, "organization_id": job.organization_id,
                           "status": "completed", "job_status": str(JobState.COMPLETED),
                           "stats": {}, "competitors": []}  # fmt: skip
    await stage("inputs")
    inputs = await asyncio.to_thread(load_inputs, engine, settings, job.organization_id)
    await stage("facts")
    voice = inputs["voice"]
    got = gather(inputs["bip"], inputs["you"], inputs["rivals"], inputs["analysis"], voice)
    facts = got["facts"]
    parts: dict[str, Any] = {}
    reader = (PageReader(replace(settings.llm, timeout=settings.llm.profile_timeout))
              if settings.llm.model else None)  # fmt: skip
    try:
        for part in PARTS:
            if stop is not None and stop.is_set():  # parts written are cached for the resume
                out["job_status"] = str(JobState.PAUSED)
                return out
            await stage(part)
            reason = thin(part, for_part(facts, part), voice)
            if reason is not None:
                parts[part] = _unavailable(reason)
                continue
            if any(p["note"] == MODEL_DOWN for p in parts.values()):  # each try may time out
                parts[part] = _unavailable(MODEL_DOWN)
                continue
            if part == "plan":
                from .strategy_plays import write_plan  # strategy_plays imports this module

                parts[part] = await asyncio.to_thread(write_plan, reader, engine, facts, parts,
                                                      settings.llm)  # fmt: skip
            else:
                given = for_part(facts, part)
                parts[part] = await asyncio.to_thread(write_part, reader, engine, part, given,
                                                      settings.llm)  # fmt: skip
    finally:
        if reader is not None:
            reader.close()
    if model_down(parts):  # failed, so the latest completed strategy stays the one served
        out["job_status"], out["stats"]["stop_reason"] = str(JobState.FAILED), MODEL_DOWN
        return out
    analysed, voiced = (inputs["analysis"]["analysed_by_job"],
                        voice["voiced_by_job"] if voice is not None else None)  # fmt: skip
    out["strategy"] = {
        "model": inference.model_tag(settings.llm) if settings.llm.model else None,
        "assumed": got["assumed"], "unconfirmed": got["unconfirmed"],
        "inputs": {"analysed_by_job": analysed, "voiced_by_job": voiced,
                   "voice_note": voice_note(analysed, voiced)},
        # A fact's raw value (pack values, quotes, private metrics) is gather's input only.
        "facts": [{k: v for k, v in f.items() if k != "value"} for f in facts],
        "parts": parts,
    }  # fmt: skip
    await stage("done")
    await asyncio.to_thread(JobStore(engine).set_stage, job.id, owner, JobState.FINALIZING)
    return out


def strategy_view(engine: Engine, organization_id: int) -> dict[str, Any]:
    """The latest completed strategy job's view; ``job`` is the latest strategy job,
    perhaps still running."""
    latest, done = _latest(engine, organization_id, "strategy")
    result = ((done.result or {}).get("strategy") or {}) if done is not None else {}
    return {
        "company_id": organization_id,
        "job": ({"job_id": latest.id, "status": latest.status, "stage": latest.stage}
                if latest is not None else None),
        "strategy_by_job": done.id if done is not None else None,
        **result,
    }  # fmt: skip
