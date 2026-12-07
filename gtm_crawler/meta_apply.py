"""The optimizer: applies the latest reasoning job's proposed ad actions to the campaigns
we published, within the connection's guardrails (meta_ads_settings). Runs after each
reasoning job completes (worker), or when a person asks (meta_run's ``optimize`` route,
``dry_run`` to see what it would do).

* rules ``pause`` (spend rose, results did not): pauses the ad or ad set (or campaign);
* rules ``shift`` (a rate rose): raises the campaign's daily budget by
  ``budget_step_pct``, clipped to ``daily_cap``;
* ``copy`` (rewrites of a weak ad): adds an ad with variant 1 next to it, same ad set,
  poster and form. A person's rewrite with ``replace`` (a wrong fact in the ad) runs even
  in the learning phase, on ``lead_form_id`` if given, and pauses the old ad.
* hooks: when another campaign's ad in the account beats a running campaign of ours on
  link-click rate (two-proportion test, last 7 days as synced), its opening question
  goes in front of our busiest running ad's text, as a ``copy`` rewrite (above).

Experiment campaigns (meta_experiment) are left alone.

Guards, all in code: only an account with ``auto_apply`` on (a person's call on the
route aside) and the kill switch off; only objects under an ACTIVE campaign we published
(``payload["published"]``), never the client's other campaigns; an ad set in Meta's
learning phase is left alone; at most one budget change per campaign per 24 hours and a
new ad per weak ad per ``COPY_EVERY``; never the last running ad of an ad set or ad set
of a campaign; a pause only once the object spent ``min_spend_to_pause`` in 7 days; at
most ``max_writes_per_day`` writes. Current state is read from Meta first and kept as
each write's ``before`` (meta_api audit, actor ``executor``).

An applied recommendation is accepted then done by ``executor``, what was done in
``payload["applied"]``; one skipped stays proposed with ``payload["skipped"]`` (why), for
a person to act on. Rules ``copy`` and ``fatigue`` items are for a person (or the copy
workflow's own item): they are skipped, said so.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import Engine, func, select, update
from starlette.concurrency import run_in_threadpool

from . import campaigns as metrics
from .adcopy import CLAIMS, promises
from .config import Settings
from .connect import stored, token_for
from .db.models import CrawlJob, CreativeAsset, MetaWrite, Recommendation
from .domain import JobState
from .experiments import decide, store
from .meta_ads import KIND, MetaError, _all
from .meta_api import Meta, PublishError
from .meta_publish import FORM_CTAS, _save, ads_settings

log = logging.getLogger(__name__)

ACTOR = "executor"
COPY_EVERY = timedelta(days=7)
BUDGET_EVERY = timedelta(hours=24)
HOOK_DAYS = 7
HOOK_P = 0.05
HOOK_MAX = 90
_SENTENCE = re.compile(r"[^.?!]*[.?!]")


def _latest_reasoning(engine: Engine, organization_id: int) -> int | None:
    j = CrawlJob
    with engine.connect() as c:
        return c.execute(select(j.id).where(
            j.organization_id == organization_id, j.kind == "reasoning",
            j.status == JobState.COMPLETED).order_by(j.id.desc()).limit(1)).scalar()


def _proposed(engine: Engine, organization_id: int, job_id: int) -> list[Any]:
    r = Recommendation
    with engine.connect() as c:
        return list(c.execute(select(r.id, r.workflow, r.payload).where(
            r.organization_id == organization_id, r.job_id == job_id,
            r.status == "proposed", r.workflow.in_(("rules", "copy")))
            .order_by(r.rank, r.id)).all())  # fmt: skip


def _ours(engine: Engine, organization_id: int, connection_id: int, active: bool = True
          ) -> list[tuple[int, dict[str, Any], dict[str, Any]]]:  # fmt: skip
    """(recommendation id, published payload, brief) of each ACTIVE campaign we
    published on the connection (every one, ``active`` false); never an experiment's
    (meta_experiment runs those)."""
    r = Recommendation
    with engine.connect() as c:
        rows = c.execute(select(r.id, r.payload).where(
            r.organization_id == organization_id, r.workflow == "campaign")).all()
    return [(i, p["published"], p.get("brief") or {}) for i, p in rows
            if ((p or {}).get("published") or {}).get("connection_id") == connection_id
            and not p["published"].get("experiment")
            and (not active or p["published"].get("status") == "ACTIVE")]  # fmt: skip


def hook(text: str | None) -> str | None:
    """An ad's opening question, to lead another ad with: the first sentence of its first
    line, markdown stripped, Title Case made sentence case. ``None`` unless a question (a
    statement may carry facts, such as online or a fee, untrue of ours) without numbers
    (dates, prices), claims or promises."""
    line = next((x.strip(" *_#\t") for x in (text or "").splitlines() if x.strip(" *_#\t")), "")
    first = _SENTENCE.match(line)
    s = (first.group(0) if first else line).strip()
    if (not s.endswith("?") or len(s) > HOOK_MAX or re.search(r"\d", s)
            or CLAIMS.search(s) or promises(s)):  # fmt: skip
        return None
    words = s.split()
    if sum(w[:1].isupper() for w in words) > 0.7 * len(words):
        words = words[:1] + [w if w.isupper() else w.lower() for w in words[1:]]
    return " ".join(words)


def _hooks(engine: Engine, organization_id: int, connection_id: int, job_id: int,
           running: dict[str, dict[str, Any]], now: datetime) -> int:  # fmt: skip
    """Store a ``copy`` rewrite per running campaign of ours (``running``, as loaded)
    whose link-click rate another campaign's ad beats (p < ``HOOK_P``, last
    ``HOOK_DAYS`` days as synced): that ad's ``hook`` in front of the text of our running
    ad shown most. Not again for an ad with one in the job; the count stored."""
    rows = [r for r in metrics.rows(engine, organization_id,
                                    (now - timedelta(days=HOOK_DAYS)).date())
            if r.get("platform") == "meta"]  # fmt: skip
    text = {str(c["ad_id"]): c for c in metrics.creatives(engine, organization_id)
            if c["platform"] == "meta" and c["ad_id"]}  # fmt: skip
    shown: Counter[str] = Counter()
    clicks: Counter[str] = Counter()
    camp_of: dict[str, str] = {}
    for row in rows:
        ad = str(row["ad_id"])
        camp_of[ad] = str(row["campaign_id"])
        shown[ad] += int(row.get("impressions") or 0)
        clicks[ad] += int(row.get("link_clicks") or row.get("clicks") or 0)
    ours = {str(p["campaign_id"]) for _, p, _ in _ours(engine, organization_id, connection_id,
                                                        active=False)}  # fmt: skip
    rec = Recommendation
    with engine.connect() as conn:
        have = {p.get("key") for (p,) in conn.execute(select(rec.payload).where(
            rec.organization_id == organization_id, rec.job_id == job_id,
            rec.workflow == "copy"))}  # fmt: skip
    stored = 0
    for camp, live_camp in running.items():
        mine = [a for a, k in camp_of.items() if k == camp]
        n, x = sum(shown[a] for a in mine), sum(clicks[a] for a in mine)
        best: tuple[str, str, float, float] | None = None
        for a, k in camp_of.items():
            h = hook((text.get(a) or {}).get("primary_text")) if k not in ours else None
            if h is None:
                continue
            t = metrics.two_proportion(x, n, clicks[a], shown[a])
            if t["status"] == "tested" and t["p_value"] < HOOK_P and t["diff"] > 0 and \
                    (best is None or clicks[a] / shown[a] > best[2]):  # fmt: skip
                best = (a, h, clicks[a] / shown[a], t["p_value"])
        live = sorted((a for a, v in live_camp["ads"].items()
                       if v.get("effective_status") == "ACTIVE" and a in text),
                      key=lambda a: -shown[a])  # fmt: skip
        if best is None or not live or f"copy:meta:{live[0]}" in have:
            continue
        their, h, rate, p = best
        mine_text = text[live[0]]
        if h.casefold() in (mine_text.get("primary_text") or "").casefold():
            continue
        store(engine, organization_id, job_id, [{"workflow": "copy", "rank": 0, "score": {},
            "facts": [], "payload": {
                "title": f"Lead with the opening question of ad {their}: link-click rate "
                         f"{rate:.2%} against our {x / n:.2%} (p {p:.3f})",
                "key": f"copy:meta:{live[0]}", "hook_from": their,
                "variants": [{"headline": mine_text.get("headline") or "",
                              "primary_text": f"{h} {mine_text.get('primary_text') or ''}"
                              .strip(), "description": mine_text.get("description") or "",
                              "cta": mine_text.get("cta") or "LEARN_MORE",
                              "facts": []}]}}])  # fmt: skip
        stored += 1
    return stored


def _writes(engine: Engine, connection_id: int, since: datetime,
            object_path: str | None = None, field: str | None = None) -> int:  # fmt: skip
    w = MetaWrite
    q = select(func.count()).select_from(w).where(
        w.connection_id == connection_id, w.actor == ACTOR, w.ok.is_(True),
        w.created_at >= since)  # fmt: skip
    if object_path:
        q = q.where(w.object_path == object_path)
    if field:
        q = q.where(w.request.has_key(field))
    with engine.connect() as c:
        return int(c.execute(q).scalar() or 0)


def _mark(engine: Engine, organization_id: int, rec_id: int, key: str,
          value: dict[str, Any]) -> None:  # fmt: skip
    if key == "applied":
        decide(engine, organization_id, rec_id, "accepted", ACTOR)
        decide(engine, organization_id, rec_id, "done", ACTOR)
    r = Recommendation
    with engine.begin() as c:
        payload = c.execute(select(r.payload).where(r.id == rec_id)).scalar_one()
        c.execute(update(r).where(r.id == rec_id).values(payload={**payload, key: value}))


def _hash(engine: Engine, asset_id: int, act: str) -> str | None:
    with engine.connect() as c:
        hashes = c.execute(select(CreativeAsset.image_hashes).where(
            CreativeAsset.id == asset_id)).scalar()
    return (hashes or {}).get(act)


class _Run:
    """One pass over one connection."""

    def __init__(self, engine: Engine, cfg: Any, meta: Meta, act: str, connection_id: int,
                 dry_run: bool, now: datetime, by_person: bool = False) -> None:  # fmt: skip
        self.engine, self.cfg, self.meta, self.act = engine, cfg, meta, act
        self.cid, self.dry_run, self.now = connection_id, dry_run, now
        self.by_person = by_person
        self.left = cfg.max_writes_per_day - _writes(engine, connection_id,
                                                     now - timedelta(days=1))
        self.campaigns: dict[str, dict[str, Any]] = {}

    async def load(self, ours: list[tuple[int, dict[str, Any], dict[str, Any]]]) -> None:
        """Each campaign's live budget, ad sets (learning) and ads, from Meta."""
        base, token = self.meta.base, self.meta.token
        for rec, pub, brief in ours:
            camp = str(pub["campaign_id"])
            c = await self.meta.call("GET", camp, "campaign",
                                     params={"fields": "daily_budget,effective_status"})
            sets = await _all(self.meta.client, f"{base}/{camp}/adsets", token, {
                "fields": "id,effective_status,learning_stage_info"})
            ads = await _all(self.meta.client, f"{base}/{camp}/ads", token, {
                "fields": "id,adset_id,effective_status"})
            self.campaigns[camp] = {
                "rec": rec, "pub": pub, "brief": brief,
                "budget": int(c.get("daily_budget") or 0),
                "sets": {str(s["id"]): s for s in sets},
                "ads": {str(a["id"]): a for a in ads}}  # fmt: skip

    def find(self, level: str, ident: str) -> tuple[str, dict[str, Any]] | None:
        for camp, c in self.campaigns.items():
            if (level == "campaign" and ident == camp) or \
                    (level == "ad group" and ident in c["sets"]) or \
                    (level == "ad" and ident in c["ads"]):  # fmt: skip
                return camp, c
        return None

    @staticmethod
    def learning(c: dict[str, Any], set_ids: list[str]) -> bool:
        return any((c["sets"].get(s) or {}).get("learning_stage_info", {}).get("status")
                   == "LEARNING" for s in set_ids)  # fmt: skip

    async def write(self, path: str, label: str, data: dict[str, Any], before: dict[str, Any],
                    rec_id: int) -> dict[str, Any]:  # fmt: skip
        if self.left <= 0:
            raise PublishError(f"the {self.cfg.max_writes_per_day} writes a day are used")
        self.left -= 1
        if self.dry_run:
            return {"id": "dry-run"}
        self.meta.who["recommendation_id"] = rec_id
        return dict(await self.meta.call("POST", path, label, data, before=before))

    async def pause(self, rec_id: int, target: dict[str, Any]) -> dict[str, Any]:
        level, ident = target["level"], str(target["id"])
        found = self.find(level, ident)
        if found is None:
            raise PublishError(f"{level} {ident} is not in a running campaign we published")
        camp, c = found
        running = [s for s, x in c["sets"].items() if x.get("effective_status") == "ACTIVE"]
        if level == "ad":
            ad = c["ads"][ident]
            sibling = [a for a, x in c["ads"].items() if x.get("adset_id") == ad["adset_id"]
                       and x.get("effective_status") == "ACTIVE"]  # fmt: skip
            if sibling == [ident]:
                raise PublishError("it is the last running ad of its ad set: a person decides")
            sets = [str(ad["adset_id"])]
        elif level == "ad group":
            if running == [ident]:
                raise PublishError("it is the last running ad set: a person decides")
            sets = [ident]
        else:
            sets = list(c["sets"])
        if self.learning(c, sets):
            raise PublishError("still in Meta's learning phase")
        ins = await _all(self.meta.client, f"{self.meta.base}/{ident}/insights",
                         self.meta.token, {"fields": "spend", "date_preset": "last_7d"})
        spent = round(sum(float(x.get("spend") or 0) for x in ins) * 100)  # minor unit
        if spent < self.cfg.min_spend_to_pause:
            raise PublishError(f"spent {spent} of {self.cfg.min_spend_to_pause} needed to pause")
        await self.write(ident, f"pause {level} {ident}", {"status": "PAUSED"},
                         {"status": "ACTIVE", "spend_7d": spent}, rec_id)  # fmt: skip
        return {"paused": {"level": level, "id": ident}, "spend_7d": spent}

    async def shift(self, rec_id: int, target: dict[str, Any]) -> dict[str, Any]:
        found = self.find(target["level"], str(target["id"]))
        if found is None:
            raise PublishError(f"{target['level']} {target['id']} is not in a running "
                               "campaign we published")  # fmt: skip
        camp, c = found
        if self.learning(c, list(c["sets"])):
            raise PublishError("still in Meta's learning phase")
        if _writes(self.engine, self.cid, self.now - BUDGET_EVERY, camp,
                   "daily_budget"):  # fmt: skip
            raise PublishError("its budget was changed in the last 24 hours")
        new = min(round(c["budget"] * (1 + self.cfg.budget_step_pct / 100)), self.cfg.daily_cap)
        if new <= c["budget"]:
            raise PublishError(f"already at the daily cap {self.cfg.daily_cap}")
        old = c["budget"]
        await self.write(camp, f"budget {camp}", {"daily_budget": str(new)},
                         {"daily_budget": old}, rec_id)  # fmt: skip
        c["budget"] = new
        return {"campaign_id": camp, "daily_budget": {"from": old, "to": new}}

    async def copy(self, rec_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        ad_id = str(payload.get("key", "")).split(":", 2)[-1]
        found = self.find("ad", ad_id)
        if found is None:
            raise PublishError(f"ad {ad_id} is not in a running campaign we published")
        camp, c = found
        pub = c["pub"]
        last = (pub.get("copies") or {}).get(ad_id)
        if last and self.now - datetime.fromisoformat(last) < COPY_EVERY:
            raise PublishError(f"a rewrite of ad {ad_id} was added on {last[:10]}")
        replace = bool(payload.get("replace")) and self.by_person
        if not replace and self.learning(c, [str(c["ads"][ad_id]["adset_id"])]):
            raise PublishError("still in Meta's learning phase")
        mine = next((a for a in pub["ads"] if str(a["id"]) == ad_id), None)
        if mine is None or not mine.get("poster"):
            raise PublishError(f"no poster known for ad {ad_id}")
        image = _hash(self.engine, int(mine["poster"]), self.act)
        if image is None:
            raise PublishError(f"no poster known for ad {ad_id}")
        v = (payload.get("variants") or [None])[0]
        if not v:
            raise PublishError("no rewrite to run")
        link = c["brief"].get("landing_page") or ""
        cta: dict[str, Any] = {"type": v["cta"], "value": {"link": link}}
        form = payload.get("lead_form_id") or pub.get("lead_form_id")
        if form:
            cta = {"type": v["cta"] if v["cta"] in FORM_CTAS else "LEARN_MORE",
                   "value": {"lead_gen_form_id": str(form)}}
        data = {"link": link, "name": v["headline"], "message": v["primary_text"],
                "image_hash": image, "call_to_action": cta}
        if v.get("description"):
            data["description"] = v["description"]
        name = f"{mine['ad_set']} · rewrite of {ad_id}"[:200]
        if self.left < 2 + replace:
            raise PublishError(f"the {self.cfg.max_writes_per_day} writes a day are used")
        creative = await self.write(f"{self.act}/adcreatives", "ad creative", {
            "name": name, "object_story_spec": json.dumps({"page_id": self.cfg.page_id,
                                                           "link_data": data})},
            {"rewrite_of": ad_id}, rec_id)  # fmt: skip
        ad = await self.write(f"{self.act}/ads", "ad", {
            "name": name, "adset_id": str(c["ads"][ad_id]["adset_id"]),
            "creative": json.dumps({"creative_id": creative["id"]}), "status": "ACTIVE"},
            {"rewrite_of": ad_id}, rec_id)  # fmt: skip
        if replace:  # the new ad runs, so the old is no longer the set's last
            await self.write(ad_id, f"pause ad {ad_id}", {"status": "PAUSED"},
                             {"status": "ACTIVE", "replaced_by": ad["id"]}, rec_id)
        if not self.dry_run:
            pub["ads"].append({"ad_set": mine["ad_set"], "variant": f"rewrite of {ad_id}",
                               "id": ad["id"], "creative_id": creative["id"],
                               "poster": mine["poster"]})  # fmt: skip
            pub["copies"] = {**(pub.get("copies") or {}), ad_id: self.now.isoformat()}
            await run_in_threadpool(_save, self.engine, c["rec"], pub)
        done = {"new_ad": ad["id"], "beside": ad_id, "headline": v["headline"]}
        return {**done, "paused": ad_id} if replace else done


async def apply_company(engine: Engine, settings: Settings, organization_id: int,
                        connection_id: int | None = None, dry_run: bool = False,
                        by_person: bool = False,
                        transport: httpx.AsyncBaseTransport | None = None,
                        now: datetime | None = None) -> dict[str, Any]:  # fmt: skip
    """Apply the latest reasoning job's proposed actions (see the module) on each of the
    company's ad accounts (or ``connection_id``). ``by_person``: a person asked, so
    ``auto_apply`` off does not stop it (the kill switch does)."""
    now = now or datetime.now(UTC)
    out: dict[str, Any] = {"dry_run": dry_run, "job_id": None, "accounts": []}
    job = await run_in_threadpool(_latest_reasoning, engine, organization_id)
    if job is None or not settings.integrations.encryption_key:
        return out
    out["job_id"] = job
    recs = await run_in_threadpool(_proposed, engine, organization_id, job)
    rows = [r for r in await run_in_threadpool(stored, engine, organization_id)
            if r.account_kind == KIND and (connection_id is None or r.id == connection_id)]
    base = f"https://graph.facebook.com/{settings.integrations.graph_version}"
    for row in rows:
        cfg = await run_in_threadpool(ads_settings, engine, row.id)
        acct: dict[str, Any] = {"connection_id": row.id, "applied": [], "skipped": []}
        out["accounts"].append(acct)
        if cfg is None or cfg.kill or not (cfg.auto_apply or by_person):
            acct["note"] = "kill switch on" if cfg is not None and cfg.kill else \
                "auto_apply is off" if cfg is not None else "no ads settings"  # fmt: skip
            continue
        ours = await run_in_threadpool(_ours, engine, organization_id, row.id)
        if not ours:
            acct["note"] = "no running campaign we published"
            continue
        async with httpx.AsyncClient(timeout=settings.integrations.timeout,
                                     transport=transport, trust_env=False) as client:  # fmt: skip
            token = await token_for(engine, settings.integrations, row, client)
            if token is None:
                acct["note"] = "reconnect the Meta account"
                continue
            meta = Meta(client, base, token, engine, organization_id, row.id, ACTOR)
            run = _Run(engine, cfg, meta, row.account_id, row.id, dry_run, now, by_person)
            try:
                await run.load(ours)
            except (PublishError, MetaError, httpx.HTTPError, ValueError) as exc:
                acct["note"] = f"Meta: {exc}"
                continue
            if await run_in_threadpool(_hooks, engine, organization_id, row.id, job,
                                       run.campaigns, now):  # fmt: skip
                recs = await run_in_threadpool(_proposed, engine, organization_id, job)
            for rec in recs:
                p = rec.payload or {}
                key = str(p.get("key") or "")
                target = p.get("target") or {}
                try:
                    if rec.workflow == "copy":
                        done = await run.copy(rec.id, p)
                    elif key.startswith("rules:pause:") and target.get("platform") == "meta":
                        done = await run.pause(rec.id, target)
                    elif key.startswith("rules:shift:") and target.get("platform") == "meta":
                        done = await run.shift(rec.id, target)
                    else:
                        raise PublishError("for a person: see its action")
                except (PublishError, MetaError, httpx.HTTPError, ValueError, KeyError) as exc:
                    acct["skipped"].append({"recommendation_id": rec.id, "key": key,
                                            "why": str(exc)})  # fmt: skip
                    if not dry_run:
                        await run_in_threadpool(_mark, engine, organization_id, rec.id,
                                                "skipped", {"why": str(exc),
                                                            "at": now.isoformat()})
                    continue
                acct["applied"].append({"recommendation_id": rec.id, "key": key, **done})
                if not dry_run:
                    await run_in_threadpool(_mark, engine, organization_id, rec.id, "applied",
                                            {**done, "at": now.isoformat()})  # fmt: skip
    return out


def report(got: dict[str, Any]) -> str:
    """One optimizer run (``apply_company``'s result) as console lines."""
    accts = got.get("accounts") or []
    applied = [a for x in accts for a in x["applied"]]
    skipped = [s for x in accts for s in x["skipped"]]
    lines = [f"Optimizer (analysis job {got.get('job_id')}): applied {len(applied)}, "
             f"skipped {len(skipped)}" + (" (dry run)" if got.get("dry_run") else "")]
    lines += [f"  applied {a['key']}: " + ", ".join(f"{k} {v}" for k, v in a.items()
                                                    if k not in ("key", "recommendation_id"))
              for a in applied]
    lines += [f"  skipped {s['key']}: {s['why']}" for s in skipped]
    lines += [f"  {x['note']}" for x in accts if x.get("note")]
    if not (applied or skipped or any(x.get("note") for x in accts)):
        lines.append("  nothing proposed: the analysis found no signal to act on")
    return "\n".join(lines)


async def after_reasoning(engine: Engine, settings: Settings, organization_id: int) -> None:
    """The worker's hook: autopilot (a new brief to running ads), then the optimizer;
    never fails the worker."""
    from .meta_autopilot import run_company  # meta_autopilot imports meta_run, this

    try:
        await run_company(engine, settings, organization_id)
    except Exception as exc:  # noqa: BLE001 - publishing never stops the worker
        log.warning("meta_autopilot.failed", extra={"organization_id": organization_id,
                                                    "error": str(exc)})  # fmt: skip
    try:
        got = await apply_company(engine, settings, organization_id)
        print(report(got), flush=True)  # the worker's console
        log.info("meta_apply.done", extra={"organization_id": organization_id,
                                           "applied": sum(len(a["applied"])
                                                          for a in got["accounts"])})
    except Exception as exc:  # noqa: BLE001 - optimisation never stops the worker
        log.warning("meta_apply.failed", extra={"organization_id": organization_id,
                                                "error": str(exc)})  # fmt: skip
