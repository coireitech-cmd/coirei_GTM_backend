"""Voice of Customer (approved 2026-11-27): what customers say about the company and
each approved competitor (voice.py collects it), read into pains and praise.

Each review or post is tagged by the model, once (cached), as a pain, a praise or
neither, with the aspect it is about from a closed list (business or consumer, as the
company sells) and the words that say it, which must be the review's own: an answer
quoting words the review does not have, or naming an aspect off the list, is dropped.
Counting, shares and comparisons are code, never the model."""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import Engine, delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from . import inference
from .analysis import (
    NO_MODEL,
    _latest,
    _own_domain,
    _rows,
    choose_rivals,
    load_site,
    own_crawl,
    you_pack,
)
from .compare import CONSUMER_THEMES, theme_list
from .config import LlmSettings, Settings
from .content import channels
from .db.models import LlmPageResult
from .discovery import _LoggedCollector, _LoggedSearch, competitors_view
from .domain import JobState
from .extract.llm import LlmError, PageReader
from .jobs import JobStore
from .market.models import Budget
from .pack import cite, fact, unavailable
from .profile import _json
from .search import make_search
from .voice import (
    Item,
    app_id,
    app_store_items,
    city_of,
    load_items,
    places_items,
    search_items,
    store_items,
    text_hash,
    youtube_items,
)

# What a customer can be talking about (name: hint for the model). Both lists share the
# generic aspects, so a services or local firm still tags usefully on either.
BUSINESS_ASPECTS: dict[str, str] = {
    "price and value": "cost, pricing changes, worth the money",
    "ease of use": "learning curve, interface, how simple everyday work is",
    "missing features": "something it cannot do that the customer needs",
    "reliability and bugs": "outages, errors, crashes, data loss",
    "performance": "speed, slowness, limits at scale",
    "support": "help from the vendor: response time, helpfulness",
    "onboarding and setup": "getting started, implementation, migration",
    "integrations": "connecting with other tools, APIs",
    "security and compliance": "security, privacy, certifications",
    "billing and contract": "invoices, renewals, cancellation, lock-in",
    "quality": "how good the work or product is overall",
    "staff and service": "the people: account managers, trainers, consultants",
}
CONSUMER_ASPECTS: dict[str, str] = {
    "price and value": "cost, discounts, worth the money",
    "quality": "how good, durable or tasty the product is",
    "fit and size": "sizing, comfort, fit",
    "delivery": "shipping time, packaging, delivery problems",
    "returns and refunds": "returning, exchanging, getting money back",
    "support": "customer service by email, chat or phone",
    "staff and service": "the people in store or on site, friendliness",
    "ambience": "the place: cleanliness, atmosphere, queues",
    "ease of use": "how easy the product, app or ordering is",
    "reliability and bugs": "broken orders, app or website errors",
}
POLARITIES = ("pain", "praise", "neutral")
TAG_VERSION = "voice-tag-1"
_CACHE_MODEL = "voice"
BATCH = 20
MAX_LINE = 240
TAG_SYSTEM = """You read what customers wrote about ONE company: each numbered line is one
review, comment or forum post. For each line say whether it is a pain (a complaint), a
praise, or neutral (not a customer's experience: an ad, a question, a listing, a
heading), which aspect it is about ONLY from this list: {aspects}; and quote the exact
words of the line that say it. Answer {{"tags": [{{"e": "e1", "polarity": "pain",
"aspect": "...", "quote": "exact words"}}]}}, one item per line; for a neutral line give
only "e" and "polarity". Use only the lines. Answer with JSON only."""
_E = re.compile(r"^e(\d+)$")
_THINK = re.compile(r"<think>.*?</think>", re.S)


def aspect_list(you: dict[str, Any]) -> dict[str, str]:
    """The aspects that fit the company: consumer ones when it sells to people (as
    compare.theme_list decides), the business ones otherwise."""
    return CONSUMER_ASPECTS if theme_list(you) is CONSUMER_THEMES else BUSINESS_ASPECTS


def _key(text: str, aspects: dict[str, str], model: str = "") -> str:
    return hashlib.sha256(f"{text_hash(text)}|{','.join(aspects)}|{model}".encode()).hexdigest()


def _cached(engine: Engine, keys: list[str]) -> dict[str, dict[str, Any]]:
    if not keys:
        return {}
    r = LlmPageResult
    with engine.connect() as conn:
        rows = conn.execute(select(r.text_sha256, r.result).where(
            r.text_sha256.in_(keys), r.model == _CACHE_MODEL,
            r.prompt_version == TAG_VERSION)).all()  # fmt: skip
    return {k: v for k, v in rows}


def _store(engine: Engine, answers: dict[str, dict[str, Any]]) -> None:
    if not answers:
        return
    rows = [{"text_sha256": k, "model": _CACHE_MODEL, "prompt_version": TAG_VERSION,
             "result": v} for k, v in answers.items()]  # fmt: skip
    with engine.begin() as conn:
        conn.execute(pg_insert(LlmPageResult).values(rows).on_conflict_do_nothing(
            index_elements=["text_sha256", "model", "prompt_version"]))  # fmt: skip


def prune_tags(engine: Engine, days: int) -> int:
    """Delete cached tags older than ``days``: each holds a quote of the review, which
    must not outlive it (``gtm-crawl --prune`` passes voc.short_retention_days, the
    shortest a review is kept; a review still stored is simply tagged again)."""
    since = datetime.now(UTC) - timedelta(days=days)
    with engine.begin() as conn:
        result = conn.execute(delete(LlmPageResult).where(
            LlmPageResult.model == _CACHE_MODEL, LlmPageResult.created_at < since))  # fmt: skip
    return int(result.rowcount or 0)


def _valid(answer: Any, text: str, aspects: dict[str, str]) -> dict[str, Any] | None:
    """A tag the review's own words bear out, or None."""
    if not isinstance(answer, dict) or answer.get("polarity") not in POLARITIES:
        return None
    if answer["polarity"] == "neutral":
        return {"polarity": "neutral", "aspect": None, "quote": None}
    aspect, quote = answer.get("aspect"), answer.get("quote")
    if aspect not in aspects or not isinstance(quote, str) or not quote.strip():
        return None
    said = " ".join(quote.split())  # the model saw the text with its spaces folded
    if said.lower() not in " ".join(text.split()).lower():
        return None
    return {"polarity": answer["polarity"], "aspect": aspect, "quote": said}


def _ask(reader: PageReader, batch: list[Item], aspects: dict[str, str],
         settings: LlmSettings) -> dict[int, dict[str, Any]]:  # fmt: skip
    """The batch's valid tags by index; asked once more on an unusable answer."""
    lines = [f"[e{i}] {' '.join(it['text'].split())[:MAX_LINE]}"
             for i, it in enumerate(batch, start=1)]  # fmt: skip
    system = TAG_SYSTEM.format(aspects=", ".join(aspects))
    for _ in range(2):
        answer = reader.complete(system, "Reviews:\n" + "\n".join(lines),
                                 settings.profile_max_tokens,
                                 settings.profile_reasoning_effort)  # fmt: skip
        try:
            data = _json(_THINK.sub("", answer).strip())
        except ValueError:
            continue
        if not isinstance(data, dict) or not isinstance(data.get("tags"), list):
            continue
        out: dict[int, dict[str, Any]] = {}
        for t in data["tags"]:
            m = _E.match(str(t.get("e") or "")) if isinstance(t, dict) else None
            i = int(m.group(1)) - 1 if m else -1
            if 0 <= i < len(batch) and (ok := _valid(t, batch[i]["text"], aspects)):
                out[i] = ok
        return out
    return {}


def tag(reader: PageReader, engine: Engine, items: list[Item], aspects: dict[str, str],
        max_tagged: int, settings: LlmSettings) -> dict[str, dict[str, Any]]:  # fmt: skip
    """Per review (``voice.text_hash`` of its text): its polarity, aspect and quote. The
    first ``max_tagged`` reviews are read; an answer already given is not asked again;
    a review the model did not answer validly is left untagged (asked next time). The
    model being down leaves what was already known."""
    unique: dict[str, Item] = {}
    for it in items:
        unique.setdefault(text_hash(it["text"]), it)
    chosen = list(unique.items())[:max_tagged]
    model = inference.model_tag(reader.s)  # another model or build: asked again
    keys = {h: _key(it["text"], aspects, model) for h, it in chosen}
    known = _cached(engine, list(keys.values()))
    out = {h: known[keys[h]] for h, _ in chosen if keys[h] in known}
    todo = [(h, it) for h, it in chosen if h not in out]
    for start in range(0, len(todo), BATCH):
        batch = todo[start : start + BATCH]
        try:
            got = _ask(reader, [it for _, it in batch], aspects, settings)
        except LlmError:
            break
        fresh = {batch[i][0]: t for i, t in got.items()}
        _store(engine, {keys[h]: t for h, t in fresh.items()})
        out.update(fresh)
    return out


# -- pains and praise per party, and across them ---------------------------------------

QUOTES = 3
# ponytail: fixed shares; per-market baselines if real review volumes defeat them.
OPEN_SHARE = 0.2  # a rival's pain (or praise) this common is a pattern, not one voice
LOW_SHARE = 0.1  # the company's own pain this rare is not a weakness


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _newest(rows: list[tuple[Item, dict[str, Any]]]) -> list[tuple[Item, dict[str, Any]]]:
    """Dated first, the latest first; undated after, in the order read."""
    dated = sorted((r for r in rows if r[0].get("posted_at")),
                   key=lambda r: r[0]["posted_at"], reverse=True)  # fmt: skip
    return (dated + [r for r in rows if not r[0].get("posted_at")])[:QUOTES]


def party_voice(items: list[Item], tags: dict[str, dict[str, Any]], aspects: dict[str, str],
                min_items: int, notes: list[str]) -> dict[str, Any]:  # fmt: skip
    """What one party's customers say: per aspect the pains and praise counted, their
    shares of the customer opinions (tagged pain or praise), the latest quotes; thin
    under ``min_items`` opinions; unavailable, saying why (``notes``), without any."""
    tagged = [(it, tags[h]) for it in items if (h := text_hash(it["text"])) in tags]
    said = [(it, t) for it, t in tagged if t["polarity"] != "neutral"]
    dates = sorted(it["posted_at"].date() for it, _ in said if it.get("posted_at"))
    base = {"items": len(items), "tagged": len(tagged), "opinions": len(said),
            "sources": sorted({str(it["source"]) for it in items}),
            "from": dates[0].isoformat() if dates else None,
            "to": dates[-1].isoformat() if dates else None,
            "thin": len(said) < min_items, "notes": notes}  # fmt: skip
    if not said:
        if untagged := len(items) - len(tagged):  # never read: not "no opinion"
            why = (f"{_plural(untagged, 'review')} not tagged: the model was unavailable or "
                   "gave no valid answer")  # fmt: skip
        elif items:
            why = f"no customer opinion among {_plural(len(items), 'review')} read"
        else:
            why = "no customer reviews found" + (": " + "; ".join(notes) if notes else "")
        return {**base, "aspects": unavailable(why)}
    per: dict[str, list[tuple[Item, dict[str, Any]]]] = {}
    for it, t in said:
        per.setdefault(t["aspect"], []).append((it, t))
    order = list(aspects)
    value: dict[str, Any] = {}
    citations: list[dict[str, Any]] = []

    def rank(a: str) -> tuple[int, int]:  # the most talked about first, then list order
        return -len(per[a]), order.index(a) if a in order else len(order)

    for aspect in sorted(per, key=rank):
        rows = per[aspect]
        pain = sum(t["polarity"] == "pain" for _, t in rows)
        quotes = [{"quote": t["quote"], "polarity": t["polarity"],
                   "url": it.get("url") or it["source"]} for it, t in _newest(rows)]  # fmt: skip
        value[aspect] = {"pain": pain, "praise": len(rows) - pain,
                         "pain_share": round(pain / len(said), 2),
                         "praise_share": round((len(rows) - pain) / len(said), 2),
                         "quotes": quotes}  # fmt: skip
        citations += [cite(q["url"], q["quote"]) for q in quotes]
    note = f"thin: {_plural(len(said), 'customer opinion')} only" if base["thin"] else None
    return {**base, "aspects": fact(value, citations, note=note)}


def _shares(v: dict[str, Any] | None) -> dict[str, Any]:
    return ((v or {}).get("aspects") or {}).get("value") or {}


def _pct(share: float) -> str:
    return f"{round(share * 100)}%"


def openings_and_risks(parties: dict[str, dict[str, Any]], you: str = "you"
                       ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:  # fmt: skip
    """Openings: aspects rivals' customers often complain about (``OPEN_SHARE``) and the
    company's rarely do (``LOW_SHARE``) or have not reviewed. Risks: aspects the
    company's customers often complain about where a rival's often praise it. A thin
    party is labelled so in ``why``."""
    mine, me = _shares(parties.get(you)), parties.get(you) or {}
    rivals = {k: v for k, v in parties.items() if k != you}
    seen = list(dict.fromkeys([*mine, *(a for v in rivals.values() for a in _shares(v))]))

    def who(keys: list[str], share: str, aspect: str, verb: str) -> str:
        return "; ".join(
            f"{k}: {_pct(_shares(rivals[k])[aspect][share])} of its customer opinions {verb} "
            f"{aspect}" + (" (thin)" if rivals[k].get("thin") else "")
            for k in keys
        )

    openings, risks = [], []
    for aspect in seen:
        hurt = [k for k, v in rivals.items()
                if (s := _shares(v).get(aspect)) and s["pain_share"] >= OPEN_SHARE]  # fmt: skip
        loved = [k for k, v in rivals.items()
                 if (s := _shares(v).get(aspect)) and s["praise_share"] >= OPEN_SHARE]  # fmt: skip
        m = mine.get(aspect)
        thin = " (thin)" if mine and me.get("thin") else ""
        if hurt and (m is None or m["pain_share"] < LOW_SHARE):
            if not mine and me.get("items"):  # reviews it has, but no opinion read from them
                yours = f"yours unknown: {(me.get('aspects') or {}).get('note')}"
            elif not mine:
                yours = "no reviews of yours"
            elif m is None:
                yours = f"yours: none about {aspect}{thin}"
            else:
                yours = f"yours: {_pct(m['pain_share'])}{thin}"
            openings.append({"aspect": aspect, "rivals": hurt,
                             "why": f"{who(hurt, 'pain_share', aspect, 'complain about')}; "
                                    f"{yours}"})  # fmt: skip
        if m is not None and m["pain_share"] >= OPEN_SHARE and loved:
            praised = who(loved, "praise_share", aspect, "praise")
            risks.append({"aspect": aspect, "rivals": loved,
                          "why": f"yours: {_pct(m['pain_share'])} complain about {aspect}"
                                 f"{thin}; {praised}"})  # fmt: skip
    return openings, risks


def voice_table(parties: dict[str, dict[str, Any]], aspects: dict[str, str]) -> dict[str, Any]:
    """Aspects (those anyone's customers talk about, in list order) by party, the
    company first: each cell the counts and shares with its quotes cited, unavailable
    for a party without customer opinions, None where its customers say nothing of it."""
    columns = ["you", *(k for k in parties if k != "you")] if "you" in parties else list(parties)

    def cell(key: str, aspect: str) -> dict[str, Any] | None:
        v = parties[key]
        if (v.get("aspects") or {}).get("status") != "found":
            return unavailable((v.get("aspects") or {}).get("note") or "no customer opinions")
        s = _shares(v).get(aspect)
        if s is None:
            return None
        return fact({k: s[k] for k in ("pain", "praise", "pain_share", "praise_share")},
                    [cite(q["url"], q["quote"]) for q in s.get("quotes") or []])  # fmt: skip

    talked = [a for a in aspects if any(a in _shares(v) for v in parties.values())]
    return {"columns": columns, "rows": {a: {k: cell(k, a) for k in columns} for a in talked}}


# -- the voc job ---------------------------------------------------------------------


def _value(pack: dict[str, Any], facet: str, key: str) -> Any:
    return ((pack.get(facet) or {}).get(key) or {}).get("value")


def _party(pack: dict[str, Any], domain: str, name: str | None,
           profiles: Any) -> dict[str, Any]:  # fmt: skip
    """Who to collect for: name, domain, address (a local business's Places lookup),
    whether it sells to people, and its social profiles (platform: url)."""
    named = _value(pack, "business", "name")
    hq = _value(pack, "business", "headquarters")
    return {"domain": domain, "name": name or (named if isinstance(named, str) else domain),
            "address": hq if isinstance(hq, str) and hq.strip() else None,
            "b2c": theme_list(pack) is CONSUMER_THEMES,
            "profiles": profiles if isinstance(profiles, dict) else {}}  # fmt: skip


def _parties(engine: Engine, settings: Settings, organization_id: int
             ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:  # fmt: skip
    """(the company's own pack, each party by key): "you" and every approved
    competitor by domain, with what the latest completed analysis read of it."""
    you = you_pack(engine, settings, organization_id)
    crawl_id = own_crawl(engine, organization_id)
    own = channels(load_site(engine, settings, crawl_id)) if crawl_id is not None else {}
    parties = {"you": _party(you, _own_domain(engine, organization_id), None,
                             (own.get("profiles") or {}).get("value"))}  # fmt: skip
    _, done = _latest(engine, organization_id)
    packs = {r.domain: r.pack for r in _rows(engine, done.id)} if done is not None else {}
    full, light = choose_rivals(competitors_view(engine, organization_id), max_full=10**6)
    for r in full + light:
        pack = packs.get(r["domain"]) or {}
        parties[r["domain"]] = _party(pack, r["domain"], r["name"],
                                      _value(pack, "channels", "profiles"))  # fmt: skip
    return you, {k: p for k, p in parties.items() if p["domain"]}


async def _collect(engine: Engine, settings: Settings, search: Any, collector: Any,
                   p: dict[str, Any], transport: httpx.AsyncBaseTransport | None
                   ) -> list[str]:  # fmt: skip
    """One party's reviews from every source that applies, stored; why any gave none."""
    cfg = settings.voc
    apps: list[str] = []  # app-store listings found: the App Store feed is read for them
    items, notes = await search_items(search, collector, p["name"], p["domain"], cfg, apps,
                                      city_of(p["address"]))
    feeds = []
    if app := app_id(apps):
        feeds.append(app_store_items(app, p["domain"], cfg, transport))
    if "YouTube" in p["profiles"]:
        feeds.append(youtube_items(p["profiles"]["YouTube"], p["domain"], settings, transport))
    if p["b2c"] and p["address"]:
        feeds.append(places_items(p["name"], p["address"], p["domain"], cfg, transport))
    for feed in feeds:
        got, why = await feed
        items += got
        notes += [why] if why else []
    await asyncio.to_thread(store_items, engine, items)
    return notes


async def run_voice(
    engine: Engine,
    settings: Settings,
    job: Any,
    owner: str,
    stage: Any,
    stop: asyncio.Event | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    search_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Run one voc job: collect what the company's and each approved competitor's
    customers say (stored, with what operators imported), tag it and count it. The
    job's result (``voice``) is the whole view."""
    out: dict[str, Any] = {"job_id": job.id, "organization_id": job.organization_id,
                           "status": "completed", "job_status": str(JobState.COMPLETED),
                           "stats": {}, "competitors": []}  # fmt: skip
    cfg = settings.voc
    await stage("parties")
    you, parties = await asyncio.to_thread(_parties, engine, settings, job.organization_id)

    await stage("collect")
    provider = make_search(settings.search, search_transport)
    search = None if provider is None else _LoggedSearch(provider, engine, job.id,
                                                         settings.search.cache_hours)  # fmt: skip
    collector = _LoggedCollector(settings, Budget(max_content_bytes=3_000_000),
                                 transport=transport)  # fmt: skip
    collector.log = (engine, job.id)
    notes: dict[str, list[str]] = {}
    try:
        for key, p in parties.items():
            if stop is not None and stop.is_set():  # what is stored is kept for the resume
                out["job_status"] = str(JobState.PAUSED)
                return out
            notes[key] = await _collect(engine, settings, search, collector, p, transport)
    finally:
        await collector.aclose()
        if search is not None:
            await search.aclose()

    await stage("tag")
    aspects = aspect_list(you)
    loaded = await asyncio.to_thread(load_items, engine, [p["domain"] for p in parties.values()],
                                     cfg.max_items_per_party, job.organization_id)  # fmt: skip
    said = {k: loaded.get(p["domain"], []) for k, p in parties.items()}
    tags: dict[str, dict[str, Any]] = {}
    if settings.llm.model:
        reader = PageReader(replace(settings.llm, timeout=settings.llm.profile_timeout))
        try:
            for items in said.values():
                if stop is not None and stop.is_set():  # tags so far are cached for the resume
                    out["job_status"] = str(JobState.PAUSED)
                    return out
                tags.update(await asyncio.to_thread(tag, reader, engine, items, aspects,
                                                    cfg.max_tagged, settings.llm))  # fmt: skip
        finally:
            reader.close()

    await stage("aggregate")
    voices = {}
    for key, items in said.items():
        voices[key] = party_voice(items, tags, aspects, cfg.min_items, notes[key])
        if not settings.llm.model:
            voices[key]["aspects"] = unavailable(NO_MODEL)
    openings, risks = openings_and_risks(voices)
    out["voice"] = {"parties": voices, "names": {k: p["name"] for k, p in parties.items()},
                    "voice_table": voice_table(voices, aspects), "openings": openings,
                    "risks": risks, "aspects": list(aspects)}  # fmt: skip
    await stage("done")
    await asyncio.to_thread(JobStore(engine).set_stage, job.id, owner, JobState.FINALIZING)
    return out


def voice_view(engine: Engine, organization_id: int) -> dict[str, Any]:
    """The latest completed voc job's view; ``job`` is the latest voc job, perhaps
    still running."""
    latest, done = _latest(engine, organization_id, "voc")
    result = ((done.result or {}).get("voice") or {}) if done is not None else {}
    return {
        "company_id": organization_id,
        "job": ({"job_id": latest.id, "status": latest.status, "stage": latest.stage}
                if latest is not None else None),
        "voiced_by_job": done.id if done is not None else None,
        **result,
    }  # fmt: skip
