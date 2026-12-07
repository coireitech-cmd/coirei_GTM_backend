"""The company's own Meta ad results, pulled through the ad accounts its users connected
(connect.py, ``ads_read``), for the reasoning workflows (Performance, Creative).

Nothing here is computed or estimated: each ad's daily Insights row is written as a CSV
in our own columns (campaigns.COLUMNS) and stored by ``campaigns.import_campaigns``,
the same path as an operator's export, so its checks, one canonical row per grain and
superseding apply unchanged. ``replace`` is always on: Meta restates recent days as
late conversions arrive, and the newer numbers win (the old rows are kept, superseded).

* Window: the last ``BACKFILL_DAYS`` up to yesterday when never synced (or a resync was
  asked for: reconnect, new conversion event), else the last ``RESYNC_DAYS``.
* Conversions: only the action type the company chose (``conversion_event``), under
  Meta's 7-day click, 1-day view attribution (Ads Manager's default numbers). None
  chosen: no conversions are stored (CTR, CPC, CPM still work).
* When: the worker's idle sweep (``sweep``, at most hourly) syncs each account not
  synced for ``SYNC_EVERY`` and queues a reasoning job when results changed. While a
  campaign we published runs: every ``ACTIVE_SYNC_EVERY``, through today (the partial day
  is restated by the next sync), and its Instant Form leads are pulled too. A new
  connection (``last_synced_at`` null) is picked up by the next sweep. Each reasoning
  job also syncs first (accounts not synced for an hour).
* Two workers never sync one account: a sync claims it by moving ``last_synced_at``
  only if it is still what the worker read (``claim``). A failed sync puts it back, so
  the next sweep retries; a refused token marks the connection ``expired``.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine, func, select, update
from starlette.concurrency import run_in_threadpool

from .campaigns import CampaignImportError, import_campaigns
from .config import Settings
from .connect import mark, stored, token_for
from .db.models import CampaignMetric, MetaAdsSettings, Recommendation, SocialConnection
from .jobs import company_root

log = logging.getLogger(__name__)

KIND = "meta_ad_account"
BACKFILL_DAYS = 90
RESYNC_DAYS = 28
SYNC_EVERY = timedelta(hours=24)
# An account with a campaign we published running: its results feed the optimizer.
# Under the hourly sweep so a sweep a few seconds early still syncs.
ACTIVE_SYNC_EVERY = timedelta(minutes=55)
BEFORE_REASONING = timedelta(hours=1)
SWEEP_SECONDS = 3600
MAX_PAGES = 200
WINDOWS = ["7d_click", "1d_view"]
ATTRIBUTION = "Meta 7-day click, 1-day view"
INSIGHT_FIELDS = ("campaign_id,adset_id,ad_id,date_start,date_stop,impressions,clicks,"
                  "inline_link_clicks,spend,reach,frequency,account_currency,actions,"
                  "action_values")  # fmt: skip
AD_FIELDS = ("id,creative{id,title,body,call_to_action_type,link_url,object_type,"
             "object_story_spec}")  # fmt: skip
# Graph error codes: the token is no good (the user reconnects).
REFUSED = {102, 190}
# Our columns from Meta's action types (as exported; never derived).
ACTION_COLUMNS = {"landing_page_view": "landing_page_views", "video_view": "video_views"}
HEADER = ("platform", "campaign_id", "ad_group_id", "ad_id", "creative_id", "day",
          "impressions", "clicks", "spend", "currency", "reach", "frequency", "link_clicks",
          "landing_page_views", "video_views", "headline", "primary_text", "cta",
          "destination_url", "format")  # fmt: skip


class MetaError(Exception):
    def __init__(self, message: str, code: Any = None) -> None:
        super().__init__(message)
        self.code = code


# -- Graph API -----------------------------------------------------------------------


def _base(settings: Settings) -> str:
    return f"https://graph.facebook.com/{settings.integrations.graph_version}"


async def _all(client: httpx.AsyncClient, url: str, token: str,
               params: dict[str, str]) -> list[dict[str, Any]]:  # fmt: skip
    """Every item of a Graph edge, following ``paging.next``."""
    out: list[dict[str, Any]] = []
    next_url: str | None = url
    for _ in range(MAX_PAGES):
        if not next_url:
            break
        got = await client.get(next_url, params=params if next_url == url else None,
                               headers={"Authorization": f"Bearer {token}"})  # fmt: skip
        body = got.json()
        if got.status_code != 200:
            err = (body or {}).get("error") or {} if isinstance(body, dict) else {}
            raise MetaError(str(err.get("message") or f"Meta answered {got.status_code}"),
                            err.get("code"))  # fmt: skip
        out += [x for x in body.get("data") or [] if isinstance(x, dict)]
        next_url = (body.get("paging") or {}).get("next")
    return out


def _window(last_synced: datetime | None, now: datetime,
            today: bool = False) -> dict[str, str]:  # fmt: skip
    # ponytail: "today" is the UTC date, Meta's is the account's time zone (IST: the first
    # 5.5 h of its day are read once UTC's day turns); store the account's zone if it matters.
    until = now.date() - timedelta(days=0 if today else 1)  # else: today is not over
    days = BACKFILL_DAYS if last_synced is None else RESYNC_DAYS
    return {"since": str(until - timedelta(days=days - 1)), "until": str(until)}


async def fetch(settings: Settings, client: httpx.AsyncClient, token: str, account: str,
                window: dict[str, str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Each ad's daily Insights rows in the window, and the account's ads with their
    creative."""
    rows = await _all(client, f"{_base(settings)}/{account}/insights", token, {
        "level": "ad", "time_increment": "1", "time_range": json.dumps(window),
        "action_attribution_windows": json.dumps(WINDOWS), "fields": INSIGHT_FIELDS,
        "limit": "500"})  # fmt: skip
    ads = await _all(client, f"{_base(settings)}/{account}/ads", token,
                     {"fields": AD_FIELDS, "limit": "200"})  # fmt: skip
    return rows, ads


def _action(items: Any, kind: str) -> str | None:
    for a in items or []:
        if isinstance(a, dict) and a.get("action_type") == kind:
            return str(a.get("value", ""))
    return None


def _creative(ad: dict[str, Any]) -> dict[str, str]:
    c = ad.get("creative") or {}
    link = (c.get("object_story_spec") or {}).get("link_data") or {}
    return {"creative_id": str(c.get("id") or ""),
            "headline": c.get("title") or link.get("name") or "",
            "primary_text": c.get("body") or link.get("message") or "",
            "cta": c.get("call_to_action_type") or (link.get("call_to_action") or {}).get(
                "type") or "",
            "destination_url": c.get("link_url") or link.get("link") or "",
            "format": c.get("object_type") or ""}  # fmt: skip


def to_csv(rows: list[dict[str, Any]], ads: list[dict[str, Any]], event: str | None) -> bytes:
    """The rows as a CSV in our columns. With ``event``: its count and value are the
    conversions and revenue (an action no one took is absent from Meta's row: 0)."""
    creatives = {str(a.get("id")): _creative(a) for a in ads}
    header = HEADER + (("conversions", "revenue") if event else ())
    buf = io.StringIO()
    w = csv.DictWriter(buf, header, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    for r in rows:
        out: dict[str, Any] = {"platform": "meta", "campaign_id": r.get("campaign_id"),
                               "ad_group_id": r.get("adset_id"), "ad_id": r.get("ad_id"),
                               "day": r.get("date_start"), "currency": r.get("account_currency"),
                               "link_clicks": r.get("inline_link_clicks"),
                               **{k: r.get(k) for k in ("impressions", "clicks", "spend", "reach",
                                                        "frequency")},
                               **creatives.get(str(r.get("ad_id")), {})}  # fmt: skip
        for kind, column in ACTION_COLUMNS.items():
            out[column] = _action(r.get("actions"), kind)
        if event:
            count = _action(r.get("actions"), event)
            out["conversions"] = count or "0"
            out["revenue"] = _action(r.get("action_values"), event) or ("0" if not count else "")
        w.writerow(out)
    return buf.getvalue().encode()


def definition(event: str | None) -> dict[str, Any] | None:
    if not event:
        return None
    return {"platform": "meta", "event_name": event, "counting": "every",
            "attribution_model": "other", "attribution_label": ATTRIBUTION,
            "click_window_days": 7, "view_window_days": 1, "includes_view_through": True}


# -- sync ------------------------------------------------------------------------------


def claim(engine: Engine, row: Any, now: datetime) -> bool:
    """Take the account for one sync: only if ``last_synced_at`` is still what was read."""
    c = SocialConnection
    with engine.begin() as conn:
        return conn.execute(update(c).where(
            c.id == row.id, c.last_synced_at.is_not_distinct_from(row.last_synced_at))
            .values(last_synced_at=now).returning(c.id)).first() is not None  # fmt: skip


def _put_back(engine: Engine, row: Any) -> None:
    with engine.begin() as conn:
        conn.execute(update(SocialConnection).where(SocialConnection.id == row.id)
                     .values(last_synced_at=row.last_synced_at))  # fmt: skip


def _due(row: Any, now: datetime, max_age: timedelta) -> bool:
    return (row.account_kind == KIND and row.status == "connected"
            and (row.last_synced_at is None or now - row.last_synced_at >= max_age))


async def sync_company(engine: Engine, settings: Settings, organization_id: int,
                       max_age: timedelta, now: datetime | None = None,
                       transport: httpx.AsyncBaseTransport | None = None,
                       today: bool = False) -> dict[str, Any]:  # fmt: skip
    """Sync each of the company's connected ad accounts not synced for ``max_age``
    (through ``today``'s partial results if asked):
    ``accounts`` tried, rows ``added`` and ``superseded``, ``notes`` (what failed).
    Never raises for one account's failure."""
    now = now or datetime.now(UTC)
    out: dict[str, Any] = {"accounts": 0, "added": 0, "superseded": 0, "notes": []}
    if not settings.integrations.encryption_key:
        return out
    rows = [r for r in await run_in_threadpool(stored, engine, organization_id)
            if _due(r, now, max_age)]  # fmt: skip
    if not rows:
        return out
    async with httpx.AsyncClient(timeout=settings.integrations.timeout, transport=transport,
                                 trust_env=False) as client:  # fmt: skip
        for row in rows:
            if not await run_in_threadpool(claim, engine, row, now):
                continue  # another worker has it
            out["accounts"] += 1
            name = f"Meta ad account {row.account_name}"
            token = await token_for(engine, settings.integrations, row, client)
            if token is None:
                out["notes"].append(f"{name}: reconnect the account")
                await run_in_threadpool(_put_back, engine, row)
                continue
            try:
                got_rows, ads = await fetch(settings, client, token, row.account_id,
                                            _window(row.last_synced_at, now, today))  # fmt: skip
                if got_rows:
                    got = await asyncio.to_thread(
                        import_campaigns, engine, to_csv(got_rows, ads, row.conversion_event),
                        f"meta-sync {row.account_id}", organization_id,
                        definition(row.conversion_event), True)  # fmt: skip
                    out["added"] += got["added"]
                    out["superseded"] += got["superseded"]
                    if got["rejected"]:
                        out["notes"].append(f"{name}: {len(got['rejected'])} rows rejected")
            except (MetaError, httpx.HTTPError, ValueError, CampaignImportError) as exc:
                refused = isinstance(exc, MetaError) and exc.code in REFUSED
                log.warning("meta_ads.sync_failed", extra={"connection_id": row.id,
                                                           "refused": refused})  # fmt: skip
                await run_in_threadpool(_put_back, engine, row)
                if refused:
                    await run_in_threadpool(mark, engine, row.id, "expired")
                out["notes"].append(f"{name}: reconnect the account" if refused
                                    else f"{name}: {exc}")  # fmt: skip
    return out


def due_companies(engine: Engine, now: datetime, max_age: timedelta = SYNC_EVERY) -> list[int]:
    c = SocialConnection
    with engine.connect() as conn:
        return list(conn.execute(select(c.organization_id).distinct().where(
            c.account_kind == KIND, c.status == "connected",
            c.last_synced_at.is_(None) | (c.last_synced_at <= now - max_age))
            .order_by(c.organization_id)).scalars())  # fmt: skip


def running_companies(engine: Engine) -> set[int]:
    """Companies with a campaign we published turned on (meta_run.activate)."""
    r = Recommendation
    with engine.connect() as conn:
        return set(conn.execute(select(r.organization_id).distinct().where(
            r.workflow == "campaign",
            r.payload["published"]["status"].astext == "ACTIVE")).scalars())


async def sweep(engine: Engine, settings: Settings, jobs: Any, now: datetime | None = None,
                transport: httpx.AsyncBaseTransport | None = None) -> list[int]:
    """Sync every company with an account due; queue a reasoning job for each whose
    results changed. The companies queued for."""
    # ponytail: one idle worker syncs every due company in turn; move to a scheduler with
    # per-company jobs when companies x accounts outgrow an hourly idle pass.
    if not settings.integrations.encryption_key:
        return []
    now = now or datetime.now(UTC)
    queued = []
    running = await run_in_threadpool(running_companies, engine)
    due = set(await run_in_threadpool(due_companies, engine, now)) | (
        set(await run_in_threadpool(due_companies, engine, now, ACTIVE_SYNC_EVERY)) & running)
    for org in sorted(due):
        age = ACTIVE_SYNC_EVERY if org in running else SYNC_EVERY
        got = await sync_company(engine, settings, org, age, now, transport, org in running)
        if org in running:
            from . import meta_experiment  # it imports meta_run, which imports this module

            ok = await _pull_leads(engine, settings, org, transport)
            for line in await meta_experiment.step(engine, settings, org, now, transport, ok):
                print(line, flush=True)
        if got["added"] or got["superseded"]:
            root = await run_in_threadpool(company_root, engine, org)
            try:
                await asyncio.to_thread(jobs.create, root, settings.urls, actor="meta-sync",
                                        kind="reasoning")  # fmt: skip
                queued.append(org)
            except Exception as exc:  # noqa: BLE001 - a sweep never stops the worker
                log.warning("meta_ads.queue_failed", extra={"organization_id": org,
                                                            "error": str(exc)})  # fmt: skip
    for org in sorted(running):  # each sweep (and a worker's first): the console's numbers
        print(await run_in_threadpool(scoreboard, engine, org, settings), flush=True)
    return queued


def scoreboard(engine: Engine, organization_id: int, settings: Settings) -> str:
    """Each running campaign we published, as stored: a row per day and the total (spend,
    times shown, people reached, link clicks, leads: the chosen conversion), then whether
    the optimizer (meta_apply) can act on it and why not."""
    r, m = Recommendation, CampaignMetric
    with engine.connect() as conn:
        pubs = conn.execute(select(r.payload).where(
            r.organization_id == organization_id, r.workflow == "campaign",
            r.payload["published"]["status"].astext == "ACTIVE")).scalars().all()
        out = []
        for p in pubs:
            camp = str(p["published"]["campaign_id"])
            days = conn.execute(select(
                m.day, func.sum(m.spend), func.sum(m.impressions), func.sum(m.reach),
                func.sum(m.link_clicks), func.sum(m.conversions)).where(
                m.organization_id == organization_id, m.campaign_id == camp,
                m.superseded_by.is_(None)).group_by(m.day).order_by(m.day)).all()
            name = ((p.get("brief") or {}).get("angle") or {}).get("text") or ""
            out.append(f"\nCampaign {camp} {name}".rstrip())
            out.append(f"{'Day':<11}{'Spend':>9}{'Shown':>8}{'Reached':>9}{'Clicks':>8}"
                       f"{'Leads':>7}{'Cost/lead':>11}")
            total = [0.0, 0, 0, 0]
            for d, spend, shown, reach, clicks, leads in days:
                vals = [float(spend or 0), int(shown or 0), int(clicks or 0), int(leads or 0)]
                total = [a + b for a, b in zip(total, vals, strict=True)]
                out.append(_line(str(d), vals, str(int(reach or 0))))
            out.append(_line("Total", total, "-"))
            cfg = conn.execute(select(MetaAdsSettings.__table__).where(
                MetaAdsSettings.connection_id == int(p["published"]["connection_id"]))).first()
            exp = p["published"].get("experiment")
            out += _stage(exp) if exp else _can_act(p["published"], cfg, int(total[2]),
                                                    int(total[3]), settings)  # fmt: skip
    return "\n".join(out)


def _stage(exp: dict[str, Any]) -> list[str]:
    """Where a two-stage experiment (meta_experiment) stands."""
    sw = exp.get("switched")
    if not sw:
        return ["Stage 1: one ad set per poster; the switch comes when it ends"]
    lines = [f"Stage 2: kept posters {', '.join(map(str, sw['winners']))} by {sw['by']} "
             f"({sw['at'][:16]}); the optimizer moves budget between locations hourly"]
    if moves := exp.get("moves"):
        m = moves[-1]
        lines.append(f"  last move {m['at'][:16]}: {m['A'] / 100:.0f} / {m['B'] / 100:.0f} a day")
    return lines


def _can_act(pub: dict[str, Any], cfg: Any, clicks: int, leads: int,
             settings: Settings) -> list[str]:
    """What stops the optimizer, known without asking Meta (its learning phase is read
    when it runs)."""
    per_set: dict[str, int] = {}
    for ad in pub.get("ads") or []:
        per_set[str(ad.get("ad_set"))] = per_set.get(str(ad.get("ad_set")), 0) + 1
    single = [n for n, k in per_set.items() if k < 2]
    budget, cap = int(pub.get("daily_budget") or 0), int(cfg.daily_cap if cfg else 0)
    n, days = settings.reasoning.min_events, settings.reasoning.period_days
    enough = clicks >= 2 * n or leads >= 2 * n
    return ["Can the optimizer act?",
            "  pause an ad: " + (f"no, '{single[0]}' has 1 ad (it never pauses the last one)"
                                 if single else "yes, an ad that spends without results"),
            "  raise the budget: " + (
                f"no, the budget {budget / 100:.2f}/day is at the cap {cap / 100:.2f}"
                if budget >= cap else f"yes, toward the cap {cap / 100:.2f}/day"),
            "  target cost per lead: " + (f"{cfg.target_cpa / 100:.2f}"
                                          if cfg and cfg.target_cpa else "not set"),
            f"  compare results: {'maybe' if enough else 'no'}, {clicks} link clicks and "
            f"{leads} leads so far; it needs {n}+ of each in two {days}-day periods",
            "  Meta's learning phase: an ad set still learning is left alone",
            "  auto-apply: " + ("kill switch on" if cfg and cfg.kill else "on"
                                if cfg and cfg.auto_apply else "off (proposals wait for a person)")]


def _line(label: str, vals: list[Any], reach: str) -> str:
    spend, shown, clicks, leads = vals
    cpl = f"{spend / leads:.2f}" if leads else "-"
    return (f"{label:<11}{spend:>9.2f}{int(shown):>8}{reach:>9}{int(clicks):>8}"
            f"{int(leads):>7}{cpl:>11}")


async def _pull_leads(engine: Engine, settings: Settings, organization_id: int,
                      transport: httpx.AsyncBaseTransport | None) -> bool:
    """Pull every connected account's leads; whether every pull worked."""
    from .meta_run import pull_leads  # meta_run imports this module

    ok = True
    for row in await run_in_threadpool(stored, engine, organization_id):
        if row.account_kind == KIND and row.status == "connected":
            got = await pull_leads(engine, settings, organization_id, row.id, transport)
            if got["notes"]:
                ok = False
                log.warning("meta_ads.leads_failed", extra={"organization_id": organization_id,
                                                            "notes": got["notes"]})  # fmt: skip
    return ok


# -- conversion event ----------------------------------------------------------------------


class ConversionChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_type: str = Field(min_length=1, max_length=200)


def add_meta_ads_routes(app: FastAPI, settings: Settings, engine: Engine, guarded: list[Any],
                        company: Any, transport: httpx.AsyncBaseTransport | None = None
                        ) -> None:  # fmt: skip
    def account(company_id: int, connection_id: int) -> Any:
        company(company_id)
        rows = [r for r in stored(engine, company_id)
                if r.id == connection_id and r.account_kind == KIND]  # fmt: skip
        if not rows:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                f"no Meta ad account connection {connection_id}")  # fmt: skip
        return rows[0]

    path = "/v1/companies/{company_id}/integrations/{connection_id}/conversions"
    no_account: dict[int | str, dict[str, Any]] = {
        404: {"description": "No such company or Meta ad account connection."}}

    @app.get(path, dependencies=guarded, tags=["Integrations"], responses={
        **no_account, 409: {"description": "Reconnect the account."},
        502: {"description": "Meta refused or failed."}},
        summary="The Meta action types an ad account recorded, to choose the conversion")
    async def get_conversions(company_id: int, connection_id: int) -> dict[str, Any]:
        """`events`: each action type the account recorded in the last 90 days with its
        count (7-day click, 1-day view), most first; `chosen`: the one counted as a
        conversion (null: none, so no conversions are stored)."""
        row = await run_in_threadpool(account, company_id, connection_id)
        async with httpx.AsyncClient(timeout=settings.integrations.timeout,
                                     transport=transport, trust_env=False) as client:  # fmt: skip
            token = await token_for(engine, settings.integrations, row, client)
            if token is None:
                raise HTTPException(status.HTTP_409_CONFLICT, "reconnect the account")
            try:
                got = await _all(client, f"{_base(settings)}/{row.account_id}/insights", token,
                                 {"level": "account", "date_preset": "last_90d",
                                  "fields": "actions",
                                  "action_attribution_windows": json.dumps(WINDOWS)})
            except (MetaError, httpx.HTTPError, ValueError) as exc:
                raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Meta: {exc}") from exc
        counts: dict[str, float] = {}
        for r in got:
            for a in r.get("actions") or []:
                try:
                    counts[str(a["action_type"])] = counts.get(str(a["action_type"]), 0) + \
                        float(a.get("value") or 0)  # fmt: skip
                except (KeyError, TypeError, ValueError):
                    continue
        events = [{"action_type": k, "count": int(v) if v == int(v) else v}
                  for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]  # fmt: skip
        return {"events": events, "chosen": row.conversion_event}

    @app.put(path, dependencies=guarded, tags=["Integrations"], responses=no_account,
             summary="Choose the Meta action type counted as a conversion")
    def put_conversion(company_id: int, connection_id: int,
                       body: ConversionChoice) -> dict[str, Any]:  # fmt: skip
        """Stores the choice and asks for a resync: the next sync stores the account's
        last 90 days under the new conversion definition (earlier rows are superseded,
        kept for provenance)."""
        row = account(company_id, connection_id)
        with engine.begin() as conn:
            conn.execute(update(SocialConnection).where(SocialConnection.id == row.id)
                         .values(conversion_event=body.action_type, last_synced_at=None))
        return {"chosen": body.action_type}
