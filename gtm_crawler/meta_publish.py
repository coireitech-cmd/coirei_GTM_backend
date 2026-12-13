"""Publish an accepted campaign brief (adcopy.campaign_workflow) to the company's Meta
ad account, everything PAUSED: one campaign (its daily budget), one ad set per brief ad
set, and per variant an ad creative (the company's poster, its Facebook Page) and an ad.
Nothing delivers or spends until a person activates it (meta_run.activate).

How it runs comes from the connection's ads settings (meta_ads_settings, set through
meta_run's route), by ``lead_mode``:

* ``traffic``: link clicks to the brief's landing page (OUTCOME_TRAFFIC).
* ``pixel``: conversions the Pixel records (``custom_event_type``; PURCHASE is a sale,
  anything else a lead).
* ``instant_form``: a Meta Instant Form on the Page (created here, once per brief, from
  ``lead_form``), the ad opens it; leads are read back by meta_run.

Where: ``custom_locations`` (a radius around points) when set, else ``countries``; the
age range; no Advantage+ audience widening (the settings are what is targeted).

Who (detailed targeting, ``flexible_spec``: AND between groups, OR inside one): the ad
set's own ``interests`` (keywords the brief gives, each found among Meta's interests by
name, else dropped), then the settings' ``detailed_targeting.include`` (what every set
must match); ``exclude`` is excluded. Interest ids are checked still valid at Meta (it
retires them). An ad set whose audience Meta estimates under ``MIN_AUDIENCE`` loses its
own interests. Detailed targeting stays strict (Meta's default) except where Meta widens
it for the optimisation goal (``FORCED_EXPANSION``), which is recorded. All of this is
looked up before anything is created.

An experiment brief (``experiment``: meta_experiment) differs: the campaign gets a
``spend_cap`` and no budget; each ad set its own ``daily_budget``, ``start_time`` /
``end_time``, and ``geo`` (Meta ``geo_locations``, in place of the settings' location);
every set the experiment's ``locales``. ``daily_budget`` is then the most one stage may
spend a day: each stage's set budgets must sum within it.

Guards, before any Meta call: a ``campaign`` recommendation a person accepted, published
once; the company's own connected Meta ad account; settings with a Page; the kill switch
off; a daily budget within ``daily_cap``; a poster for every ad. At Meta, the token must
hold ``ads_management``. A failure part way leaves what was created (paused) and says so;
nothing is retried. Every write is audited (meta_api).
"""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import Engine, select, update
from starlette.concurrency import run_in_threadpool

from . import creatives
from .config import Settings
from .connect import stored, token_for
from .db.models import MetaAdsSettings, Recommendation
from .meta_api import Meta, PublishError
from .rawstore import make_rawstore

__all__ = ["PublishError", "ads_settings", "publish"]

PAUSED = "PAUSED"
# CTAs an Instant Form ad accepts; any other in the brief becomes LEARN_MORE.
FORM_CTAS = frozenset({"APPLY_NOW", "DOWNLOAD", "GET_QUOTE", "LEARN_MORE", "SIGN_UP",
                       "SUBSCRIBE"})  # fmt: skip
FORM_QUESTIONS = [{"type": "FULL_NAME"}, {"type": "PHONE"}]
# An Instant Form's last screen: its button sends whoever signed up on to the landing page.
THANK_YOU = {"title": "You're on the list!",
             "body": "Next step: see the full details and reserve your place.",
             "button_text": "See the details"}  # fmt: skip
# Under this many people (Meta's monthly estimate) an ad set barely delivers.
MIN_AUDIENCE = 1000
# Detailed-targeting kinds Meta takes as bare numbers, not {id, name}.
INT_TYPES = frozenset({"education_statuses", "relationship_statuses"})
# Optimisation goals for which Meta turns Advantage detailed targeting on, no opt-out.
FORCED_EXPANSION = frozenset({"OFFSITE_CONVERSIONS", "LINK_CLICKS"})


def ads_settings(engine: Engine, connection_id: int) -> Any:
    with engine.connect() as c:
        return c.execute(select(MetaAdsSettings).where(
            MetaAdsSettings.connection_id == connection_id)).first()


def _brief(engine: Engine, organization_id: int, recommendation_id: int) -> dict[str, Any]:
    r = Recommendation
    with engine.connect() as c:
        row = c.execute(select(r.workflow, r.status, r.payload).where(
            r.id == recommendation_id, r.organization_id == organization_id)).one_or_none()
    if row is None or row.workflow != "campaign" or not (row.payload or {}).get("brief"):
        raise PublishError(f"no campaign brief {recommendation_id}")
    if row.status != "accepted":
        raise PublishError("only a campaign brief a person accepted is published")
    if (row.payload or {}).get("published"):
        raise PublishError("this brief was already published")
    return dict(row.payload["brief"])


def _save(engine: Engine, recommendation_id: int, published: dict[str, Any]) -> None:
    r = Recommendation
    with engine.begin() as c:
        payload = c.execute(select(r.payload).where(r.id == recommendation_id)).scalar_one()
        c.execute(update(r).where(r.id == recommendation_id).values(
            payload={**payload, "published": published}))


def group(items: list[dict[str, Any]]) -> dict[str, list[Any]]:
    """Picked targets as Meta's spec groups them: by type."""
    out: dict[str, list[Any]] = {}
    for i in items:
        out.setdefault(i["type"], []).append(
            int(i["id"]) if i["type"] in INT_TYPES else
            {"id": str(i["id"]), "name": i.get("name")})  # fmt: skip
    return out


def targeting(cfg: Any, interests: list[dict[str, Any]] | None = None,
              invalid: frozenset[str] = frozenset(), geo: dict[str, Any] | None = None,
              locales: list[int] | None = None) -> dict[str, Any]:  # fmt: skip
    """The ad set's targeting: where, ages, then who (see the module). ``interests``: the
    set's own, found at Meta; ``invalid``: interest ids Meta no longer takes; ``geo``: the
    set's own location (an experiment's); ``locales``: Meta language ids."""
    geo_, where = geo, {"custom_locations": [
        {"latitude": p["lat"], "longitude": p["lng"], "radius": p["radius_km"],
         "distance_unit": "kilometer"} for p in cfg.custom_locations]} \
        if cfg.custom_locations else {"countries": list(cfg.countries)}  # fmt: skip
    spec: dict[str, Any] = {"geo_locations": geo_ or where, "age_min": cfg.age_min,
                            "age_max": cfg.age_max,
                            "targeting_automation": {"advantage_audience": 0}}  # fmt: skip
    if locales:
        spec["locales"] = list(locales)
    picked = cfg.detailed_targeting or {}

    def ok(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [i for i in items if not (i["type"] == "interests" and str(i["id"]) in invalid)]

    own = [{**i, "type": "interests"} for i in interests or []]
    if flex := [g for g in (group(own), group(ok(picked.get("include") or []))) if g]:
        spec["flexible_spec"] = flex
    if exclude := group(ok(picked.get("exclude") or [])):
        spec["exclusions"] = exclude
    return spec


def _bare(name: str) -> str:
    return re.sub(r"\s*\(.*?\)", "", name).strip().casefold()


async def find_interests(meta: Meta, words: list[str]
                         ) -> tuple[list[dict[str, Any]], list[str]]:  # fmt: skip
    """(Meta interests found, words dropped): Meta's top match for each word, kept only
    when one name holds the other ("AutoCAD" -> "AutoCAD (software)", not "Crochet")."""
    # ponytail: name-containment match; an LLM pick from the top hits if too many drop
    found: list[dict[str, Any]] = []
    dropped: list[str] = []
    for word in words:
        got = await meta.call("GET", "search", f"interest search '{word}'",
                              params={"type": "adinterest", "q": word, "limit": 5})
        top = next(iter(got.get("data") or []), None)
        name, want = _bare(str((top or {}).get("name") or "")), word.strip().casefold()
        if top and name and (want in name or name in want):
            if str(top["id"]) not in {f["id"] for f in found}:
                found.append({"id": str(top["id"]), "name": top["name"]})
        else:
            dropped.append(word)
    return found, dropped


async def invalid_interests(meta: Meta, ids: set[str]) -> frozenset[str]:
    """The interest ids Meta no longer takes (it retires interests now and then)."""
    if not ids:
        return frozenset()
    got = await meta.call("GET", "search", "interest check", params={
        "type": "adinterestvalid", "interest_fbid_list": json.dumps(sorted(ids))})
    rows = [r for r in got.get("data") or [] if isinstance(r, dict)]
    if not rows:  # an answer naming none is no verdict: Meta's ad set check still holds
        return frozenset()
    return frozenset(ids - {str(r["id"]) for r in rows if r.get("valid") and "id" in r})


async def audience(meta: Meta, act: str, spec: dict[str, Any],
                   per_set: dict[str, Any]) -> int | None:  # fmt: skip
    """Meta's lower estimate of the monthly people the targeting reaches; None when Meta
    gives none (a guard, not a gate)."""
    params = {"targeting_spec": json.dumps(spec),
              "optimization_goal": per_set["optimization_goal"]}  # fmt: skip
    if "promoted_object" in per_set:
        params["promoted_object"] = per_set["promoted_object"]
    try:
        got = await meta.call("GET", f"{act}/delivery_estimate", "audience estimate",
                              params=params)  # fmt: skip
    except PublishError:
        return None
    low = (got.get("data") or [{}])[0].get("estimate_mau_lower_bound")
    return int(low) if str(low).isdigit() else None


def plan(cfg: Any) -> tuple[str, dict[str, Any]]:
    """The campaign objective and what each ad set adds for the lead mode."""
    if cfg.lead_mode == "instant_form":
        return "OUTCOME_LEADS", {"optimization_goal": "LEAD_GENERATION",
                                 "destination_type": "ON_AD",
                                 "promoted_object": json.dumps({"page_id": cfg.page_id})}
    if cfg.lead_mode == "pixel":
        return ("OUTCOME_SALES" if cfg.custom_event_type == "PURCHASE" else "OUTCOME_LEADS",
                {"optimization_goal": "OFFSITE_CONVERSIONS",
                 "promoted_object": json.dumps({"pixel_id": cfg.pixel_id,
                                                "custom_event_type": cfg.custom_event_type})})
    return "OUTCOME_TRAFFIC", {"optimization_goal": "LINK_CLICKS"}


def check(cfg: Any, daily_budget: int, brief: dict[str, Any] | None = None) -> None:
    """What the settings (and an experiment brief) must hold before anything is sent to
    Meta."""
    if cfg is None or not cfg.page_id:
        raise PublishError("set the ads settings (at least the Facebook Page) first")
    if cfg.kill:
        raise PublishError("the kill switch is on for this ad account")
    if cfg.daily_cap <= 0 or not 0 < daily_budget <= cfg.daily_cap:
        raise PublishError(f"the daily budget must be positive and within the daily cap "
                           f"({cfg.daily_cap}); set the cap in the ads settings")  # fmt: skip
    if not (cfg.custom_locations or cfg.countries):
        raise PublishError("set countries or custom locations in the ads settings")
    if cfg.lead_mode == "pixel" and not (cfg.pixel_id and cfg.custom_event_type):
        raise PublishError("pixel mode needs a Pixel and its event in the ads settings")
    if cfg.lead_mode == "instant_form" and not (cfg.lead_form or {}).get("privacy_url"):
        raise PublishError("an Instant Form needs a privacy policy URL in the ads settings")
    if brief and brief.get("experiment"):
        sets = brief["ad_sets"]
        if missing := [x["name"] for x in sets if not (x.get("stage") and x.get("daily_budget"))]:
            raise PublishError(f"experiment ad sets need a stage and a daily budget: {missing}")
        try:
            ends = {x["name"]: datetime.fromisoformat(x["end_time"]) for x in sets}
            starts = {x["name"]: datetime.fromisoformat(x["start_time"]) for x in sets
                      if x.get("start_time")}  # fmt: skip
            s1_end = max(ends[x["name"]] for x in sets if x["stage"] == 1)
            late = [x["name"] for x in sets if x["stage"] == 2
                    and not (x["name"] in starts and starts[x["name"]] >= s1_end)]
        except (KeyError, TypeError, ValueError) as exc:
            raise PublishError(f"every experiment ad set needs an end time with its offset, "
                               f"stage 2 a start time ({exc})") from exc  # fmt: skip
        if late:
            raise PublishError(f"stage 2 sets must start after stage 1 ends: {late}")
        for stage in sorted({x["stage"] for x in sets}):
            total = sum(int(x["daily_budget"]) for x in sets if x["stage"] == stage)
            if total > daily_budget:
                raise PublishError(f"stage {stage} ad sets ask {total} a day, over the daily "
                                   f"budget {daily_budget}")  # fmt: skip


async def _who(meta: Meta, cfg: Any, act: str, ad_sets: list[dict[str, Any]],
               per_set: dict[str, Any], locales: list[int] | None = None
               ) -> tuple[dict[str, tuple[dict[str, Any], dict[str, Any]]], list[str]]:  # fmt: skip
    """Per ad set name, (its targeting, what was dropped and estimated); and the
    settings' interests Meta no longer takes. Only lookups: nothing is created."""
    found = {s["name"]: await find_interests(meta, s.get("interests") or [])
             for s in ad_sets}  # fmt: skip
    picked = [i for k in ("include", "exclude")
              for i in (cfg.detailed_targeting or {}).get(k) or []]  # fmt: skip
    invalid = await invalid_interests(meta, {
        *(str(i["id"]) for i in picked if i["type"] == "interests"),
        *(i["id"] for own, _ in found.values() for i in own)})  # fmt: skip
    who = {}
    for s in ad_sets:
        own, dropped = found[s["name"]]
        dropped = dropped + [i["name"] for i in own if i["id"] in invalid]
        own = [i for i in own if i["id"] not in invalid]
        spec = targeting(cfg, own, invalid, s.get("geo"), locales)
        info: dict[str, Any] = {"dropped": dropped}
        if own:
            low = info["estimate"] = await audience(meta, act, spec, per_set)
            if low is not None and low < MIN_AUDIENCE:
                spec = targeting(cfg, None, invalid, s.get("geo"), locales)
                info["narrowed"] = (f"about {low} people with its interests (under "
                                    f"{MIN_AUDIENCE}): its interests dropped")  # fmt: skip
        info["expanded"] = ("flexible_spec" in spec
                            and per_set["optimization_goal"] in FORCED_EXPANSION)
        who[s["name"]] = (spec, info)
    named = [str(i.get("name") or i["id"]) for i in picked
             if i["type"] == "interests" and str(i["id"]) in invalid]  # fmt: skip
    return who, named


def poster_for(posters: dict[str, int], ad_set: str, n: int) -> int | None:
    return posters.get(f"{ad_set}/{n}") or posters.get(ad_set)


async def _form(meta: Meta, cfg: Any, brief: dict[str, Any]) -> str:
    """A new Instant Form on the Page (with the Page's own token), whose last screen
    sends people on to the landing page."""
    page = await meta.call("GET", cfg.page_id, "Page token", params={"fields": "access_token"})
    f = cfg.lead_form or {}
    link = f.get("follow_up_url") or brief["landing_page"]
    got = await meta.call("POST", f"{cfg.page_id}/leadgen_forms", "Instant Form", {
        "name": (f.get("name") or f"GTM · {brief['angle']['text']}")[:100],
        "questions": json.dumps(f.get("questions") or FORM_QUESTIONS),
        "privacy_policy": json.dumps({"url": f["privacy_url"],
                                      "link_text": f.get("privacy_text") or "Privacy policy"}),
        "follow_up_action_url": link,
        "thank_you_page": json.dumps({**THANK_YOU, **(f.get("thank_you") or {}),
                                      "button_type": "VIEW_WEBSITE", "website_url": link}),
        "locale": f.get("locale") or "en_US"}, token=page["access_token"])  # fmt: skip
    return str(got["id"])


async def publish(engine: Engine, settings: Settings, organization_id: int,
                  recommendation_id: int, connection_id: int, daily_budget: int,
                  posters: dict[str, int],
                  transport: httpx.AsyncBaseTransport | None = None
                  ) -> dict[str, Any]:  # fmt: skip
    """Create the accepted brief in Meta, paused (see the module). ``daily_budget`` in
    the ad account's minor currency unit (paise, cents); ``posters``: creative asset id
    per ad set name, or per ``"<ad set name>/<variant number>"`` (wins)."""
    brief = await run_in_threadpool(_brief, engine, organization_id, recommendation_id)
    rows = [r for r in await run_in_threadpool(stored, engine, organization_id)
            if r.id == connection_id and r.account_kind == "meta_ad_account"]  # fmt: skip
    if not rows:
        raise PublishError(f"no Meta ad account connection {connection_id} for this company")
    cfg = await run_in_threadpool(ads_settings, engine, connection_id)
    check(cfg, daily_budget, brief)
    exp = brief.get("experiment")
    wanted = {s["name"]: [poster_for(posters, s["name"], n)
                          for n in range(1, len(s["variants"]) + 1)] for s in brief["ad_sets"]}
    missing = [f"{s}/{n}" for s, ids in wanted.items() for n, i in enumerate(ids, 1) if not i]
    if missing:
        raise PublishError(f"no poster for {', '.join(missing)}: give `posters`")
    chosen = {k: [i for i in ids if i] for k, ids in wanted.items()}  # none missing
    assets = await run_in_threadpool(creatives.owned, engine, organization_id,
                                     {i for ids in chosen.values() for i in ids})
    if unknown := sorted({i for ids in chosen.values() for i in ids} - set(assets)):
        raise PublishError(f"no poster {unknown} for this company")
    raw = make_rawstore(settings.rawstore)
    objective, per_set = plan(cfg)
    row, t0 = rows[0], time.monotonic()
    base = f"https://graph.facebook.com/{settings.integrations.graph_version}"
    async with httpx.AsyncClient(timeout=settings.integrations.timeout, transport=transport,
                                 trust_env=False) as client:  # fmt: skip
        token = await token_for(engine, settings.integrations, row, client)
        if token is None:
            raise PublishError("reconnect the Meta account")
        meta = Meta(client, base, token, engine, organization_id, connection_id,
                    "api:publish", recommendation_id)  # fmt: skip
        granted = await meta.call("GET", "me/permissions", "permissions")
        if not any(p.get("permission") == "ads_management" and p.get("status") == "granted"
                   for p in granted.get("data") or []):  # fmt: skip
            raise PublishError("the connection was not granted ads_management: add it to the "
                               "token and reconnect")  # fmt: skip
        act, name = row.account_id, f"GTM · {brief['angle']['text']}"[:200]
        who, invalid_named = await _who(meta, cfg, act, brief["ad_sets"], per_set,
                                        (exp or {}).get("locales"))  # fmt: skip
        out: dict[str, Any] = {"status": PAUSED, "ad_account": act,
                               "connection_id": connection_id, "objective": objective,
                               "lead_mode": cfg.lead_mode, "daily_budget": daily_budget,
                               "invalid_interests": invalid_named,
                               "ad_sets": [], "ads": []}  # fmt: skip
        if exp:
            out["experiment"] = {**exp, "switched": None}
        try:
            form = None
            if cfg.lead_mode == "instant_form":
                form = out["lead_form_id"] = await _form(meta, cfg, brief)
            camp = await meta.call("POST", f"{act}/campaigns", "campaign", {
                "name": name, "objective": objective, "status": PAUSED,
                "special_ad_categories": json.dumps(list(cfg.special_ad_categories)),
                **({"spend_cap": str(exp.get("meta_spend_cap") or exp["spend_cap"]),
                    "is_adset_budget_sharing_enabled": "false"} if exp else
                   {"daily_budget": str(daily_budget),
                    "bid_strategy": "LOWEST_COST_WITHOUT_CAP"})})  # fmt: skip
            out["campaign_id"] = camp["id"]
            link, hashes = brief["landing_page"], {}
            for s in brief["ad_sets"]:
                spec, info = who[s["name"]]
                own = {k: s[k] for k in ("stage", "daily_budget", "start_time", "end_time")
                       if exp and s.get(k) is not None}  # fmt: skip
                adset = await meta.call("POST", f"{act}/adsets", "ad set", {
                    "name": s["name"][:200], "campaign_id": camp["id"], "status": PAUSED,
                    "billing_event": "IMPRESSIONS", "targeting": json.dumps(spec),
                    **({"bid_strategy": "LOWEST_COST_WITHOUT_CAP"} if exp else {}),
                    **{k: str(v) for k, v in own.items() if k != "stage"},
                    **per_set})  # fmt: skip
                out["ad_sets"].append({"name": s["name"], "id": adset["id"],
                                       "targeting": spec, **info, **own})
                for n, v in enumerate(s["variants"], 1):
                    asset = assets[chosen[s["name"]][n - 1]]
                    if asset.id not in hashes:
                        hashes[asset.id] = await creatives.meta_hash(engine, raw, meta, act,
                                                                     asset)  # fmt: skip
                    image = hashes[asset.id]
                    cta: dict[str, Any] = {"type": v["cta"], "value": {"link": link}}
                    if form:
                        cta = {"type": v["cta"] if v["cta"] in FORM_CTAS else "LEARN_MORE",
                               "value": {"lead_gen_form_id": form}}
                    data = {"link": link, "name": v["headline"], "message": v["primary_text"],
                            "image_hash": image, "call_to_action": cta}
                    if v.get("description"):
                        data["description"] = v["description"]
                    creative = await meta.call("POST", f"{act}/adcreatives", "ad creative", {
                        "name": f"{s['name']} · {n}"[:200],
                        "object_story_spec": json.dumps({"page_id": cfg.page_id,
                                                         "link_data": data})})  # fmt: skip
                    ad = await meta.call("POST", f"{act}/ads", "ad", {
                        "name": f"{s['name']} · {n}"[:200], "adset_id": adset["id"],
                        "creative": json.dumps({"creative_id": creative["id"]}),
                        "status": PAUSED})  # fmt: skip
                    out["ads"].append({"ad_set": s["name"], "variant": n, "id": ad["id"],
                                       "creative_id": creative["id"], "poster": asset.id})
        except PublishError as exc:
            out.update(status="partial", error=str(exc))
        out["timings"] = {"steps": meta.steps,
                          "total_ms": round((time.monotonic() - t0) * 1000)}  # fmt: skip
        out["published_at"] = datetime.now(UTC).isoformat()
    if out.get("campaign_id"):
        await run_in_threadpool(_save, engine, recommendation_id, out)
    if out["status"] == "partial":
        raise PublishError(f"{out['error']} (created so far, all paused: {out})")
    return out
