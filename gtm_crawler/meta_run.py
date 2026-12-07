"""Running a client's Meta ads through Coirei's Business partner access.

The client adds Coirei as a partner on its ad account and Page; Coirei's System User
token (no expiry, never a client password) is pasted once per ad account
(``connect_token``). From there, per connection:

* ``/meta-assets``: the Pages and Pixels the token can use on that ad account.
* ``/ads-settings``: how ads run (meta_publish's module): lead mode, Page, Pixel,
  Instant Form, where, ages, detailed targeting, special ad categories, daily cap, kill
  switch; ``/targeting-search``: Meta's interests, behaviours, job titles, ... to pick.
* ``/creatives``: the company's posters (creatives.py).
* publish (paused, meta_publish) -> ``activate`` (a person's click; within the cap) ->
  ``kill`` (pauses every campaign we published on the account, blocks publish and
  activate until the switch is turned off in the settings).
* ``/leads``: Instant Form leads, read from Meta then kept encrypted (personal data),
  as JSON or CSV; forgotten after ``LEAD_RETENTION_DAYS`` (``prune``).
* ``/brief``: a person edits the brief's ads before it is published (the model's kept).
* ``/meta-status``: the published campaign live from Meta: review problems, learning,
  spend, leads, cost per lead.
* ``/autopilot``: the latest brief to running ads now (meta_autopilot.py); ``/compare``:
  our campaigns vs the rest of the account.
* ``/optimize``: the optimizer (meta_apply.py) now, or a dry run; it also runs after
  each reasoning job on accounts with ``auto_apply``.

Every write to Meta is audited (meta_api, ``meta_write``).
"""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Annotated, Any, Literal

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response, status
from fastapi.encoders import jsonable_encoder
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Engine, delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from starlette.concurrency import run_in_threadpool

from . import creatives
from .adcopy import MAX_INTERESTS, MAX_SETS, MAX_VARIANTS, META_CTAS, META_LIMITS, PLACEHOLDER
from .config import Settings
from .connect import seal, store, stored, token_for, unseal
from .db.models import MetaAdsSettings, MetaLead, Recommendation
from .meta_ads import KIND, MetaError, _all
from .meta_api import Meta, PublishError
from .meta_apply import apply_company
from .meta_publish import _save, ads_settings, publish
from .rawstore import make_rawstore

NEEDED = frozenset({"ads_management", "ads_read"})
# What Instant Forms need on top (create the form, read the leads).
FOR_LEADS = frozenset({"leads_retrieval", "pages_manage_ads", "pages_read_engagement",
                       "pages_manage_metadata", "pages_show_list"})  # fmt: skip
MAX_POSTER_BYTES = 30_000_000  # Meta's image limit
LEAD_FIELDS = "id,created_time,field_data,ad_id,adset_id,campaign_id,form_id"
LEAD_RETENTION_DAYS = 90


def _base(settings: Settings) -> str:
    return f"https://graph.facebook.com/{settings.integrations.graph_version}"


def _client(settings: Settings, transport: httpx.AsyncBaseTransport | None
            ) -> httpx.AsyncClient:  # fmt: skip
    return httpx.AsyncClient(timeout=settings.integrations.timeout, transport=transport,
                             trust_env=False)  # fmt: skip


# -- connect with a System User token ------------------------------------------------


async def connect_token(engine: Engine, settings: Settings, organization_id: int, token: str,
                        ad_account_id: str, transport: httpx.AsyncBaseTransport | None = None
                        ) -> dict[str, Any]:  # fmt: skip
    """Check the token at Meta (``ads_management`` and ``ads_read``, the ad account
    readable) and keep it, encrypted, as the company's ad account connection."""
    act = ad_account_id if ad_account_id.startswith("act_") else f"act_{ad_account_id}"
    async with _client(settings, transport) as client:
        meta = Meta(client, _base(settings), token)
        perms = await meta.call("GET", "me/permissions", "permissions")
        granted = {p.get("permission") for p in perms.get("data") or []
                   if p.get("status") == "granted"}  # fmt: skip
        if missing := sorted(NEEDED - granted):
            raise PublishError(f"the token lacks {', '.join(missing)}")
        acct = await meta.call("GET", act, "ad account",
                               params={"fields": "name,account_status,currency"})  # fmt: skip
    (cid,) = await run_in_threadpool(store, engine, settings.integrations, organization_id,
                                     "meta", [{
        "account_kind": KIND, "account_id": act, "account_name": acct.get("name") or act,
        "token": token, "refresh": None, "expires_at": None,
        "scopes": sorted(p for p in granted if p)}])  # fmt: skip
    return {"connection_id": cid, "ad_account": act, "name": acct.get("name"),
            "currency": acct.get("currency"), "account_status": acct.get("account_status"),
            "missing_for_instant_forms": sorted(FOR_LEADS - granted)}  # fmt: skip


# -- settings ----------------------------------------------------------------------------


class Location(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    radius_km: float = Field(ge=1, le=80)


class ThankYou(BaseModel):
    """The words of an Instant Form's last screen, whose button opens the landing page."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=60)
    body: str = Field(min_length=1, max_length=160)
    button_text: str = Field(min_length=1, max_length=30)


class LeadForm(BaseModel):
    """An Instant Form. ``questions``: Meta's question objects (default full name and
    phone), e.g. ``{"type": "CUSTOM", "key": "course", "label": "Which course?",
    "options": [{"key": "ds", "value": "Data science"}]}``."""

    model_config = ConfigDict(extra="forbid")

    privacy_url: str = Field(pattern=r"^https?://", max_length=500)
    privacy_text: str | None = Field(default=None, max_length=70)
    name: str | None = Field(default=None, max_length=100)
    follow_up_url: str | None = Field(default=None, pattern=r"^https?://", max_length=500)
    locale: str | None = Field(default=None, max_length=10)
    questions: list[dict[str, Any]] | None = Field(default=None, max_length=15)
    thank_you: ThankYou | None = None


EVENTS = Literal["LEAD", "PURCHASE", "COMPLETE_REGISTRATION", "CONTACT", "SUBMIT_APPLICATION",
                 "SCHEDULE", "START_TRIAL", "SUBSCRIBE"]  # fmt: skip
CATEGORIES = Literal["HOUSING", "EMPLOYMENT", "FINANCIAL_PRODUCTS_SERVICES",
                     "ISSUES_ELECTIONS_POLITICS", "ONLINE_GAMBLING_AND_GAMING"]  # fmt: skip


# Meta's detailed-targeting kinds a person may pick (targeting-search). Sensitive ones
# (religion, politics, health) Meta removed; they are not offered.
TARGET_TYPES = Literal["interests", "behaviors", "life_events", "industries", "income",
                       "family_statuses", "education_statuses", "education_schools",
                       "education_majors", "work_employers", "work_positions",
                       "relationship_statuses"]  # fmt: skip


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^\d{1,25}$")
    name: str | None = Field(default=None, max_length=200)
    type: TARGET_TYPES


class DetailedTargeting(BaseModel):
    """``include``: every ad set must match one of these; ``exclude``: none of these."""

    model_config = ConfigDict(extra="forbid")

    include: list[Target] = Field(default=[], max_length=50)
    exclude: list[Target] = Field(default=[], max_length=50)


class AdsSettingsIn(BaseModel):
    """Only the fields sent change. Money in the ad account's minor unit (paise)."""

    model_config = ConfigDict(extra="forbid")

    page_id: str | None = Field(default=None, max_length=40)
    pixel_id: str | None = Field(default=None, max_length=40)
    custom_event_type: EVENTS | None = None
    lead_mode: Literal["traffic", "pixel", "instant_form"] | None = None
    lead_form: LeadForm | None = None
    countries: list[Annotated[str, Field(pattern=r"^[A-Za-z]{2}$")]] | None = None
    custom_locations: list[Location] | None = Field(default=None, max_length=20)
    age_min: int | None = Field(default=None, ge=13, le=65)
    age_max: int | None = Field(default=None, ge=13, le=65)
    special_ad_categories: list[CATEGORIES] | None = None
    detailed_targeting: DetailedTargeting | None = None
    daily_cap: int | None = Field(default=None, ge=0)
    budget_step_pct: int | None = Field(default=None, ge=1, le=100)
    min_spend_to_pause: int | None = Field(default=None, ge=0)
    target_cpa: int | None = Field(default=None, ge=0)
    max_writes_per_day: int | None = Field(default=None, ge=0, le=200)
    auto_apply: bool | None = None
    kill: bool | None = None
    autopilot: bool | None = None
    poster_dir: str | None = Field(default=None, min_length=1, max_length=500)
    monthly_budget: int | None = Field(default=None, ge=0)


SETTINGS_COLUMNS = ("page_id", "pixel_id", "custom_event_type", "lead_mode", "lead_form",
                    "countries", "custom_locations", "age_min", "age_max",
                    "special_ad_categories", "detailed_targeting", "daily_cap", "budget_step_pct",
                    "min_spend_to_pause", "target_cpa", "max_writes_per_day", "auto_apply",
                    "kill", "autopilot", "poster_dir", "monthly_budget", "updated_at")  # fmt: skip


def shown(cfg: Any) -> dict[str, Any] | None:
    return None if cfg is None else {k: getattr(cfg, k) for k in SETTINGS_COLUMNS}


def save_settings(engine: Engine, organization_id: int, connection_id: int,
                  values: dict[str, Any]) -> dict[str, Any]:  # fmt: skip
    values = {**values, "updated_at": datetime.now(UTC)}
    if "countries" in values:
        values["countries"] = [c.upper() for c in values["countries"]]
    stmt = pg_insert(MetaAdsSettings).values(connection_id=connection_id,
                                             organization_id=organization_id, **values)
    with engine.begin() as c:
        c.execute(stmt.on_conflict_do_update(index_elements=["connection_id"], set_=values))
    cfg = ads_settings(engine, connection_id)
    return shown(cfg) or {}


async def assets(settings: Settings, client: httpx.AsyncClient, token: str,
                 act: str) -> dict[str, Any]:  # fmt: skip
    base = _base(settings)
    pages = await _all(client, f"{base}/{act}/promote_pages", token, {"fields": "id,name"})
    pixels = await _all(client, f"{base}/{act}/adspixels", token, {"fields": "id,name"})
    return {"pages": [{"id": str(p["id"]), "name": p.get("name")} for p in pages],
            "pixels": [{"id": str(p["id"]), "name": p.get("name")} for p in pixels]}


# -- activate and kill -------------------------------------------------------------------


def _published(engine: Engine, organization_id: int) -> list[tuple[int, dict[str, Any]]]:
    r = Recommendation
    with engine.connect() as c:
        rows = c.execute(select(r.id, r.payload).where(
            r.organization_id == organization_id, r.workflow == "campaign")).all()
    return [(i, p["published"]) for i, p in rows if (p or {}).get("published")]


async def _set_status(meta: Meta, ids: list[str], to: str, before: str) -> None:
    for oid in ids:
        await meta.call("POST", oid, f"{to.lower()} {oid}", {"status": to},
                        before={"status": before})  # fmt: skip


async def activate(engine: Engine, settings: Settings, organization_id: int,
                   recommendation_id: int, transport: httpx.AsyncBaseTransport | None = None
                   ) -> dict[str, Any]:  # fmt: skip
    """Turn a published (paused) brief on: its ads, ad sets, then the campaign."""
    pub = dict(await run_in_threadpool(_published, engine, organization_id)).get(
        recommendation_id)
    if not pub or pub.get("status") != "PAUSED" or not pub.get("campaign_id"):
        raise PublishError("only a fully published, paused brief is activated")
    cid = int(pub["connection_id"])
    cfg = await run_in_threadpool(ads_settings, engine, cid)
    if cfg is None or cfg.kill:
        raise PublishError("the kill switch is on for this ad account")
    if not 0 < int(pub["daily_budget"]) <= cfg.daily_cap:
        raise PublishError(f"the budget {pub['daily_budget']} is over the daily cap "
                           f"{cfg.daily_cap}")  # fmt: skip
    rows = [r for r in await run_in_threadpool(stored, engine, organization_id)
            if r.id == cid and r.account_kind == KIND]  # fmt: skip
    if not rows:
        raise PublishError("the ad account connection is gone")
    async with _client(settings, transport) as client:
        token = await token_for(engine, settings.integrations, rows[0], client)
        if token is None:
            raise PublishError("reconnect the Meta account")
        meta = Meta(client, _base(settings), token, engine, organization_id, cid,
                    "api:activate", recommendation_id)  # fmt: skip
        try:
            await _set_status(meta, [a["id"] for a in pub["ads"]], "ACTIVE", "PAUSED")
            await _set_status(meta, [s["id"] for s in pub["ad_sets"]], "ACTIVE", "PAUSED")
            await _set_status(meta, [pub["campaign_id"]], "ACTIVE", "PAUSED")
        except PublishError as exc:
            raise PublishError(f"{exc}; the campaign stays paused (ads or ad sets turned on "
                               "before it do not deliver)") from exc  # fmt: skip
    pub = {**pub, "status": "ACTIVE", "activated_at": datetime.now(UTC).isoformat()}
    await run_in_threadpool(_save, engine, recommendation_id, pub)
    return pub


async def kill(engine: Engine, settings: Settings, organization_id: int, connection_id: int,
               transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    """Kill switch on, then pause every campaign we published on the account."""
    await run_in_threadpool(save_settings, engine, organization_id, connection_id,
                            {"kill": True})  # fmt: skip
    rows = [r for r in await run_in_threadpool(stored, engine, organization_id)
            if r.id == connection_id and r.account_kind == KIND]  # fmt: skip
    out: dict[str, Any] = {"kill": True, "paused": [], "failed": []}
    mine = [(i, p) for i, p in await run_in_threadpool(_published, engine, organization_id)
            if p.get("connection_id") == connection_id and p.get("campaign_id")]  # fmt: skip
    if not rows or not mine:
        return out
    async with _client(settings, transport) as client:
        token = await token_for(engine, settings.integrations, rows[0], client)
        if token is None:
            out["failed"] = [{"campaign_id": p["campaign_id"], "error": "reconnect the account"}
                             for _, p in mine]  # fmt: skip
            return out
        meta = Meta(client, _base(settings), token, engine, organization_id, connection_id,
                    "api:kill")  # fmt: skip
        for rec, pub in mine:
            meta.who["recommendation_id"] = rec
            try:
                await _set_status(meta, [pub["campaign_id"]], "PAUSED", pub.get("status", ""))
            except PublishError as exc:
                out["failed"].append({"campaign_id": pub["campaign_id"], "error": str(exc)})
                continue
            out["paused"].append(pub["campaign_id"])
            await run_in_threadpool(_save, engine, rec, {**pub, "status": "PAUSED",
                                                         "killed_at": datetime.now(UTC)
                                                         .isoformat()})  # fmt: skip
    return out


# -- leads -------------------------------------------------------------------------------


def _keep_leads(engine: Engine, settings: Settings, organization_id: int, connection_id: int,
                leads: list[dict[str, Any]]) -> int:  # fmt: skip
    if not leads:
        return 0
    rows = [{"organization_id": organization_id, "connection_id": connection_id,
             "form_id": str(x["form_id"]), "lead_id": str(x["id"]),
             "ad_id": x.get("ad_id"), "adset_id": x.get("adset_id"),
             "campaign_id": x.get("campaign_id"),
             "created_time": datetime.fromisoformat(str(x["created_time"]).replace(
                 "+0000", "+00:00")),
             "fields_enc": seal(settings.integrations, json.dumps(x.get("field_data") or []))}
            for x in leads]  # fmt: skip
    with engine.begin() as c:
        got = c.execute(pg_insert(MetaLead).values(rows).on_conflict_do_nothing(
            index_elements=["lead_id"]).returning(MetaLead.id)).all()
    return len(got)


def stored_leads(engine: Engine, settings: Settings, organization_id: int,
                 connection_id: int) -> list[dict[str, Any]]:  # fmt: skip
    m = MetaLead
    with engine.connect() as c:
        rows = c.execute(select(m).where(m.organization_id == organization_id,
                                         m.connection_id == connection_id)
                         .order_by(m.created_time.desc())).all()  # fmt: skip
    out = []
    for r in rows:
        fields = json.loads(unseal(settings.integrations, r.fields_enc))
        out.append({"lead_id": r.lead_id, "created_time": r.created_time, "form_id": r.form_id,
                    "ad_id": r.ad_id, "adset_id": r.adset_id, "campaign_id": r.campaign_id,
                    "fields": {str(f.get("name")): ", ".join(map(str, f.get("values") or []))
                               for f in fields if isinstance(f, dict)}})  # fmt: skip
    return out


def prune_leads(engine: Engine, days: int = LEAD_RETENTION_DAYS) -> int:
    """Forget leads older than ``days`` (personal data; the company exports what it keeps)."""
    with engine.begin() as c:
        return c.execute(delete(MetaLead).where(
            MetaLead.created_time < datetime.now(UTC) - timedelta(days=days))).rowcount


async def pull_leads(engine: Engine, settings: Settings, organization_id: int,
                     connection_id: int, transport: httpx.AsyncBaseTransport | None = None
                     ) -> dict[str, Any]:  # fmt: skip
    """Read the leads of every Instant Form we published on the account and keep the new
    ones. ``new``: how many; ``notes``: what failed."""
    forms = [p["lead_form_id"] for _, p in await run_in_threadpool(
        _published, engine, organization_id)
        if p.get("connection_id") == connection_id and p.get("lead_form_id")]  # fmt: skip
    cfg = await run_in_threadpool(ads_settings, engine, connection_id)
    rows = [r for r in await run_in_threadpool(stored, engine, organization_id)
            if r.id == connection_id and r.account_kind == KIND]  # fmt: skip
    out: dict[str, Any] = {"forms": forms, "new": 0, "notes": []}
    if not forms or not rows or cfg is None or not cfg.page_id:
        return out
    async with _client(settings, transport) as client:
        token = await token_for(engine, settings.integrations, rows[0], client)
        if token is None:
            out["notes"].append("reconnect the Meta account")
            return out
        try:
            page = await Meta(client, _base(settings), token).call(
                "GET", cfg.page_id, "Page token", params={"fields": "access_token"})
            for form in forms:
                leads = await _all(client, f"{_base(settings)}/{form}/leads",
                                   page["access_token"], {"fields": LEAD_FIELDS,
                                                          "limit": "100"})  # fmt: skip
                for x in leads:
                    x.setdefault("form_id", form)
                out["new"] += await run_in_threadpool(_keep_leads, engine, settings,
                                                      organization_id, connection_id, leads)
        except (PublishError, MetaError, httpx.HTTPError, ValueError, KeyError) as exc:
            out["notes"].append(str(exc))
    return out


def leads_csv(leads: list[dict[str, Any]]) -> str:
    """The leads as CSV: when, campaign, ad, then every form field any lead has."""
    fields = list(dict.fromkeys(k for x in leads for k in x["fields"]))
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["created_time", "campaign_id", "ad_id", *fields])
    for x in leads:
        w.writerow([x["created_time"].isoformat(), x["campaign_id"] or "", x["ad_id"] or "",
                    *(x["fields"].get(f, "") for f in fields)])  # fmt: skip
    return buf.getvalue()


# -- editing a brief before it is published --------------------------------------------


class AdIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    headline: str = Field(min_length=1, max_length=META_LIMITS["headline"])
    primary_text: str = Field(min_length=1, max_length=META_LIMITS["primary_text"])
    description: str = Field(default="", max_length=META_LIMITS["description"])
    cta: str


class AdSetIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=200)
    variants: list[AdIn] = Field(min_length=1, max_length=MAX_VARIANTS)
    # Meta interest keywords for the set; left out: the brief's for a set of that name.
    interests: list[Annotated[str, Field(min_length=1, max_length=60)]] | None = Field(
        default=None, max_length=MAX_INTERESTS)
    # An experiment's set (meta_experiment): its own Meta ``geo_locations``, stage, budget
    # (minor unit) and schedule.
    geo: dict[str, Any] | None = None
    stage: Literal[1, 2] | None = None
    daily_budget: int | None = Field(default=None, gt=0)
    start_time: AwareDatetime | None = None  # with its offset: Meta reads a bare time
    end_time: AwareDatetime | None = None  # in the account's zone


class ExperimentIn(BaseModel):
    """A two-stage experiment (meta_experiment): the campaign's spend cap (minor unit),
    Meta locale ids, and the form field whose ``outside`` answer is not a real sign-up."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    spend_cap: int = Field(gt=0)
    locales: list[int] = Field(default_factory=list)
    area_field: str = Field(min_length=1, max_length=100)
    outside: str = Field(min_length=1, max_length=100)
    # Meta's own spend cap when its minimum is above ours (₹5,000 for INR): ``spend_cap``
    # is then kept by meta_experiment, which pauses stage 2 there.
    meta_spend_cap: int | None = Field(default=None, gt=0)


EXPERIMENT_SET = ("geo", "stage", "daily_budget", "start_time", "end_time")
MAX_EXPERIMENT_SETS = 6  # one per poster, then one per location


class BriefEdit(BaseModel):
    """The ad sets as they should be published (replacing the brief's), and optionally
    the landing page. The brief as the model wrote it is kept (``brief_original``)."""

    model_config = ConfigDict(extra="forbid")

    edited_by: str = Field(min_length=1, max_length=200)
    ad_sets: list[AdSetIn] = Field(min_length=1, max_length=MAX_EXPERIMENT_SETS)
    landing_page: str | None = Field(default=None, pattern=r"^https?://", max_length=2048)
    experiment: ExperimentIn | None = None

    @model_validator(mode="after")
    def _sets(self) -> BriefEdit:
        if not self.experiment and len(self.ad_sets) > MAX_SETS:
            raise ValueError(f"at most {MAX_SETS} ad sets (an experiment may have "
                             f"{MAX_EXPERIMENT_SETS})")  # fmt: skip
        return self


def edit_brief(engine: Engine, organization_id: int, recommendation_id: int,
               edit: BriefEdit) -> dict[str, Any]:  # fmt: skip
    for s in edit.ad_sets:
        for v in s.variants:
            if v.cta.upper() not in META_CTAS:
                raise PublishError(f"cta {v.cta} is not one of {sorted(META_CTAS)}")
            if PLACEHOLDER.search(" ".join((v.headline, v.primary_text, v.description))):
                raise PublishError(f"a placeholder is left in {s.name}: {v.headline}")
    if len({s.name for s in edit.ad_sets}) != len(edit.ad_sets):
        raise PublishError("ad set names must differ (posters are given by name)")
    r = Recommendation
    with engine.begin() as c:
        row = c.execute(select(r.workflow, r.status, r.payload).where(
            r.id == recommendation_id, r.organization_id == organization_id)
            .with_for_update()).one_or_none()  # fmt: skip
        if row is None or row.workflow != "campaign" or not (row.payload or {}).get("brief"):
            raise PublishError(f"no campaign brief {recommendation_id}")
        if row.payload.get("published"):
            raise PublishError("this brief was already published: change the ads in Meta")
        if row.status not in ("proposed", "accepted"):
            raise PublishError(f"the brief is {row.status}")
        brief = dict(row.payload["brief"])
        old = {(s["name"], n): v for s in brief["ad_sets"]
               for n, v in enumerate(s["variants"], 1)}  # fmt: skip
        was = {x["name"]: x for x in brief["ad_sets"]}
        sets = [{"name": s.name, "angle": was.get(s.name, {}).get("angle", ""),
                 "audience_note": "",
                 "interests": s.interests if s.interests is not None else
                 was.get(s.name, {}).get("interests", []),
                 "variants": [{**old.get((s.name, n), {"facts": []}), **v.model_dump(),
                               "cta": v.cta.upper(), "edited_by": edit.edited_by}
                              for n, v in enumerate(s.variants, 1)],
                 **{k: v for k, v in s.model_dump(mode="json", include=set(EXPERIMENT_SET))
                    .items() if v is not None}}
                for s in edit.ad_sets]  # fmt: skip
        new = {**brief, "ad_sets": sets,
               "test_first": brief.get("test_first") if brief.get("test_first") in
               {s.name for s in edit.ad_sets} else edit.ad_sets[0].name,
               "edited_by": edit.edited_by,
               "edited_at": datetime.now(UTC).isoformat()}  # fmt: skip
        if edit.landing_page:
            new["landing_page"] = edit.landing_page
        if edit.experiment:
            new["experiment"] = edit.experiment.model_dump()
        payload = {**row.payload, "brief": new}
        payload.setdefault("brief_original", brief)
        c.execute(update(r).where(r.id == recommendation_id).values(payload=payload))
    return new


# -- how a published campaign is doing ----------------------------------------------------

LEAD_ACTIONS = ("lead", "onsite_conversion.lead_grouped")
INSIGHTS = "spend,impressions,reach,clicks,inline_link_clicks,ctr,cpm,actions"
TROUBLE = {"DISAPPROVED", "WITH_ISSUES", "ADSET_PAUSED", "CAMPAIGN_PAUSED", "PENDING_BILLING_INFO"}


def _number(x: Any) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


async def campaign_status(engine: Engine, settings: Settings, organization_id: int,
                          recommendation_id: int, date_preset: str = "maximum",
                          transport: httpx.AsyncBaseTransport | None = None
                          ) -> dict[str, Any]:  # fmt: skip
    """Read live from Meta: the campaign's state, each ad set's learning stage, each ad's
    delivery and review (Meta's feedback when rejected) and the results so far."""
    pub = dict(await run_in_threadpool(_published, engine, organization_id)).get(
        recommendation_id)
    if not pub or not pub.get("campaign_id"):
        raise PublishError("this brief was not published")
    cid, camp = int(pub["connection_id"]), str(pub["campaign_id"])
    rows = [r for r in await run_in_threadpool(stored, engine, organization_id)
            if r.id == cid and r.account_kind == KIND]  # fmt: skip
    if not rows:
        raise PublishError("the ad account connection is gone")
    base = _base(settings)
    async with _client(settings, transport) as client:
        token = await token_for(engine, settings.integrations, rows[0], client)
        if token is None:
            raise PublishError("reconnect the Meta account")
        try:
            c = await Meta(client, base, token).call(
                "GET", camp, "campaign",
                params={"fields": "name,status,effective_status,daily_budget"})  # fmt: skip
            sets = await _all(client, f"{base}/{camp}/adsets", token, {
                "fields": "id,name,effective_status,learning_stage_info"})
            ads = await _all(client, f"{base}/{camp}/ads", token, {
                "fields": "id,name,effective_status,ad_review_feedback"})
            ins = await _all(client, f"{base}/{camp}/insights", token, {
                "fields": INSIGHTS, "date_preset": date_preset})  # fmt: skip
        except (MetaError, httpx.HTTPError, ValueError) as exc:
            raise PublishError(f"Meta: {exc}") from exc
    total = ins[0] if ins else {}
    spend = _number(total.get("spend"))
    leads = sum(_number(a.get("value")) for a in total.get("actions") or []
                if a.get("action_type") == LEAD_ACTIONS[0]) or \
        sum(_number(a.get("value")) for a in total.get("actions") or []
            if a.get("action_type") == LEAD_ACTIONS[1])  # fmt: skip
    out_ads = [{"id": a["id"], "name": a.get("name"), "status": a.get("effective_status"),
                "review_feedback": a.get("ad_review_feedback")} for a in ads]  # fmt: skip
    return {
        "campaign": {"id": camp, "name": c.get("name"), "status": c.get("effective_status"),
                     "daily_budget": c.get("daily_budget")},
        "ad_sets": [{"id": s["id"], "name": s.get("name"), "status": s.get("effective_status"),
                     "learning": (s.get("learning_stage_info") or {}).get("status")}
                    for s in sets],
        "ads": out_ads,
        "problems": [a for a in out_ads if a["status"] in TROUBLE or a["review_feedback"]],
        "results": {"period": date_preset, "spend": spend,
                    "impressions": int(_number(total.get("impressions"))),
                    "reach": int(_number(total.get("reach"))),
                    "link_clicks": int(_number(total.get("inline_link_clicks"))),
                    "ctr": _number(total.get("ctr")), "cpm": _number(total.get("cpm")),
                    "leads": int(leads),
                    "cost_per_lead": round(spend / leads, 2) if leads else None},
        "lead_mode": pub.get("lead_mode"), "published": pub.get("status"),
    }  # fmt: skip


# -- routes ------------------------------------------------------------------------------


class TokenIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=20, max_length=1000)
    ad_account_id: str = Field(pattern=r"^(act_)?\d{1,30}$")


class PublishIn(BaseModel):
    """The Meta ad account connection, the campaign's daily budget (minor currency unit,
    within the settings' cap) and the poster (creative asset id) per ad set name or per
    ``"<ad set name>/<variant number>"``. Page, objective and targeting come from the
    connection's ads settings."""

    model_config = ConfigDict(extra="forbid")

    connection_id: int
    daily_budget: int = Field(gt=0)
    posters: dict[str, int] = Field(min_length=1)


def add_meta_run_routes(app: FastAPI, settings: Settings, engine: Engine, guarded: list[Any],
                        company: Any, transport: httpx.AsyncBaseTransport | None = None
                        ) -> None:  # fmt: skip
    tags: list[str | Enum] = ["Meta ads"]
    refused: dict[int | str, dict[str, Any]] = {
        409: {"description": "Not allowed now, or Meta refused (the detail says)."}}
    conn_path = "/v1/companies/{company_id}/integrations/{connection_id}"
    raw = make_rawstore(settings.rawstore)

    def account(company_id: int, connection_id: int) -> Any:
        company(company_id)
        rows = [r for r in stored(engine, company_id)
                if r.id == connection_id and r.account_kind == KIND]  # fmt: skip
        if not rows:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                f"no Meta ad account connection {connection_id}")  # fmt: skip
        return rows[0]

    def conflict(exc: Exception | str) -> HTTPException:
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))

    @app.post("/v1/companies/{company_id}/integrations/meta/token", dependencies=guarded,
              tags=tags, summary="Connect a client's ad account with Coirei's System User token",
              status_code=status.HTTP_201_CREATED,
              responses={**refused, 503: {"description": "No encryption key configured."}})
    async def post_token(company_id: int, body: TokenIn) -> dict[str, Any]:
        """For a client that added Coirei as a Business partner on its ad account and
        Page. The token is checked at Meta (`ads_management`, `ads_read`, the ad account
        readable), then kept encrypted; it is never returned.
        `missing_for_instant_forms`: what the token still needs for Instant Forms."""
        await run_in_threadpool(company, company_id)
        if not settings.integrations.encryption_key:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                                "set integrations.encryption_key first")  # fmt: skip
        try:
            return await connect_token(engine, settings, company_id, body.token,
                                       body.ad_account_id, transport)  # fmt: skip
        except PublishError as exc:
            raise conflict(exc) from exc

    @app.get(conn_path + "/meta-assets", dependencies=guarded, tags=tags, responses=refused,
             summary="The Pages and Pixels the ad account connection can use")
    async def get_assets(company_id: int, connection_id: int) -> dict[str, Any]:
        row = await run_in_threadpool(account, company_id, connection_id)
        async with _client(settings, transport) as client:
            token = await token_for(engine, settings.integrations, row, client)
            if token is None:
                raise conflict("reconnect the Meta account")
            try:
                return await assets(settings, client, token, row.account_id)
            except (MetaError, httpx.HTTPError, ValueError) as exc:
                raise conflict(f"Meta: {exc}") from exc

    @app.get(conn_path + "/targeting-search", dependencies=guarded, tags=tags,
             responses=refused, summary="Meta's detailed targeting matching a word")
    async def targeting_search(company_id: int, connection_id: int,
                               q: Annotated[str, Query(min_length=1, max_length=100)],
                               type: TARGET_TYPES | None = None) -> dict[str, Any]:  # noqa: A002
        """Interests, behaviours, job titles, ... to pick for `detailed_targeting` in
        `ads-settings`, each with its Meta id, type and audience size."""
        row = await run_in_threadpool(account, company_id, connection_id)
        async with _client(settings, transport) as client:
            token = await token_for(engine, settings.integrations, row, client)
            if token is None:
                raise conflict("reconnect the Meta account")
            params: dict[str, Any] = {"q": q, "limit": 25}
            if type:
                params["limit_type"] = type
            try:
                got = await Meta(client, _base(settings), token).call(
                    "GET", f"{row.account_id}/targetingsearch", "targeting search",
                    params=params)  # fmt: skip
            except PublishError as exc:
                raise conflict(exc) from exc
        keep = ("id", "name", "type", "path", "audience_size_lower_bound",
                "audience_size_upper_bound")  # fmt: skip
        items = []
        for x in got.get("data") or []:
            if isinstance(x, dict) and x.get("id"):
                item = {k: x[k] for k in keep if k in x} | {"id": str(x["id"])}
                if type and "type" not in item:  # Meta may leave out the type asked for
                    item["type"] = type
                items.append(item)
        return {"items": items}

    @app.get(conn_path + "/ads-settings", dependencies=guarded, tags=tags,
             summary="How ads run on this ad account")
    def get_settings(company_id: int, connection_id: int) -> dict[str, Any]:
        account(company_id, connection_id)
        return {"settings": shown(ads_settings(engine, connection_id))}

    @app.put(conn_path + "/ads-settings", dependencies=guarded, tags=tags, responses={
        **refused, 422: {"description": "Invalid values."}},
        summary="Change how ads run on this ad account (only the fields sent)")
    async def put_settings(company_id: int, connection_id: int,
                           body: AdsSettingsIn) -> dict[str, Any]:  # fmt: skip
        """A Page or Pixel given is checked against what the token can use on the ad
        account (`meta-assets`)."""
        row = await run_in_threadpool(account, company_id, connection_id)
        values = body.model_dump(exclude_unset=True, mode="json")
        if "detailed_targeting" in values:  # sent whole: both lists, even if empty
            values["detailed_targeting"] = (body.detailed_targeting or DetailedTargeting()
                                            ).model_dump(mode="json")  # fmt: skip
        if "lead_form" in values and values["lead_form"]:
            values["lead_form"] = {k: v for k, v in values["lead_form"].items()
                                   if v is not None}  # fmt: skip
        current = await run_in_threadpool(ads_settings, engine, connection_id)
        lo = values.get("age_min", getattr(current, "age_min", 18))
        hi = values.get("age_max", getattr(current, "age_max", 65))
        if lo > hi:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "age_min over age_max")
        special = values.get("special_ad_categories",
                             getattr(current, "special_ad_categories", None))
        targeting = values.get("detailed_targeting",
                               getattr(current, "detailed_targeting", None))
        if special and (targeting or {}).get("exclude"):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                "Meta allows no exclusions under a special ad category")
        if values.get("page_id") or values.get("pixel_id"):
            async with _client(settings, transport) as client:
                token = await token_for(engine, settings.integrations, row, client)
                if token is None:
                    raise conflict("reconnect the Meta account")
                try:
                    usable = await assets(settings, client, token, row.account_id)
                except (MetaError, httpx.HTTPError, ValueError) as exc:
                    raise conflict(f"Meta: {exc}") from exc
            for key, kind in (("page_id", "pages"), ("pixel_id", "pixels")):
                if values.get(key) and values[key] not in {a["id"] for a in usable[kind]}:
                    raise conflict(f"{key} {values[key]} is not one this ad account can use: "
                                   f"{usable[kind]}")  # fmt: skip
        return {"settings": await run_in_threadpool(save_settings, engine, company_id,
                                                    connection_id, values)}  # fmt: skip

    @app.post("/v1/companies/{company_id}/creatives", dependencies=guarded, tags=tags,
              summary="Add a poster (JPEG or PNG) for the company's ads",
              status_code=status.HTTP_201_CREATED,
              responses={413: {"description": "Over 30 MB."},
                         415: {"description": "Not a JPEG or PNG, or under 600 px."}})
    async def post_creative(company_id: int, request: Request,
                            filename: Annotated[str, Query(min_length=1, max_length=200)]
                            ) -> dict[str, Any]:  # fmt: skip
        """Send the image bytes as the body, its name in `filename`. `warning` when it is
        not a shape Meta shows uncropped."""
        await run_in_threadpool(company, company_id)
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_POSTER_BYTES:
                raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "over 30 MB")
        name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip() or "poster"
        try:
            return await run_in_threadpool(creatives.add, engine, raw, company_id, name,
                                           bytes(body))  # fmt: skip
        except creatives.CreativeError as exc:
            raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, str(exc)) from exc

    @app.get("/v1/companies/{company_id}/creatives", dependencies=guarded, tags=tags,
             summary="The company's posters")
    def get_creatives(company_id: int) -> dict[str, Any]:
        company(company_id)
        return {"creatives": creatives.listed(engine, company_id)}

    @app.post("/v1/companies/{company_id}/recommendations/{recommendation_id}/publish",
              dependencies=guarded, tags=tags, responses=refused,
              summary="Create an accepted campaign brief in Meta, paused")
    async def post_publish(company_id: int, recommendation_id: int, body: PublishIn) -> Any:
        """One campaign, an ad set per brief ad set, an ad per variant with its poster,
        all PAUSED, as the connection's ads settings say (see `ads-settings`). Returns
        the ids and how long each Meta call took."""
        await run_in_threadpool(company, company_id)
        try:
            return jsonable_encoder(await publish(
                engine, settings, company_id, recommendation_id, body.connection_id,
                body.daily_budget, body.posters, transport))  # fmt: skip
        except PublishError as exc:
            raise conflict(exc) from exc

    @app.post("/v1/companies/{company_id}/recommendations/{recommendation_id}/activate",
              dependencies=guarded, tags=tags, responses=refused,
              summary="Turn a published brief on (spends money)")
    async def post_activate(company_id: int, recommendation_id: int) -> Any:
        """Its ads, ad sets, then the campaign set ACTIVE, if the kill switch is off and
        its budget within the daily cap."""
        await run_in_threadpool(company, company_id)
        try:
            return await activate(engine, settings, company_id, recommendation_id, transport)
        except PublishError as exc:
            raise conflict(exc) from exc

    @app.post(conn_path + "/kill", dependencies=guarded, tags=tags,
              summary="Kill switch: pause every campaign we published on this ad account")
    async def post_kill(company_id: int, connection_id: int) -> dict[str, Any]:
        """Also blocks publish and activate until `kill` is set false in `ads-settings`.
        `failed`: campaigns Meta did not pause (pause them in Ads Manager)."""
        await run_in_threadpool(account, company_id, connection_id)
        return await kill(engine, settings, company_id, connection_id, transport)

    @app.get(conn_path + "/leads", dependencies=guarded, tags=tags,
             summary="Instant Form leads (personal data)")
    async def get_leads(company_id: int, connection_id: int, refresh: bool = True,
                        format: Literal["json", "csv"] = "json") -> Any:  # noqa: A002
        """With `refresh` (default), new leads are read from Meta first. Newest first;
        `fields`: each form answer by field name. `format=csv`: a CSV to download."""
        await run_in_threadpool(account, company_id, connection_id)
        pulled = await pull_leads(engine, settings, company_id, connection_id, transport) \
            if refresh else None  # fmt: skip
        leads = await run_in_threadpool(stored_leads, engine, settings, company_id,
                                        connection_id)  # fmt: skip
        if format == "csv":
            return Response(leads_csv(leads), media_type="text/csv", headers={
                "Content-Disposition": f'attachment; filename="leads-{company_id}.csv"'})
        return jsonable_encoder({"leads": leads, "pulled": pulled})

    @app.post(conn_path + "/optimize", dependencies=guarded, tags=tags,
              summary="Apply the latest ad actions now (or see what would be applied)")
    async def post_optimize(company_id: int, connection_id: int,
                            dry_run: bool = True) -> dict[str, Any]:  # fmt: skip
        """The optimizer (meta_apply) on this ad account, asked by a person: it runs even
        with `auto_apply` off, never with the kill switch on. `dry_run` (default): reads
        Meta and says what it would do, changing nothing."""
        await run_in_threadpool(account, company_id, connection_id)
        return await apply_company(engine, settings, company_id, connection_id, dry_run,
                                   by_person=True, transport=transport)  # fmt: skip

    @app.post("/v1/companies/{company_id}/autopilot", dependencies=guarded, tags=tags,
              summary="Run autopilot now: the latest brief to running ads")
    async def post_autopilot(company_id: int) -> dict[str, Any]:
        """What runs after every reasoning job (meta_autopilot), now: for each ad account
        with `autopilot` on, the latest brief checked, accepted, given posters from
        `poster_dir`, published and turned on. Spends money."""
        from .meta_autopilot import run_company  # it imports this module

        await run_in_threadpool(company, company_id)
        return {"accounts": await run_company(engine, settings, company_id, transport)}

    @app.get(conn_path + "/compare", dependencies=guarded, tags=tags,
             summary="Our ads vs the ads not made by us, on this ad account")
    async def get_compare(company_id: int, connection_id: int,
                          days: Annotated[int, Query(ge=1, le=400)] = 90
                          ) -> dict[str, Any]:  # fmt: skip
        """From the synced results (`meta_ads` sync): the campaigns we published
        (`ours`) and every other (`theirs`), since `days` ago."""
        from .meta_autopilot import compare

        await run_in_threadpool(account, company_id, connection_id)
        since = (datetime.now(UTC) - timedelta(days=days)).date()
        return await run_in_threadpool(compare, engine, company_id, connection_id, since)

    @app.put("/v1/companies/{company_id}/recommendations/{recommendation_id}/brief",
             dependencies=guarded, tags=tags, responses=refused,
             summary="Edit a campaign brief's ads before it is published")
    def put_brief(company_id: int, recommendation_id: int, body: BriefEdit) -> Any:
        """Replaces the brief's ad sets (Meta's length limits, its CTAs, no placeholder
        left); a person's review of the copy. Refused once published."""
        company(company_id)
        try:
            return jsonable_encoder(edit_brief(engine, company_id, recommendation_id, body))
        except PublishError as exc:
            raise conflict(exc) from exc

    @app.get("/v1/companies/{company_id}/recommendations/{recommendation_id}/meta-status",
             dependencies=guarded, tags=tags, responses=refused,
             summary="How a published campaign is doing, live from Meta")
    async def get_status(company_id: int, recommendation_id: int,
                         date_preset: Literal["maximum", "today", "yesterday", "last_7d",
                                              "last_30d"] = "maximum") -> Any:  # fmt: skip
        """Campaign and ad set state (learning stage), each ad's delivery and review
        (`problems`: rejected or held ads, with Meta's feedback), and results: spend,
        impressions, link clicks, leads and cost per lead (account currency, major unit)."""
        await run_in_threadpool(company, company_id)
        try:
            return await campaign_status(engine, settings, company_id, recommendation_id,
                                         date_preset, transport)  # fmt: skip
        except PublishError as exc:
            raise conflict(exc) from exc
