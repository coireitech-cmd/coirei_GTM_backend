"""Ad copy the company can paste into Ads Manager: rewrites of its weak ads (the Copy
workflow) and the ads of a campaign brief (the Campaign workflow).

The model writes; Python decides what may be shown. A variant is dropped, never
repaired, when it breaks a rule (``check_variant``): Meta's length limits and call to
action list; a number no cited fact states; a claim word ("best", "free"...) no cited
fact holds; a promised outcome (a job, a visa, a placement rate); a placeholder; a
competitor's name or the word itself; resting on no fact about the company; or the
same words as the ad it replaces. Text only: no image is made or read. Nothing here is
written to an ad platform (meta_publish and meta_autopilot do that).
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import timedelta
from statistics import median
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import Engine

from . import campaigns, inference
from .config import ReasoningSettings, Settings
from .extract.llm import LlmError, PageReader
from .strategy import numbers
from .strategy_facts import YOU, Fact, _fact, identity, number, profile_facts, voice_facts

META_LIMITS = {"headline": 40, "primary_text": 125, "description": 30}
META_CTAS = frozenset({"LEARN_MORE", "SIGN_UP", "SUBSCRIBE", "GET_QUOTE", "CONTACT_US",
                       "BOOK_NOW", "SHOP_NOW", "DOWNLOAD", "APPLY_NOW", "GET_OFFER",
                       "ORDER_NOW", "REQUEST_TIME"})  # fmt: skip
# Claims a company may make only where its own facts say so.
CLAIMS = re.compile(r"#1\b|\b(?:guarantee\w*|number one|best|fastest|cheapest|free)\b", re.I)
AT_RIVALS = re.compile(r"\b(?:compet\w*|rivals?)\b", re.I)
# An outcome the reader is promised (a job, a visa, a placement rate): never in an ad,
# even when the company's own site says it (Meta's and ASCI's rules on promises).
OUTCOME = re.compile(r"\b(?:placement|placed)\s+(?:rate|record)\b|\d+\s*%\s*(?:job\s+)?"
                     r"(?:placement|placed)|\bplaced\s+students\b|\bjob\s+placements?\b|"
                     r"\bsecure\w*\s+(?:\w+\s+){0,3}?(?:jobs?|visas?)\b|\bget\s+hired\b|"
                     r"\bjob\s+guarantee\w*|\bguarantee\w*\s+(?:a\s+)?(?:jobs?|placement|"
                     r"visas?)\b", re.I)  # fmt: skip


def promises(text: str) -> bool:
    """Whether ``text`` promises an outcome (``OUTCOME``)."""
    return OUTCOME.search(text) is not None
PLACEHOLDER = re.compile(r"[{\[<]")
# A fact id the model wrote into the text ("... without cost [f9]."): a citation.
CITED = re.compile(r"\s*[\[(]\s*(f\d+(?:\s*,\s*f\d+)*)\s*[\])]")
TEXTS = ("headline", "primary_text", "description")


class Variant(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True,
                              coerce_numbers_to_str=True)  # Meta ad ids are digits

    ad_id: str = ""
    angle: str = Field(default="", max_length=120)
    headline: str = Field(min_length=1)
    primary_text: str = Field(min_length=1)
    description: str = ""
    cta: str = Field(min_length=1)
    rationale: str = Field(default="", max_length=400)
    facts: list[str] = Field(min_length=1, max_length=12)


def backing(f: Fact) -> bool:
    """A fact that may back what the company's ad says: its own words, offer, customers
    or ads; never a competitor's ad, a derived theme or the list of its pages."""
    return (f["party"] == YOU and not identity(f) and not f["key"].startswith("signal.")
            and f["key"] != "site.pages")


def _same(a: str, b: str) -> bool:
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def interests(raw: Any) -> list[str]:
    """Up to ``MAX_INTERESTS`` plain keywords (targeting, not claims: no fact check);
    meta_publish finds each among Meta's interests."""
    words = [w.strip() for w in raw if isinstance(w, str)] if isinstance(raw, list) else []
    return [w for w in words if 0 < len(w) <= 60][:MAX_INTERESTS]


def check_variant(raw: Any, allowed: dict[str, Fact], rival_names: list[str],
                  current: dict[str, str] | None) -> dict[str, Any] | None:  # fmt: skip
    """The variant as shown, or None when it breaks a rule (see the module)."""
    if isinstance(raw, dict):  # fact ids in the text are moved to the citations
        ids: list[str] = [str(i) for i in raw.get("facts") or []]
        texts = {}
        for k in TEXTS:
            t = str(raw.get(k) or "")
            ids += [i.strip() for m in CITED.finditer(t) for i in m.group(1).split(",")]
            texts[k] = CITED.sub("", t)
        raw = {**raw, **texts, "facts": list(dict.fromkeys(ids))}
    try:
        v = Variant.model_validate(raw).model_dump()
    except ValidationError:
        return None
    v["cta"] = v["cta"].upper()
    if any(len(v[k]) > limit for k, limit in META_LIMITS.items()) or v["cta"] not in META_CTAS:
        return None
    if not all(i in allowed for i in v["facts"]):
        return None
    cited = [allowed[i] for i in v["facts"] if backing(allowed[i])]
    if not cited:
        return None  # the copy rests on the company, not on a rival, a theme or its pages
    ad = [v[k] for k in TEXTS if v[k]]
    said = [*ad, v["angle"], v["rationale"]]
    known = set().union(*(numbers(f["text"]) for f in cited))
    held = " ".join(f["text"] for f in cited)
    if any(numbers(t) - known for t in said):
        return None  # a number no cited fact states
    if any(m.group(0).casefold() not in held.casefold() for t in ad
           for m in CLAIMS.finditer(t)):  # fmt: skip
        return None  # a claim the company's facts do not hold
    if any(PLACEHOLDER.search(t) or AT_RIVALS.search(t) or promises(t) for t in ad):
        return None
    if any(re.search(rf"\b{re.escape(r)}\b", t, re.I) for r in rival_names if r for t in ad):
        return None  # never a competitor's name in an ad
    if current and _same(v["headline"], current.get("headline") or "") and _same(
            v["primary_text"], current.get("primary_text") or ""):  # fmt: skip
        return None  # the same ad again
    return v


# --- the Copy workflow ----------------------------------------------------------------------

MAX_TARGETS = 3
MAX_VARIANTS = 3
MAX_VOICE = 10
COPY_TASK = """Rewrite the company's weak Meta ads so more people click. For each target ad,
write 2 or 3 variants that keep what works in the company's best ad and say the
company's own value in its customers' words.
Answer with JSON only:
{"variants": [{"ad_id": "...", "angle": "...", "headline": "...", "primary_text": "...", "description": "", "cta": "LEARN_MORE|SIGN_UP|SUBSCRIBE|GET_QUOTE|CONTACT_US|BOOK_NOW|SHOP_NOW|DOWNLOAD|APPLY_NOW|GET_OFFER|ORDER_NOW|REQUEST_TIME", "rationale": "...", "facts": ["f?"]}]}
headline at most 40 characters, primary_text at most 125, description at most 30.
Use ONLY the numbered facts and cite the ids each variant rests on, at least one about
the company itself. Write no number, price or claim (best, free, guaranteed, #1) that a
cited fact does not state. Never name a competitor or write placeholders, and never
put fact ids in the ad text (cite them in "facts")."""  # noqa: E501


def _text(c: dict[str, Any]) -> dict[str, str]:
    return {k: c.get(k) or "" for k in ("headline", "primary_text", "description", "cta")}


def copy_targets(inputs: dict[str, Any], settings: Settings
                 ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:  # fmt: skip
    """The weak Meta ads to rewrite (lowest CTR below the account's median, or with a
    falling CTR signal; at most 3, lowest first) and the best one to learn from. Only ads
    with their text and at least ``min_impressions`` in the last ``period_days``."""
    s = settings.reasoning
    rows = [r for r in inputs.get("rows") or [] if r["platform"] == "meta" and r.get("ad_id")]
    if not rows:
        return [], None
    since = max(r["day"] for r in rows) - timedelta(days=s.period_days)
    texts = {c["creative_id"]: c for c in inputs.get("creatives") or []
             if c["platform"] == "meta" and (c.get("headline") or c.get("primary_text"))}
    per: dict[str, dict[str, Any]] = defaultdict(lambda: {"impressions": 0, "clicks": 0})
    for r in rows:
        if r["day"] > since and r.get("creative_id") in texts:
            a = per[r["ad_id"]]
            a["impressions"] += r["impressions"] or 0
            a["clicks"] += r["clicks"] or 0
            a.update(ad_id=r["ad_id"], platform="meta", creative_id=r["creative_id"],
                     campaign_id=r["campaign_id"], ad_group_id=r["ad_group_id"],
                     text=_text(texts[r["creative_id"]]))  # fmt: skip
    ads = [{**a, "ctr": a["clicks"] / a["impressions"]} for a in per.values()
           if a["impressions"] >= s.min_impressions]  # fmt: skip
    if not ads:
        return [], None
    mid = median(a["ctr"] for a in ads)
    falling = {i["entity_id"] for i in (inputs.get("signals") or {}).get("items") or []
               if i.get("entity_level") == "ad" and i.get("metric") in ("ctr", "link_ctr")
               and i.get("status") == "signal" and (i.get("change") or 0) < 0}  # fmt: skip
    weak = sorted(({**a, "falling": a["ad_id"] in falling} for a in ads
                   if a["ctr"] < mid or a["ad_id"] in falling),
                  key=lambda a: (a["ctr"], a["ad_id"]))[:MAX_TARGETS]  # fmt: skip
    weak_ids = {a["ad_id"] for a in weak}
    rest = [a for a in ads if a["ad_id"] not in weak_ids]
    best = max(rest, key=lambda a: (a["ctr"], a["ad_id"])) if rest else None
    return weak, best


def split_test_plan(rows: list[dict[str, Any]], ad_id: str, s: ReasoningSettings
                    ) -> dict[str, Any]:  # fmt: skip
    """How to test a new variant against ``ad_id``, sized exactly as
    ``experiments.design`` will size it: the ad's CTR over the ``BASELINE_DAYS`` up to its
    last day (every day needed), the sample per variant for ``min_relative_effect`` and
    the days that takes at its daily impressions; no baseline otherwise."""
    from .experiments import baseline

    mine = [r for r in rows if r.get("ad_id") == ad_id]
    none = {"status": "no_baseline", "note": "the first run sets the baseline"}
    if not mine:
        return none
    one = mine[0]
    grain = {k: one[k] for k in ("platform", "campaign_id", "ad_group_id", "ad_id")}
    base = baseline(mine, [grain], "ctr", max(r["day"] for r in mine) + timedelta(days=1), None)
    if base is None or not 0 < base["rate"] < 1 or not base["daily"]:
        return none
    p = base["rate"]
    need = campaigns.sample_size(p, s.min_relative_effect)
    days = math.ceil(need / base["daily"])
    return {"metric": "ctr", "baseline_ctr": round(p, 6), "sample_per_variant": need,
            "days": days, "status": "underpowered" if days > s.max_experiment_days else "ready",
            "randomisation": "platform_split_test",
            "how": f"Meta A/B Test: variant 1 against ad {ad_id}"}  # fmt: skip


FELL = "its click rate fell, a significant change"
BELOW = "its click rate is below the account's median"


def _ad_fact(a: dict[str, Any], standing: str) -> Fact:
    """The ad's words, its standing first (a long text is cut at the end)."""
    t = a["text"]
    said = "; ".join(f'{label}: "{t[k]}"' for k, label in (
        ("headline", "headline"), ("primary_text", "text"), ("description", "description"),
        ("cta", "call to action")) if t.get(k))  # fmt: skip
    return _fact(YOU, YOU, [], "creative.text", "creative",
                 f"your Meta ad {a['ad_id']} ({standing}) · {said}", None, [], "found")


def own_facts(inputs: dict[str, Any]) -> list[Fact]:
    """The company's profile and up to ``MAX_VOICE`` of its customers' own words."""
    voice = [f for f in voice_facts(inputs.get("voice") or {}) if f["party"] == YOU]
    return [*profile_facts(inputs.get("bip") or {}), *voice[:MAX_VOICE]]


def rival_names(inputs: dict[str, Any]) -> list[str]:
    return [str(x) for r in inputs.get("rivals") or [] for x in (r.get("name"), r.get("domain"))
            if x]


def ask(engine: Engine, settings: Settings, reader: PageReader | None, organization_id: int,
        name: str, task: str, facts: list[Fact],
        check: Any) -> dict[str, Any]:  # fmt: skip
    """One gated, cached call over numbered ``facts``, as ``reasoning.run_workflow``
    makes it; ``check(answer, allowed)`` -> (result or None, dropped)."""
    from .reasoning import MODEL_DOWN, NO_MODEL, PROMPT_VERSION, SCHEMA_VERSION, _json, unavailable

    allowed = {f["id"]: f for f in facts}
    if reader is None:
        return unavailable(NO_MODEL)
    context = [[f["id"], f["text"], f["status"]] for f in facts]
    key = inference.workflow_key(name, PROMPT_VERSION, SCHEMA_VERSION,
                                 inference.model_tag(reader.s), context)  # fmt: skip
    if (hit := inference.reuse(engine, organization_id, key)) is not None:
        return {**hit[0], "reused_from_job": hit[1]}
    user = "Facts:\n" + "\n".join(f"[{f['id']}] {f['text']}" for f in facts)
    got: dict[str, Any] = {}

    def checked(text: str) -> tuple[Any, bool, int]:
        result, dropped = check(_json(text), allowed)
        got.update(result or {"status": "unavailable", "note": "no variant passed",
                              "recommendations": []}, dropped=dropped)  # fmt: skip
        return result, result is not None, dropped

    try:
        reader.complete(task, user, settings.reasoning.max_tokens,
                        settings.reasoning.reasoning_effort, prompt_version=PROMPT_VERSION,
                        key=key, check=checked)  # fmt: skip
    except inference.LlmInvalidOutput:
        return got or unavailable("no variant passed")
    except LlmError as exc:
        return {**unavailable(MODEL_DOWN), "error": type(exc).__name__}
    return got


def _used(facts: list[Fact], ids: set[str]) -> list[dict[str, Any]]:
    return [{k: f[k] for k in ("id", "key", "text", "status", "citations")}
            for f in facts if f["id"] in ids]


def copy_workflow(engine: Engine, settings: Settings, reader: PageReader | None,
                  organization_id: int, inputs: dict[str, Any]) -> dict[str, Any]:  # fmt: skip
    """Rewrites of the weak Meta ads, one recommendation per ad with its variants and
    its split-test plan (see the module)."""
    from .reasoning import unavailable

    targets, best = copy_targets(inputs, settings)
    if not targets:
        return {**unavailable("required inputs are missing", [
            f"Meta ads with their text and at least {settings.reasoning.min_impressions} "
            f"impressions in the last {settings.reasoning.period_days} days"]),
            "recommendations": []}  # fmt: skip
    ads = [_ad_fact(a, FELL if a["falling"] else BELOW) for a in targets]
    if best is not None:
        ads.append(_ad_fact(best, "the highest click rate of your Meta ads"))
    facts = number([*ads, *own_facts(inputs)])
    by_ad = {a["ad_id"]: a for a in targets}
    rivals = rival_names(inputs)

    def check(answer: Any, allowed: dict[str, Fact]) -> tuple[dict[str, Any] | None, int]:
        raw = (answer or {}).get("variants") if isinstance(answer, dict) else None
        kept: dict[str, list[dict[str, Any]]] = defaultdict(list)
        dropped = 0
        for v in raw if isinstance(raw, list) else []:
            ad = by_ad.get(str((v or {}).get("ad_id", "")) if isinstance(v, dict) else "")
            ok = check_variant(v, allowed, rivals, ad["text"]) if ad else None
            if ok is None or len(kept[ok["ad_id"]]) >= MAX_VARIANTS:
                dropped += 1
                continue
            kept[ok["ad_id"]].append(ok)
        recs: list[dict[str, Any]] = [{"title": f"New copy for ad {ad_id}",
                 "problem": (FELL if by_ad[ad_id]["falling"] else BELOW).capitalize() + ".",
                 "action": f"Run variant 1 against ad {ad_id} with Meta's A/B Test "
                           "(Experiments) tool; keep the others for the next test.",
                 "rationale": "Rewritten from your best ad, your own value and your "
                              "customers' words.",
                 "facts": sorted({i for v in vs for i in v["facts"]}),
                 "direction": "increase", "metric": "ctr", "effort": "low", "risk": "low",
                 "confidence": "medium", "measurement": f"CTR of variant 1 against ad {ad_id}",
                 "needs_experiment": True, "missing": [], "key": f"copy:meta:{ad_id}",
                 "variants": vs,
                 "test_plan": split_test_plan(inputs.get("rows") or [], ad_id,
                                              settings.reasoning)}
                for ad_id, vs in kept.items()]  # fmt: skip
        if not recs:
            return None, dropped
        cited = {i for r in recs for i in r["facts"]}
        return {"status": "inferred", "note": None, "facts": [], "hypotheses": [],
                "missing": [], "recommendations": recs,
                "facts_used": _used(list(allowed.values()), cited)}, dropped  # fmt: skip

    got = ask(engine, settings, reader, organization_id, "copy", COPY_TASK, facts, check)
    for rec in got.get("recommendations") or []:  # fresh numbers, even from the cache
        rec["test_plan"] = split_test_plan(inputs.get("rows") or [],
                                           rec["key"].split(":", 2)[2], settings.reasoning)
    return got


# --- the Campaign workflow ------------------------------------------------------------------

MAX_RIVALS = 5
MAX_RIVAL_ADS = 5
MAX_SETS = 3
MAX_INTERESTS = 5
OBJECTIVES = {"signups": ("signup",), "leads": ("demo", "contact", "signup"),
              "sales": ("pricing",), "traffic": ()}  # fmt: skip
OFFER_KEYS = ("offerings", "product_positioning", "tagline", "positioning_statement",
              "key_messages", "selling_points", "differentiators")  # fmt: skip
CAMPAIGN_TASK = """Plan one Meta ad campaign for the company: who it is for, the angle that
sets it apart from what its competitors' ads keep saying, and 2 or 3 ad sets of 2 or 3
ready ads each. Answer with JSON only:
{"objective": "signups|leads|sales|traffic", "audience": {"text": "...", "facts": ["f?"]}, "angle": {"text": "...", "versus": "what competitors' ads keep saying", "facts": ["f?"]}, "ad_sets": [{"name": "...", "angle": "...", "audience_note": "...", "interests": ["..."], "variants": [{"angle": "...", "headline": "...", "primary_text": "...", "description": "", "cta": "LEARN_MORE|SIGN_UP|SUBSCRIBE|GET_QUOTE|CONTACT_US|BOOK_NOW|SHOP_NOW|DOWNLOAD|APPLY_NOW|GET_OFFER|ORDER_NOW|REQUEST_TIME", "rationale": "...", "facts": ["f?"]}]}], "landing_page": "one of the company's own pages", "test_first": "an ad set name", "watch": ["ctr", "cvr", "cpa"], "facts": ["f?"]}
headline at most 40 characters, primary_text at most 125, description at most 30.
"interests": 2 to 5 plain Meta interest keywords the set's people follow (subjects,
skills, tools, hobbies, e.g. "AutoCAD", "IELTS"); never ages, places, or sensitive traits
(health, religion, politics, money trouble).
Use ONLY the numbered facts and cite them. Ads never name a competitor; "versus" may name
them but says only what their ads say, never their spend, reach, targeting or results.
Write no number, price or claim (best, free, guaranteed, #1) a cited fact does not state.
Never put fact ids in the ad text: cite them in "facts"."""  # noqa: E501


def competitor_ad_facts(rivals: list[dict[str, Any]]) -> list[Fact]:
    """What competitors' imported ads say (latest first as imported), ``MAX_RIVAL_ADS``
    each, of the first ``MAX_RIVALS`` competitors with any."""
    out: list[Fact] = []
    shown = 0
    for r in rivals:
        got = ((r.get("pack") or {}).get("ads") or {}).get("ads") or {}
        values = got.get("value") if got.get("status") == "found" else None
        if not values or shown == MAX_RIVALS:
            continue
        shown += 1
        for ad in values[:MAX_RIVAL_ADS]:
            said = "; ".join(f"{label}: {ad[k]}" for k, label in (
                ("headline", "headline"), ("body", "text"), ("cta", "call to action"))
                if ad.get(k))  # fmt: skip
            if said:
                out.append(_fact(r["domain"], r["name"], [], "ads.ad", "ad",
                                 f"{r['name']} ad · {said}", ad, got.get("citations") or [],
                                 "found"))  # fmt: skip
    return out


def _pages(inputs: dict[str, Any]) -> dict[str, list[str]]:
    kinds = (((inputs.get("you") or {}).get("funnel") or {}).get("page_kinds") or {})
    return {k: list(v) for k, v in (kinds.get("value") or {}).items()} \
        if kinds.get("status") == "found" else {}  # fmt: skip


def _plain_ok(text: str, cited: list[Fact], rivals: list[str], may_name: bool) -> bool:
    from .market.ads import FORBIDDEN

    if numbers(text) - set().union(*(numbers(f["text"]) for f in cited)):
        return False
    named = AT_RIVALS.search(text) or any(re.search(rf"\b{re.escape(r)}\b", text, re.I)
                                          for r in rivals)  # fmt: skip
    if named and not may_name:
        return False
    return not (named and FORBIDDEN.search(text))


def _part(raw: Any, allowed: dict[str, Fact], rivals: list[str], may_name: bool = False,
          audience: bool = False) -> dict[str, Any] | None:  # fmt: skip
    """The brief's audience or angle as kept, or None. An audience may rest on who the
    company serves (its customer type, markets); a ``versus`` line stays only when it
    cites what competitors say (their ads, the theme signals)."""
    if not isinstance(raw, dict) or not isinstance(raw.get("text"), str) or not raw["text"]:
        return None
    ids = [str(i) for i in raw.get("facts") or []]
    if not ids or not all(i in allowed for i in ids):
        return None
    cited = [allowed[i] for i in ids]
    serves = audience and any(f["party"] == YOU and identity(f) for f in cited)
    if not serves and not any(backing(f) for f in cited):
        return None
    rivals_said = any(f["party"] != YOU or f["key"].startswith("signal.") for f in cited)
    said = [raw["text"], str(raw.get("versus") or "") if rivals_said else ""]
    if not all(_plain_ok(t, cited, rivals, may_name and t is said[1]) for t in said if t):
        return None
    return {"text": raw["text"].strip(), **({"versus": said[1].strip()} if said[1] else {}),
            "facts": ids}


def campaign_workflow(engine: Engine, settings: Settings, reader: PageReader | None,
                      organization_id: int, inputs: dict[str, Any]) -> dict[str, Any]:  # fmt: skip
    """One launch-ready campaign brief from the company's offer, its customers' words and
    its competitors' imported ads (see the module and the design). With neither words nor
    ads, a brief from the profile alone, said so (``evidence``) and of low confidence."""
    from .reasoning import unavailable

    own = own_facts(inputs)
    rival_ads = competitor_ad_facts(inputs.get("rivals") or [])
    voice = [f for f in own if f["key"].startswith("voice")]
    if not any(f["key"] in OFFER_KEYS for f in own):
        return {**unavailable("required inputs are missing", [
            "your offer or value propositions in the profile"]),
            "recommendations": []}  # fmt: skip
    lacking = [m for m, have in (("competitors' imported ads", rival_ads),
                                 ("your customers' own words", voice)) if not have]
    alone = len(lacking) == 2
    pages = _pages(inputs)
    root = f"https://{(inputs.get('bip') or {}).get('domain')}/"
    urls = {root, *(u for us in pages.values() for u in us),
            *(c.get("destination_url") for c in inputs.get("creatives") or []
              if c.get("destination_url"))}  # fmt: skip
    site = _fact(YOU, YOU, [], "site.pages", "site pages", "your site pages · " + "; ".join(
        f"{k}: {', '.join(us)}" for k, us in sorted(pages.items())) if pages
        else f"your site · {root}", None, [], "found")  # fmt: skip
    _, best = copy_targets(inputs, settings)
    best_fact = [_ad_fact(best, "the highest click rate of your Meta ads")] if best else []
    from .strategy_facts import theme_signals

    names = {r["domain"]: r["name"] for r in inputs.get("rivals") or []}
    themes = theme_signals(inputs.get("themes"), inputs.get("positioning_map"), names)
    facts = number([*own, site, *best_fact, *rival_ads, *themes])
    rivals = rival_names(inputs)

    def check(answer: Any, allowed: dict[str, Fact]) -> tuple[dict[str, Any] | None, int]:
        if not isinstance(answer, dict):
            return None, 1
        dropped = 0
        audience, angle = (_part(answer.get("audience"), allowed, rivals, audience=True),
                           _part(answer.get("angle"), allowed, rivals, may_name=True))
        landing = str(answer.get("landing_page") or "").strip()
        if audience is None or angle is None or landing.rstrip("/") not in {
                u.rstrip("/") for u in urls}:  # fmt: skip
            return None, 1
        sets: list[dict[str, Any]] = []
        given = answer.get("ad_sets")
        for raw in given if isinstance(given, list) else []:
            if not isinstance(raw, dict) or len(sets) == MAX_SETS:
                dropped += 1
                continue
            label = " ".join(str(raw.get(k) or "") for k in ("name", "angle", "audience_note"))
            if not _plain_ok(label, [], rivals, may_name=False) or not raw.get("name"):
                dropped += 1
                continue
            kept = [v for v in (check_variant(x, allowed, rivals, None)
                                for x in raw.get("variants") or []) if v][:MAX_VARIANTS]
            if not kept:
                dropped += 1
                continue
            sets.append({"name": str(raw["name"]).strip(), "angle": str(raw.get("angle") or ""),
                         "audience_note": str(raw.get("audience_note") or ""),
                         "interests": interests(raw.get("interests")),
                         "variants": kept})  # fmt: skip
        if not sets:
            return None, dropped + 1
        objective = str(answer.get("objective") or "traffic")
        if objective not in OBJECTIVES or not any(k in pages for k in OBJECTIVES[objective]):
            objective = "traffic"
        names_kept = [s["name"] for s in sets]
        first = answer.get("test_first") if answer.get("test_first") in names_kept else sets[0][
            "name"]
        watch = [m for m in answer.get("watch") or [] if m in campaigns.METRICS] or ["ctr"]
        brief = {"objective": objective, "audience": audience, "angle": angle,
                 "ad_sets": sets, "landing_page": landing, "test_first": first,
                 "watch": watch}  # fmt: skip
        if alone:
            brief["evidence"] = "profile only: no competitor ads or customer reviews"
        cited = sorted({*audience["facts"], *angle["facts"],
                        *(i for s in sets for v in s["variants"] for i in v["facts"])})
        rows = inputs.get("rows") or []
        rec = {"title": f"Campaign: {angle['text'][:100]}",
               "problem": "A campaign built from your offer, your customers' words and what "
                          "competitors' ads keep saying.",
               "action": f"Launch these ad sets in Meta Ads Manager; split-test '{first}' "
                         "first.",
               "rationale": angle["text"], "facts": cited, "direction": "increase",
               "metric": watch[0], "effort": "medium", "risk": "medium",
               "confidence": "low" if alone else "medium",
               "measurement": f"{', '.join(watch)} of the campaign",
               "needs_experiment": True, "missing": lacking, "key": "campaign", "brief": brief,
               "test_plan": split_test_plan(rows, best["ad_id"], settings.reasoning)
               if best else {"status": "no_baseline",
                             "note": "the first run sets the baseline"}}  # fmt: skip
        return {"status": "inferred", "note": None, "facts": [], "hypotheses": [],
                "missing": [], "recommendations": [rec],
                "facts_used": _used(list(allowed.values()), set(cited))}, dropped  # fmt: skip

    got = ask(engine, settings, reader, organization_id, "campaign", CAMPAIGN_TASK, facts,
              check)  # fmt: skip
    for rec in got.get("recommendations") or []:  # fresh numbers, even from the cache
        rec["test_plan"] = split_test_plan(inputs.get("rows") or [], best["ad_id"],
                                           settings.reasoning) if best else {
            "status": "no_baseline", "note": "the first run sets the baseline"}  # fmt: skip
    return got
