"""The marketing reasoning workflows: Performance, Creative, Audience and Funnel analysts,
and the GTM strategy as input (approved 2026-12-01).

Python decides what each workflow may say; the model only interprets:

* Each workflow first checks its required inputs (``requires``). Anything missing makes
  it ``unavailable``, with the list of what is missing, and no model call: a metric that
  was not imported is never estimated, imputed or inferred.
* Its context is numbered facts in the strategy's format (``strategy_facts``): campaign
  totals and signals computed by ``campaigns.py``, the company's voice of customer, its
  site pack and profile. Metric values come only from those facts.
* The answer is checked for shape item by item (Pydantic), then semantically: every cited
  id exists; every number written is in a fact the item cites; ``facts[]`` cite only
  found or derived facts (a hypothesis presented as a fact is dropped); a claim about a
  competitor may not speak of spend, reach, impressions, conversions or performance
  (``FORBIDDEN``). An item that fails is dropped and counted, never repaired.
* A diagnosis keeps facts, hypotheses (with confidence and what would confirm them) and
  missing data apart. A recommendation cites the facts it rests on, says the expected
  direction of the effect (no number a fact does not hold) and whether it needs an
  experiment. It is proposed only: a person accepts it (experiments.py).
* Each call is cached in ``inference_call`` by workflow, prompt, schema, model build and
  context (``inference.workflow_key``): unchanged inputs reuse the last valid output and
  record the job it came from.
* The GTM strategy is the strategy job's latest result, read, never re-run.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import Engine, select

from . import campaigns, experiments, inference, meta_ads
from .analysis import _latest, _rival, _rows, ads_fact, analysis_view, you_pack
from .business_profile import build_business_profile
from .config import Settings
from .db.models import Recommendation as RecommendationRow
from .domain import JobState
from .extract.llm import LlmError, PageReader
from .jobs import JobStore
from .market.ads import FORBIDDEN, load_ads
from .strategy import _IDS, numbers, strategy_view
from .strategy_facts import (
    YOU,
    Fact,
    _fact,
    _flat,
    identity,
    number,
    pack_facts,
    profile_facts,
    social_facts,
    voice_facts,
)
from .voc import voice_view

PROMPT_VERSION = "reasoning-5"
# Bumped whenever validation changes: the cache holds validated outputs.
SCHEMA_VERSION = "diagnosis-4"
_AT_RIVALS = re.compile(r"\b(?:compet\w*|rivals?)\b", re.I)
MAX_FACTS = 60
MAX_ITEMS = 5
WINDOW_DAYS = 90
NO_MODEL = "no model is configured"
MODEL_DOWN = "the model did not answer"
NO_ANSWER = "the model's answer held nothing the facts back"
# A signal fact's numbers that ranking reads (experiments.rank): never the model's.
SIGNAL_STATS = ("metric", "status", "p_adjusted", "change", "practical", "counts")

RULES = """Use ONLY the numbered facts. Answer with JSON only:
{"facts": [{"text": "...", "facts": ["f?"]}],
 "hypotheses": [{"text": "...", "facts": ["f?"], "contradicting": ["f?"], "confidence": "low|medium|high", "would_confirm": "..."}],
 "missing": [{"data": "...", "why": "..."}],
 "recommendations": [{"title": "...", "problem": "...", "action": "...", "rationale": "...", "facts": ["f?"], "direction": "increase|decrease|hold", "metric": "...", "effort": "low|medium|high", "risk": "low|medium|high", "confidence": "low|medium|high", "measurement": "...", "needs_experiment": true, "missing": ["..."]}]}
facts: what the facts show, nothing more. hypotheses: what might explain it, marked as a
guess; contradicting: ids of facts that speak against it. missing: data the facts do not
hold that would change the answer. A recommendation's measurement says which metric shows
whether it worked; its missing lists data that would make it surer. Confidence is a
judgement, not a probability; give no estimate of its impact.
Every fact, hypothesis and recommendation gives the ids of the facts it rests on.
A recommendation is an action THIS company takes, resting on at least one fact about it;
a competitor's pain is an opening for this company, never something to fix for the competitor.
Write no number that is not in a fact you cite; never estimate a metric that is not given.
Say nothing about a competitor's spend, reach, impressions, conversions or performance.
At most 5 items a list, the most important first."""  # noqa: E501


# --- the answer's shape -----------------------------------------------------------------


class _Item(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class Finding(_Item):
    text: str = Field(min_length=1, max_length=600)
    facts: list[str] = Field(min_length=1, max_length=12)


class Hypothesis(Finding):
    confidence: Literal["low", "medium", "high"]
    would_confirm: str = Field(min_length=1, max_length=400)
    # Ids of facts that speak against it (they must exist, like the supporting ones).
    contradicting: list[str] = Field(default_factory=list, max_length=12)


class Missing(_Item):
    data: str = Field(min_length=1, max_length=300)
    why: str = Field(min_length=1, max_length=400)


class Recommendation(_Item):
    title: str = Field(min_length=1, max_length=120)
    problem: str = Field(min_length=1, max_length=400)
    action: str = Field(min_length=1, max_length=400)
    rationale: str = Field(min_length=1, max_length=600)
    facts: list[str] = Field(min_length=1, max_length=12)
    direction: Literal["increase", "decrease", "hold"]
    metric: str | None = Field(default=None, max_length=80)
    effort: Literal["low", "medium", "high"]
    risk: Literal["low", "medium", "high"]
    confidence: Literal["low", "medium", "high"]
    measurement: str = Field(min_length=1, max_length=400)
    needs_experiment: bool
    missing: list[str] = Field(default_factory=list, max_length=8)


LISTS: dict[str, type[_Item]] = {"facts": Finding, "hypotheses": Hypothesis,
                                 "missing": Missing, "recommendations": Recommendation}  # fmt: skip
_TEXTS = {"facts": ("text",), "hypotheses": ("text", "would_confirm"), "missing": ("data", "why"),
          "recommendations": ("title", "problem", "action", "rationale", "metric",
                              "measurement")}  # fmt: skip


# --- inputs and facts -------------------------------------------------------------------


def load_inputs(engine: Engine, settings: Settings, organization_id: int,
                today: date | None = None) -> dict[str, Any]:  # fmt: skip
    """Everything a workflow may read, for one company: its own campaign rows of the last
    ``WINDOW_DAYS`` and their signals, its profile and site pack, the latest analysis
    (its own social accounts, the analysed rivals with their packs), voice of customer and
    strategy."""
    since = (today or date.today()) - timedelta(days=WINDOW_DAYS)
    rows = campaigns.rows(engine, organization_id, since)
    analysis = analysis_view(engine, organization_id)
    voice = voice_view(engine, organization_id)
    return {"rows": rows, "signals": campaigns.signals(rows, settings.reasoning),
            "creatives": campaigns.creatives(engine, organization_id),
            "bip": build_business_profile(engine, settings, organization_id),
            "you": you_pack(engine, settings, organization_id),
            "you_social": analysis.get("you_social"), "themes": analysis.get("themes"),
            "funnel_table": analysis.get("funnel_table"),
            "positioning_map": analysis.get("positioning_map"),
            "rivals": live_ads(engine, [{k: r[k] for k in ("domain", "name", "pack")}
                                        for r in (_rival(row, True)
                                                  for row in _rows(engine, done))])
            if (done := analysis.get("analysed_by_job")) is not None else [],
            "voice": voice if voice.get("voiced_by_job") is not None else None,
            "strategy": strategy_view(engine, organization_id)}  # fmt: skip


def live_ads(engine: Engine, rivals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rivals with their imported ads read now, not as the analysis saw them: an
    import after the analysis reaches the campaign brief at once."""
    return [{**r, "pack": {**(r.get("pack") or {}), "ads": ads_fact(load_ads(engine, [
        r["domain"]]))}} for r in rivals]  # fmt: skip


def n(x: float) -> str:
    """A number as facts state it: whole numbers with thousands separators, others with
    at most 2 decimals and no trailing zeros."""
    if float(x).is_integer():
        return f"{int(x):,}"
    return f"{x:,.2f}".rstrip("0").rstrip(".")


def pct(x: float) -> str:
    return n(round(x * 100, 2)) + "%"


def _totals_text(label: str, t: dict[str, Any], currency: str, definition: Any) -> str:
    said = [f"{n(t['impressions'])} impressions", f"{n(t['clicks'])} clicks"]
    if (ctr := campaigns.value("ctr", t)) is not None:
        lo_hi = campaigns.wilson(int(t["clicks"]), int(t["impressions"]))
        band = f" (95% interval {pct(lo_hi[0])}-{pct(lo_hi[1])})" if lo_hi else ""
        said.append(f"CTR {pct(ctr)}{band}")
    said.append(f"spend {n(t['spend'])} {currency}")
    if (cpc := campaigns.value("cpc", t)) is not None:
        said.append(f"CPC {n(cpc)} {currency}")
    if t.get("conversions") is not None and definition:
        said.append(f"{n(t['conversions'])} conversions ({definition['event_name']}, "
                    f"{definition['attribution_model'].replace('_', ' ')}, counted "
                    f"{definition['counting'].replace('_', ' ')})")  # fmt: skip
        for m in ("cvr", "cpa"):
            if (v := campaigns.value(m, t)) is not None:
                said.append(f"{m.upper()} {pct(v) if m == 'cvr' else n(v) + ' ' + currency}")
    if t.get("revenue") is not None and (roas := campaigns.value("roas", t)) is not None:
        said.append(f"revenue {n(t['revenue'])} {currency}, ROAS {n(roas)}")
    return f"{label}: " + ", ".join(said)


def campaign_facts(rows: list[dict[str, Any]], by: str = "campaign_id") -> list[Fact]:
    """Totals per campaign (or ``by`` another id), definition and currency over the rows'
    days: computed from imported rows, so ``derived``."""
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        if r.get(by):
            groups[(r["platform"], r[by], r["conversion_definition_id"], r["currency"])].append(r)
    out = []
    for (platform, ident, _, currency), g in sorted(groups.items(), key=str):
        t = campaigns._sum(g)
        days = sorted(r["day"] for r in g)
        kind = by.removesuffix("_id").replace("_", " ")
        label = f"your {platform} {kind} {ident}, {days[0]} to {days[-1]}"
        out.append(_fact(YOU, YOU, [], f"campaign.{by}", kind,
                         _totals_text(label, t, currency, g[0]["definition"]), t, [],
                         "derived"))  # fmt: skip
    return out


_CREATIVE_LABELS = (("headline", "headline"), ("primary_text", "text"),
                    ("description", "description"), ("cta", "call to action"),
                    ("format", "format"), ("destination_url", "destination"))  # fmt: skip


def creative_text_facts(inputs: dict[str, Any]) -> list[Fact]:
    """The words of each own creative that has metrics in the window, as imported
    (``found``). Text and metadata only: no image or video is read."""
    shown = {(r["platform"], r["creative_id"]) for r in inputs["rows"] if r.get("creative_id")}
    out = []
    for c in inputs.get("creatives") or []:
        if (c["platform"], c["creative_id"]) not in shown:
            continue
        said = "; ".join(f'{label}: "{c[k]}"' for k, label in _CREATIVE_LABELS if c.get(k))
        if said:
            out.append(_fact(YOU, YOU, [], "creative.text", "creative",
                             f"your {c['platform']} creative {c['creative_id']} · {said}",
                             None, [], "found"))  # fmt: skip
    return out


def signal_facts(signals: dict[str, Any]) -> list[Fact]:
    """Each period-over-period comparison, with its test and verdict (``derived``)."""
    out = []
    for i in signals.get("items") or []:
        p = i["periods"]
        level = i.get("entity_level", "campaign")
        who = f"your {i['platform']} {level} {i.get('entity_id', i['campaign_id'])}"
        if level != "campaign":
            who += f" (campaign {i['campaign_id']})"
        m = {"link_ctr": "link CTR", "spend_without_results": "spend"}.get(
            i["metric"], i["metric"] if i["kind"] == "volume" else i["metric"].upper())
        val = pct if i["metric"] in ("ctr", "cvr", "link_ctr") else n
        cur = f" {i['currency']}" if i.get("currency") else ""
        text = (f"{who}: {m} {val(i['before'])}{cur} ({p[0]} to {p[1]}) then "
                f"{val(i['now'])}{cur} ({p[2]} to {p[3]})")  # fmt: skip
        if i["change"] is not None:
            text += f", a change of {pct(i['change'])}"
        if i["metric"] == "spend_without_results":
            text += (f" while conversions changed {pct(i['conversions_change'])}: spend rose "
                     "without results (described, not tested)")  # fmt: skip
        elif i["status"] == "change":
            text += "; a notable change in volume (described, not tested)"
        elif i["status"] in ("signal", "no_signal"):
            text += (f"; {i['test']}, p {n(round(i['p_value'], 4))}, adjusted "
                     f"{n(round(i['p_adjusted'], 4))}: "
                     + ("a signal" if i["status"] == "signal" else "not a signal"))  # fmt: skip
        elif i["status"] == "insufficient_data":
            text += "; too few events to test"
        else:
            text += "; not tested (a ratio)"
        out.append(_fact(YOU, YOU, [], "signal.campaign", m, text, i, [], "derived"))
    return out


_ICP_KEYS = ("target_segments", "business_types", "company_sizes", "buyer_roles",
             "target_industries", "valuable_customers", "priority_markets")  # fmt: skip


def _own_voice_items(inputs: dict[str, Any]) -> int:
    you = ((inputs.get("voice") or {}).get("parties") or {}).get(YOU) or {}
    return 0 if you.get("thin") else int(you.get("opinions") or 0)


def _confirmed_icp(inputs: dict[str, Any]) -> list[Fact]:
    return [f for f in profile_facts(inputs["bip"]) if f["key"] in _ICP_KEYS
            and f.get("confirmed") is True]  # fmt: skip


def _own_posts(inputs: dict[str, Any]) -> bool:
    top = (inputs.get("you_social") or {}).get("top_posts") or {}
    return top.get("status") == "found" and any(
        p.get("engagement") is not None for ps in (top.get("value") or {}).values() for p in ps)


_OTHER = re.compile(r"\bother\b")


def _plain(text: str) -> str:
    """A funnel value without funnel.py's catch-all ``other`` (a page or form of no known
    kind), which the model would repeat as a page name: dropped from a list, named "an
    unnamed page" in a journey."""
    if "→" in text:
        return _OTHER.sub("an unnamed page", text)
    return ", ".join(x for x in (p.strip() for p in text.split(",")) if x and x != "other")


def _funnel(inputs: dict[str, Any]) -> list[Fact]:
    """The company's own funnel as the latest analysis found it (its funnel table's
    "you" column), and any funnel facet its own site pack holds."""
    rows = (inputs.get("funnel_table") or {}).get("rows") or {}
    out = []
    for row, cells in rows.items():
        you = (cells or {}).get(YOU) or {}
        if you.get("status") != "found" or you.get("value") in (None, ""):
            continue
        if not (said := _plain(_flat(you["value"]))):
            continue
        label = row.replace("_", " ")
        out.append(_fact(YOU, YOU, [], f"funnel.{row}", label, f"your site · {label}: {said}",
                         you["value"], [], "found"))  # fmt: skip
    seen = {f["key"] for f in out}
    return out + [f for f in pack_facts(YOU, YOU, inputs.get("you") or {}, own=True)
                  if f["key"].startswith("funnel.") and f["status"] == "found"
                  and f["key"] not in seen]  # fmt: skip


@dataclass(frozen=True)
class Workflow:
    name: str
    task: str
    # What is missing for it to run (empty: it runs).
    requires: Callable[[dict[str, Any], Settings], list[str]]
    facts: Callable[[dict[str, Any], Settings], list[Fact]]
    # A workflow of its own shape (engine, settings, reader, company, inputs) -> result,
    # instead of run_workflow; ``model``: whether it asks the model at all.
    run: Callable[[Engine, Settings, PageReader | None, int, dict[str, Any]],
                  dict[str, Any]] | None = None
    model: bool = True


def _rules(engine: Engine, settings: Settings, reader: PageReader | None, org: int,
           inputs: dict[str, Any]) -> dict[str, Any]:  # fmt: skip
    from .actions import rules_workflow  # actions reads this module's fact builders

    return rules_workflow(engine, settings, reader, org, inputs)


def _copy(engine: Engine, settings: Settings, reader: PageReader | None, org: int,
          inputs: dict[str, Any]) -> dict[str, Any]:  # fmt: skip
    from .adcopy import copy_workflow  # adcopy reads this module's call machinery

    return copy_workflow(engine, settings, reader, org, inputs)


def _campaign(engine: Engine, settings: Settings, reader: PageReader | None, org: int,
              inputs: dict[str, Any]) -> dict[str, Any]:  # fmt: skip
    from .adcopy import campaign_workflow

    return campaign_workflow(engine, settings, reader, org, inputs)


def _perf_requires(i: dict[str, Any], s: Settings) -> list[str]:
    shown = sum(r["impressions"] for r in i["rows"])
    if shown < s.reasoning.min_impressions:
        return [f"imported campaign rows of the last {WINDOW_DAYS} days with at least "
                f"{s.reasoning.min_impressions} impressions (have {shown})"]  # fmt: skip
    return []


def _creative_requires(i: dict[str, Any], s: Settings) -> list[str]:
    if any(r.get("creative_id") for r in i["rows"]) or _own_posts(i):
        return []
    return ["your own creatives with metrics: campaign rows with a creative_id, or your "
            "social posts with public metrics"]


def _audience_requires(i: dict[str, Any], s: Settings) -> list[str]:
    if _own_voice_items(i) >= s.reasoning.min_voice_items or _confirmed_icp(i):
        return []
    return [f"a completed voice of customer with at least {s.reasoning.min_voice_items} "
            "opinions about you, or an ideal customer profile field you confirmed"]


def _funnel_requires(i: dict[str, Any], s: Settings) -> list[str]:
    return [] if _funnel(i) else ["your site's funnel (trial, demo, signup) found in the "
                                  "latest competitor analysis"]


WORKFLOWS = (
    Workflow("rules", "Turn the campaign signals into actions (no model).",
             lambda i, s: [], lambda i, s: [], run=_rules, model=False),
    Workflow("campaign", "Plan a Meta campaign from the offer and competitors' ads.",
             lambda i, s: [], lambda i, s: [], run=_campaign),
    Workflow("copy", "Rewrite the company's weak Meta ads.", lambda i, s: [],
             lambda i, s: [], run=_copy),
    Workflow("performance", "Diagnose the company's own paid campaign results: what changed, "
             "what might explain it, and what to do next.", _perf_requires,
             lambda i, s: campaign_facts(i["rows"]) + signal_facts(i["signals"])
             + experiment_facts(i.get("experiments") or [])),
    Workflow("creative", "Diagnose which of the company's own creatives and posts work "
             "better and why, and what to make next.", _creative_requires,
             lambda i, s: campaign_facts(i["rows"], "creative_id") + creative_text_facts(i)
             + social_facts(i.get("you_social"))),
    Workflow("audience", "Diagnose who the company's customers are, what they value and "
             "complain about, and whom to reach next.", _audience_requires,
             lambda i, s: _confirmed_icp(i) + [f for f in voice_facts(i.get("voice") or {})
                                               if f["party"] == YOU]
             + [f for f in voice_facts(i.get("voice") or {}) if f["party"] != YOU]),
    Workflow("funnel", "Diagnose the company's own funnel from first visit to customer: "
             "where it loses people and what to fix first.", _funnel_requires,
             lambda i, s: _funnel(i) + campaign_facts(i["rows"])),
)  # fmt: skip


# --- validation ---------------------------------------------------------------------------


def _check_item(name: str, raw: Any, allowed: dict[str, Fact]) -> dict[str, Any] | None:
    try:
        item = LISTS[name].model_validate(raw).model_dump()
    except ValidationError:
        return None
    said = [str(item[k]) for k in _TEXTS[name] if item.get(k)] + list(item.get("missing") or [])
    if name == "missing":  # nothing cited: nothing to state a number from
        return item if not any(numbers(t) for t in said) else None
    cited = list(dict.fromkeys([*item["facts"], *(i for t in said for i in _IDS.findall(t))]))
    against = list(dict.fromkeys(item.get("contradicting") or []))
    if not all(i in allowed for i in (*cited, *against)):
        return None
    facts = [allowed[i] for i in cited]
    if all(identity(f) for f in facts):
        return None  # who the company is backs nothing
    if name == "facts" and any(f["status"] not in ("found", "derived") for f in facts):
        return None  # a reading or guess is a hypothesis, not a fact
    if name == "recommendations" and not any(f["party"] == YOU and not identity(f)
                                             for f in facts):  # fmt: skip
        return None  # only rivals' facts behind it: advice for a rival, not for the company
    if name == "recommendations" and (_AT_RIVALS.search(item["action"]) or any(
            re.search(rf"\b{re.escape(str(f['name']))}\b", item["action"], re.I)
            for f in allowed.values() if f["party"] != YOU)):  # fmt: skip
        return None  # an action aimed at a competitor is not the company's
    known = set().union(*(numbers(f["text"]) for f in facts),
                        *(numbers(allowed[i]["text"]) for i in against))
    if any(numbers(t) - known for t in said):
        return None  # a number no cited fact states: invented
    rivals = [str(f["name"]) for f in facts if f["party"] != YOU]
    # A measurement names the company's own metric to watch: it may say CTR or
    # conversions, never about a rival.
    gauge = str(item.get("measurement") or "")
    claims = [t for t in said if t != gauge] if gauge else said
    if (rivals or any(r.casefold() in t.casefold() for r in rivals for t in claims)) and any(
            FORBIDDEN.search(t) for t in claims):  # fmt: skip
        return None  # no competitor's spend, reach or performance
    if gauge and (_AT_RIVALS.search(gauge) or any(
            re.search(rf"\b{re.escape(str(f['name']))}\b", gauge, re.I)
            for f in allowed.values() if f["party"] != YOU)):  # fmt: skip
        return None  # a competitor's result is never the company's measure
    return {**item, "facts": cited, **({"contradicting": against} if name == "hypotheses"
                                       else {})}  # fmt: skip


def evidence(kept: dict[str, list[Any]]) -> dict[str, list[str]]:
    """The diagnosis's supporting and contradicting fact ids, from its hypotheses."""
    hyps = kept.get("hypotheses") or []
    return {"supporting_evidence": list(dict.fromkeys(i for h in hyps for i in h["facts"])),
            "contradicting_evidence": list(dict.fromkeys(
                i for h in hyps for i in h.get("contradicting") or []))}  # fmt: skip


def validate(answer: Any, allowed: dict[str, Fact]) -> tuple[dict[str, list[Any]], int]:
    """The answer's lists, each holding only the items that pass, and how many dropped."""
    data = answer if isinstance(answer, dict) else {}
    kept: dict[str, list[Any]] = {}
    dropped = 0
    for name in LISTS:
        raw = data[name] if isinstance(data.get(name), list) else []
        items = [_check_item(name, r, allowed) for r in raw]
        dropped += items.count(None)
        kept[name] = [i for i in items if i is not None][:MAX_ITEMS]
    return kept, dropped


def _json(text: str) -> Any:
    try:
        return json.loads(re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip())
    except ValueError:
        return None


# --- running ------------------------------------------------------------------------------


def unavailable(why: str, missing: list[str] | None = None) -> dict[str, Any]:
    return {"status": "unavailable", "note": why, "missing": missing or []}


def _priority(f: Fact) -> int:
    """Which facts a call keeps first when there are more than ``MAX_FACTS``."""
    if f["key"].startswith("signal."):
        return 0 if (f.get("value") or {}).get("status") == "signal" else 1
    return {"experiment": 2}.get(f["key"], 3 if f["key"].startswith("campaign.") else 4)


def run_workflow(engine: Engine, settings: Settings, reader: PageReader | None,
                 organization_id: int, wf: Workflow, inputs: dict[str, Any]
                 ) -> dict[str, Any]:  # fmt: skip
    """One workflow: unavailable without its required inputs (no call), the last valid
    output when its inputs are unchanged (no call), else one gated call, validated."""
    if missing := wf.requires(inputs, settings):
        return unavailable("required inputs are missing", missing)
    every = wf.facts(inputs, settings)
    if len(every) > MAX_FACTS:  # the strongest evidence first; the rest counted, not hidden
        every = sorted(every, key=_priority)
    facts = number(every[:MAX_FACTS])
    omitted = len(every) - len(facts)
    allowed = {f["id"]: f for f in facts}
    user = "Facts:\n" + "\n".join(f"[{f['id']}] {f['text']}" + (
        " (unconfirmed)" if f.get("confirmed") is False else "") for f in facts)  # fmt: skip
    system = f"{wf.task}\n{RULES}"
    context = [[f["id"], f["text"], f["status"]] for f in facts]
    used = [{**{k: f[k] for k in ("id", "key", "text", "status", "citations")},
             **({"stats": {k: f["value"].get(k) for k in SIGNAL_STATS}}
                if f["key"] == "signal.campaign" else {})} for f in facts]  # fmt: skip
    if reader is None:
        return unavailable(NO_MODEL)
    key = inference.workflow_key(wf.name, PROMPT_VERSION, SCHEMA_VERSION,
                                 inference.model_tag(reader.s), context)  # fmt: skip
    if (hit := inference.reuse(engine, organization_id, key)) is not None:
        return {**hit[0], "reused_from_job": hit[1]}
    result: dict[str, Any] = {}

    def check(text: str) -> tuple[Any, bool, int]:
        kept, dropped = validate(_json(text), allowed)
        ok = any(kept[k] for k in ("facts", "hypotheses", "recommendations"))
        result.update({"status": "inferred" if ok else "unavailable",
                       "note": None if ok else NO_ANSWER, **kept, **evidence(kept),
                       "dropped": dropped,
                       "facts_used": used, "facts_omitted": omitted})  # fmt: skip
        if omitted:
            result["missing"] = [*kept["missing"], {
                "data": f"{omitted} more facts the model was not shown",
                "why": f"a call holds at most {MAX_FACTS} facts: significant signals, "
                       "other signals, experiments and totals were kept first"}]  # fmt: skip
        return (result if ok else None), ok, dropped

    try:
        reader.complete(system, user, settings.reasoning.max_tokens,
                        settings.reasoning.reasoning_effort, prompt_version=PROMPT_VERSION,
                        key=key, check=check)  # fmt: skip
    except inference.LlmInvalidOutput as exc:
        return {**result, "error": type(exc).__name__}  # what check found: nothing backed
    except LlmError as exc:
        out = unavailable(MODEL_DOWN)
        out["error"] = type(exc).__name__
        return out
    return result


def gtm_strategy(inputs: dict[str, Any]) -> dict[str, Any]:
    """The latest completed strategy, as it is (the strategy job writes it; never re-run)."""
    view = inputs.get("strategy") or {}
    if view.get("strategy_by_job") is None:
        return unavailable("required inputs are missing", ["a completed strategy job"])
    return {"status": "found", "strategy_by_job": view["strategy_by_job"],
            "parts": view.get("parts"), "model": view.get("model")}  # fmt: skip


def reader_for(settings: Settings) -> PageReader | None:
    if not settings.llm.model:
        return None
    return PageReader(replace(settings.llm, timeout=settings.llm.profile_timeout))


# --- the job ------------------------------------------------------------------------------

DEADLINE = "the job's inference time ran out"


def experiment_facts(evaluated: list[dict[str, Any]]) -> list[Fact]:
    """Each evaluated experiment's verdict: what was learned, for the next run. A retired
    (deprecated) result is left out; each says whether a person validated it."""
    out = []
    for e in evaluated:
        if e.get("learning_status") == "deprecated":
            continue
        ev = e.get("evaluation") or {}
        text = f"your experiment {e['id']}: {e['verdict']}"
        if e["verdict"] in ("win", "loss", "inconclusive") and ev.get("lift") is not None:
            text += (f", {e['primary_metric'].upper()} {pct(ev['control_rate'])} control, "
                     f"{pct(ev['treatment_rate'])} treatment, lift {pct(ev['lift'])}, "
                     f"{e['measure_start']} to {e['measure_end']}")  # fmt: skip
        if e.get("learning_status") == "validated":
            text += "; validated by a person"
        elif e.get("learning_status") == "provisional":
            text += "; provisional: one result, not a general rule"
        if e.get("confounders"):
            text += f"; possible confounders: {', '.join(e['confounders'])}"
        # Last: a long hypothesis is what the length cap shortens.
        text += f"; tested: {e['hypothesis']}"
        out.append(_fact(YOU, YOU, [], "experiment", "experiment", text, None, [], "derived"))
    return out


async def run_reasoning(
    engine: Engine,
    settings: Settings,
    job: Any,
    owner: str,
    stage: Any,
    stop: asyncio.Event | None = None,
    transport: Any = None,
    search_transport: Any = None,
) -> dict[str, Any]:
    """Run one reasoning job: evaluate the experiments whose time has come, then each
    workflow in turn (unavailable without its inputs), within the job's inference
    deadline (past it, the rest are unavailable and the job completes partial); rank and
    store the recommendations. If the model failed for every workflow that asked it,
    the job fails and the last completed reasoning stays the one served. Fetches only
    the company's own Meta ad results first (meta_ads.py; accounts not synced for an
    hour), never failing on them."""
    org = job.organization_id
    out: dict[str, Any] = {"job_id": job.id, "organization_id": org, "status": "completed",
                           "job_status": str(JobState.COMPLETED), "stats": {},
                           "competitors": []}  # fmt: skip
    await stage("ads_sync")
    synced = await meta_ads.sync_company(engine, settings, org,
                                                  meta_ads.BEFORE_REASONING,
                                                  transport=transport)  # fmt: skip
    await stage("experiments")
    evaluated = []
    for e in await asyncio.to_thread(experiments.experiments_of, engine, org):
        if e["status"] != "evaluated":
            e = await asyncio.to_thread(experiments.evaluate, engine, org, e["id"])
        evaluated.append(e)
    await stage("inputs")
    inputs = await asyncio.to_thread(load_inputs, engine, settings, org)
    inputs["experiments"] = [e for e in evaluated if e["status"] == "evaluated"]
    reader = reader_for(settings)
    results: dict[str, Any] = {}
    down = 0
    try:
        with inference.bind(engine, org, job.id, "reasoning",
                            settings.reasoning.max_inference_seconds):  # fmt: skip
            for wf in WORKFLOWS:
                if stop is not None and stop.is_set():  # outputs so far are cached for the resume
                    out["job_status"] = str(JobState.PAUSED)
                    return out
                await stage(wf.name)
                if wf.model and (down or any(r.get("note") == DEADLINE
                                             for r in results.values())):  # fmt: skip
                    results[wf.name] = unavailable(MODEL_DOWN if down else DEADLINE)
                    continue
                if wf.run is not None:
                    got = await asyncio.to_thread(wf.run, engine, settings, reader, org, inputs)
                else:
                    got = await asyncio.to_thread(run_workflow, engine, settings, reader, org,
                                                  wf, inputs)  # fmt: skip
                if got.get("note") == MODEL_DOWN:
                    if got.get("error") == "LlmTimeout" and _spent():
                        got = unavailable(DEADLINE)
                    else:
                        down += 1
                results[wf.name] = got
    finally:
        if reader is not None:
            reader.close()
    asked = {wf.name for wf in WORKFLOWS if wf.model}
    if down and not any(r["status"] == "inferred" for k, r in results.items() if k in asked):
        out["job_status"], out["stats"]["stop_reason"] = str(JobState.FAILED), MODEL_DOWN
        return out
    await stage("ranking")
    ranked = experiments.rank(results)
    ids = await asyncio.to_thread(experiments.store, engine, org, job.id, ranked)
    out["reasoning"] = {
        "model": inference.model_tag(settings.llm) if settings.llm.model else None,
        "partial": any(r.get("note") == DEADLINE for r in results.values()),
        "workflows": results, "gtm_strategy": gtm_strategy(inputs),
        "recommendations": [{"id": i, "rank": r["rank"], "workflow": r["workflow"],
                             "score": r["score"], **r["payload"]}
                            for i, r in zip(ids, ranked, strict=True)],
        "experiments": [{k: e[k] for k in ("id", "status", "verdict")} for e in evaluated],
        "signals": inputs["signals"], "ads_sync": synced,
    }  # fmt: skip
    await stage("done")
    await asyncio.to_thread(JobStore(engine).set_stage, job.id, owner, JobState.FINALIZING)
    return out


def _spent() -> bool:
    """Whether the bound inference deadline has passed."""
    try:
        inference.left(1.0)
    except inference.LlmTimeout:
        return True
    return False


def reasoning_view(engine: Engine, organization_id: int) -> dict[str, Any]:
    """The latest completed reasoning job's view, the recommendations' current status
    (a person decides after the job), and ``job``, the latest reasoning job."""
    latest, done = _latest(engine, organization_id, "reasoning")
    result = ((done.result or {}).get("reasoning") or {}) if done is not None else {}
    if result.get("recommendations"):
        with engine.connect() as conn:
            now = {r.id: r for r in conn.execute(select(
                RecommendationRow.id, RecommendationRow.status, RecommendationRow.decided_by,
                RecommendationRow.decided_at).where(
                RecommendationRow.organization_id == organization_id,
                RecommendationRow.job_id == done.id))}  # fmt: skip
        result = {**result, "recommendations": [
            {**r, "status": now[r["id"]].status, "decided_by": now[r["id"]].decided_by,
             "decided_at": now[r["id"]].decided_at} if r["id"] in now else r
            for r in result["recommendations"]]}  # fmt: skip
    return {"company_id": organization_id,
            "job": ({"job_id": latest.id, "status": latest.status, "stage": latest.stage}
                    if latest is not None else None),
            "reasoned_by_job": done.id if done is not None else None, **result}  # fmt: skip
