"""A two-stage Meta experiment on one campaign we published (brief ``experiment``,
meta_publish): stage 1 runs one ad set per poster; stage 2 runs every poster in each
location ad set, scheduled to start after stage 1. Each hourly sweep (meta_ads) runs
``step``:

* the switch, once stage 1 has ended: posters scored on real sign-ups per rupee (link
  clicks per 1,000 shown when there are none); the top poster goes on when its chance of
  being best is at least ``CLEAR``, else the top 2; the others' stage-2 ads are paused.
* then, hourly until stage 2 ends: the day's budget (``day_budget``: above the stage's
  base only while the cost per real sign-up is under the target, never past the spend
  cap) split between the location sets by their chance of being best, the weaker keeping
  ``FLOOR_PCT`` (or Meta's minimum); in a set running 2 posters, the weaker is paused once
  both spent ``POSTER_MIN_SPEND`` and the leader's chance is at least ``POSTER_SURE``.

A real sign-up is a lead whose ``area_field`` answer is not ``outside`` (a lead without
the field counts). Money in the account's minor unit (paise). Guards: the kill switch;
only ACTIVE objects are written, never a set's last running ad; no decision when the
sweep's lead pull failed; every write audited (meta_api, actor ``executor``).
"""

from __future__ import annotations

import logging
import random
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import Engine, select, update
from starlette.concurrency import run_in_threadpool

from .config import Settings
from .connect import stored, token_for
from .db.models import Recommendation
from .meta_ads import KIND, MetaError, _all, _base
from .meta_api import Meta, PublishError
from .meta_publish import ads_settings
from .meta_run import stored_leads

CLEAR = 0.80
POSTER_SURE = 0.90
POSTER_MIN_SPEND = 15000
FLOOR_PCT = 25
MIN_CHANGE = 1000
MIN_SHARE = 0.25  # a poster under this share of the median stage-1 spend is not judged
DRAWS = 4000
ACTOR = "executor"
log = logging.getLogger(__name__)


def p_best(arms: list[tuple[float, float]], draws: int = DRAWS, seed: int = 0) -> list[float]:
    """Per arm (count, exposure), the share of posterior draws in which its rate is the
    highest: rate ~ Gamma(count + 1, rate exposure + b), a prior centred on the pooled
    rate (b = pooled exposure / pooled count), so an arm with no exposure is no better
    than the rest, only less certain."""
    rng = random.Random(seed)  # noqa: S311 - sampling, not security
    total_e, total_c = sum(e for _, e in arms), sum(c for c, _ in arms)
    b = total_e / max(total_c, 1) if total_e > 0 else 1.0
    wins = [0] * len(arms)
    for _ in range(draws):
        rates = [rng.gammavariate(c + 1, 1 / (e + b)) for c, e in arms]
        wins[rates.index(max(rates))] += 1
    return [w / draws for w in wins]


def pick(arms: dict[str, tuple[float, float]], clear: float = CLEAR) -> list[str]:
    """The top key when its chance of being best is at least ``clear``, else the top 2."""
    keys = list(arms)
    ranked = sorted(zip(p_best([arms[k] for k in keys]), keys, strict=True), reverse=True)
    return [ranked[0][1]] if ranked[0][0] >= clear else [k for _, k in ranked[:2]]


def day_budget(spent: int, real: int, target_cpa: int | None, base: int, cap: int,
               days_left: float) -> int:  # fmt: skip
    """The next day's budget: the cap's headroom spread over the days left while the cost
    per real sign-up is under ``target_cpa``; else ``base``; never past the headroom."""
    if days_left <= 0:
        return 0
    days_left = max(days_left, 1)  # a budget is per day: the last hours get no more than it
    room = max(cap - spent, 0)
    if real and target_cpa and spent / real < target_cpa:
        return int(room // days_left)
    return int(min(base, room / days_left))


def split(p_a: float, day: int, floor_pct: int = FLOOR_PCT, minimum: int = 0
          ) -> tuple[int, int]:  # fmt: skip
    """(A, B) of ``day`` by A's chance of being best, each keeping a floor."""
    floor = max(day * floor_pct // 100, minimum)
    if 2 * floor > day:
        return day // 2, day - day // 2
    a = min(max(round(day * p_a), floor), day - floor)
    return a, day - a


def real_signups(leads: list[dict[str, Any]], field: str, outside: str) -> Counter[str]:
    """Real sign-ups per ad id (meta_run.stored_leads rows)."""
    return Counter(str(x["ad_id"]) for x in leads
                   if x.get("ad_id") and (x.get("fields") or {}).get(field) != outside)


# -- the hourly step ----------------------------------------------------------------------


def _running(engine: Engine, organization_id: int) -> list[tuple[int, dict[str, Any]]]:
    r = Recommendation
    with engine.connect() as c:
        rows = c.execute(select(r.id, r.payload).where(
            r.organization_id == organization_id, r.workflow == "campaign",
            r.payload["published"]["status"].astext == "ACTIVE")).all()
    return [(i, p["published"]) for i, p in rows if p["published"].get("experiment")]


def _save_exp(engine: Engine, rec: int, exp: dict[str, Any]) -> None:
    """Only the experiment's own record: what else was saved meanwhile (a kill) stays."""
    r = Recommendation
    with engine.begin() as c:
        payload = c.execute(select(r.payload).where(r.id == rec).with_for_update()).scalar_one()
        pub = {**payload["published"], "experiment": exp}
        c.execute(update(r).where(r.id == rec).values(payload={**payload, "published": pub}))


def _end(sets: list[dict[str, Any]], stage: int) -> datetime | None:
    ends = [datetime.fromisoformat(x["end_time"]) for x in sets
            if x.get("stage") == stage and x.get("end_time")]  # fmt: skip
    return max(ends) if ends else None


class _Live:
    """One campaign as Meta has it now: set and ad status and budgets, spend (paise),
    times shown and link clicks per ad, real sign-ups per ad."""

    def __init__(self, pub: dict[str, Any], sets: list[dict[str, Any]],
                 ads: list[dict[str, Any]], rows: list[dict[str, Any]],
                 real: Counter[str]) -> None:  # fmt: skip
        self.pub, self.real = pub, real
        self.sets = {str(x["id"]): x for x in sets}
        self.ads = {str(x["id"]): x for x in ads}
        self.spend: Counter[str] = Counter()
        self.shown: Counter[str] = Counter()
        self.clicks: Counter[str] = Counter()
        for r in rows:
            a = str(r.get("ad_id"))
            self.spend[a] += round(float(r.get("spend") or 0) * 100)
            self.shown[a] += int(r.get("impressions") or 0)
            self.clicks[a] += int(r.get("inline_link_clicks") or 0)
        self.set_id = {x["name"]: str(x["id"]) for x in pub["ad_sets"]}

    def ads_in(self, set_name: str) -> list[dict[str, Any]]:
        return [a for a in self.pub["ads"] if a["ad_set"] == set_name]

    def on(self, oid: str, kind: str = "ad") -> bool:
        got = (self.ads if kind == "ad" else self.sets).get(oid) or {}
        return got.get("status") == "ACTIVE"


class _Step:
    def __init__(self, engine: Engine, meta: Meta, rec: int, live: _Live, cfg: Any,
                 now: datetime, minimum: int, lines: list[str]) -> None:  # fmt: skip
        self.engine, self.meta, self.rec, self.live = engine, meta, rec, live
        self.cfg, self.now, self.minimum, self.lines = cfg, now, minimum, lines
        self.exp = live.pub["experiment"]

    async def write(self, oid: str, label: str, data: dict[str, Any],
                    before: dict[str, Any]) -> None:  # fmt: skip
        self.meta.who["recommendation_id"] = self.rec
        await self.meta.call("POST", oid, label, data, before=before)

    async def pause_ads(self, set_name: str, ids: list[str], why: str) -> None:
        """Pause ``ids`` in the set, never its last running ad, only ads that run."""
        mine = [str(a["id"]) for a in self.live.ads_in(set_name) if self.live.on(str(a["id"]))]
        go = [i for i in ids if i in mine]
        if go and len(go) == len(mine):
            self.lines.append(f"  {set_name}: would pause its last running ad; left for a "
                              "person")  # fmt: skip
            return
        for i in go:
            await self.write(i, f"pause ad {i}", {"status": "PAUSED"}, {"status": "ACTIVE"})
            self.lines.append(f"  {set_name}: paused ad {i} ({why})")

    async def switch(self) -> None:
        live, sets = self.live, self.live.pub["ad_sets"]
        posters: dict[str, list[str]] = {}
        for x in sets:
            if x.get("stage") == 1:
                for a in live.ads_in(x["name"]):
                    posters.setdefault(str(a["poster"]), []).append(str(a["id"]))
        spend = {p: sum(live.spend[a] for a in ids) for p, ids in posters.items()}
        median = sorted(spend.values())[len(spend) // 2]
        thin = [p for p in posters if spend[p] < median * MIN_SHARE]
        if thin and len(thin) < len(posters):
            self.lines.append(f"  poster {', '.join(thin)} spent too little to judge: left out")
            posters = {p: ids for p, ids in posters.items() if p not in thin}
        real = {p: sum(live.real[a] for a in ids) for p, ids in posters.items()}
        if sum(real.values()):
            by = "real sign-ups"
            arms = {p: (float(real[p]), sum(live.spend[a] for a in ids) / 100)
                    for p, ids in posters.items()}  # fmt: skip
        else:
            by = "link clicks"
            arms = {p: (float(sum(live.clicks[a] for a in ids)),
                        sum(live.shown[a] for a in ids) / 1000) for p, ids in posters.items()}
        keys = list(arms)
        chance = dict(zip(keys, p_best([arms[k] for k in keys]), strict=True))
        winners = pick(arms)
        self.lines.append(f"  switch by {by}: " + ", ".join(
            f"poster {p} {arms[p][0]:g} ({chance[p]:.0%} best)" for p in keys)
            + f" -> keep poster {' and '.join(winners)}")  # fmt: skip
        for x in sets:
            if x.get("stage") == 2:
                losers = [str(a["id"]) for a in live.ads_in(x["name"])
                          if str(a["poster"]) not in winners]  # fmt: skip
                await self.pause_ads(x["name"], losers, "lost stage 1")
        self.exp["switched"] = {"at": self.now.isoformat(), "by": by,
                                "winners": [int(w) if w.isdigit() else w for w in winners],
                                "p_best": chance}  # fmt: skip

    async def rebalance(self, stage2_end: datetime) -> None:
        live = self.live
        s2 = [x for x in live.pub["ad_sets"] if x.get("stage") == 2][:2]
        for x in s2:  # in a set with 2 posters, the weaker goes once it is clear
            running = [str(a["id"]) for a in live.ads_in(x["name"]) if live.on(str(a["id"]))]
            if len(running) == 2 and min(live.spend[a] for a in running) >= POSTER_MIN_SPEND:
                p = p_best([(float(live.real[a]), live.spend[a] / 100) for a in running])
                if max(p) >= POSTER_SURE:
                    await self.pause_ads(x["name"], [running[p.index(min(p))]],
                                         "the other poster is ahead")  # fmt: skip
        if len(s2) < 2:
            return
        off = [x["name"] for x in s2 if not live.on(live.set_id[x["name"]], "set")]
        if off:
            self.lines.append(f"  {', '.join(off)} not running (a person paused it?): no "
                              "budget moved")  # fmt: skip
            return
        arm = [(float(sum(live.real[str(a["id"])] for a in live.ads_in(x["name"]))),
                sum(live.spend[str(a["id"])] for a in live.ads_in(x["name"])) / 100)
               for x in s2]  # fmt: skip
        p_a = p_best(arm)[0]
        spent, real = sum(live.spend.values()), sum(live.real.values())
        day = day_budget(spent, real, self.cfg.target_cpa,
                         sum(int(x["daily_budget"]) for x in s2), int(self.exp["spend_cap"]),
                         (stage2_end - self.now) / timedelta(days=1))  # fmt: skip
        if self.cfg.daily_cap > 0:
            day = min(day, self.cfg.daily_cap)
        if day < max(2 * self.minimum, 1):
            for x in s2:
                sid = live.set_id[x["name"]]
                await self.write(sid, f"pause ad set {sid}", {"status": "PAUSED"},
                                 {"status": "ACTIVE", "spent": spent})  # fmt: skip
            self.lines.append(f"  spent {spent / 100:.0f} of the {self.exp['spend_cap'] / 100:.0f}"
                              " spend cap: stage 2 paused")  # fmt: skip
            return
        want = split(p_a, day, minimum=self.minimum)
        moved = False
        for x, new in zip(s2, want, strict=True):
            sid = live.set_id[x["name"]]
            old = int(live.sets[sid].get("daily_budget") or 0)
            if abs(new - old) >= MIN_CHANGE:
                await self.write(sid, f"budget {sid}", {"daily_budget": str(new)},
                                 {"daily_budget": old})  # fmt: skip
                moved = True
        self.lines.append(f"  {s2[0]['name']} {arm[0][0]:g} real for {arm[0][1]:.0f}, "
                          f"{s2[1]['name']} {arm[1][0]:g} real for {arm[1][1]:.0f}: "
                          f"{p_a:.0%} {s2[0]['name']} best -> day {day / 100:.0f} split "
                          f"{want[0] / 100:.0f} / {want[1] / 100:.0f}"
                          + ("" if moved else " (as now)"))  # fmt: skip
        if moved:
            self.exp.setdefault("moves", []).append(
                {"at": self.now.isoformat(), "A": want[0], "B": want[1], "p_a": p_a})


async def step(engine: Engine, settings: Settings, organization_id: int, now: datetime,
               transport: httpx.AsyncBaseTransport | None = None, leads_ok: bool = True
               ) -> list[str]:  # fmt: skip
    """One hourly pass over the company's running experiments (see the module); the
    console lines."""
    lines: list[str] = []
    if not settings.integrations.encryption_key:
        return lines
    conns = {r.id: r for r in await run_in_threadpool(stored, engine, organization_id)
             if r.account_kind == KIND}  # fmt: skip
    for rec, pub in await run_in_threadpool(_running, engine, organization_id):
        lines.append(f"Experiment, campaign {pub.get('campaign_id')}:")
        try:
            await _one(engine, settings, organization_id, rec, pub, now, transport,
                       leads_ok, conns, lines)  # fmt: skip
        except Exception as exc:  # noqa: BLE001 - one bad record never stops the sweep
            log.warning("meta_experiment.failed", extra={"recommendation_id": rec,
                                                         "error": repr(exc)})  # fmt: skip
            lines.append(f"  could not run: {exc!r}")
    return lines


async def _one(engine: Engine, settings: Settings, organization_id: int, rec: int,
               pub: dict[str, Any], now: datetime, transport: httpx.AsyncBaseTransport | None,
               leads_ok: bool, conns: dict[int, Any], lines: list[str]) -> None:  # fmt: skip
    camp, cid = str(pub["campaign_id"]), int(pub["connection_id"])
    s1_end, s2_end = _end(pub["ad_sets"], 1), _end(pub["ad_sets"], 2)
    exp = pub["experiment"]
    if s1_end is None or s2_end is None:
        lines.append("  no stage end times: nothing to decide")
        return
    if now < s1_end:
        lines.append(f"  stage 1 runs until {s1_end.isoformat()}")
        return
    if now >= s2_end:
        lines.append("  the run is over")
        return
    cfg = await run_in_threadpool(ads_settings, engine, cid)
    if cfg is None or cfg.kill or cid not in conns:
        lines.append("  kill switch on (or no ads settings): nothing changed")
        return
    if not leads_ok:
        lines.append("  the lead pull failed this sweep: waiting for the next")
        return
    try:
        async with httpx.AsyncClient(timeout=settings.integrations.timeout,
                                     transport=transport, trust_env=False
                                     ) as client:  # fmt: skip
            token = await token_for(engine, settings.integrations, conns[cid], client)
            if token is None:
                lines.append("  reconnect the Meta account")
                return
            base = _base(settings)
            meta = Meta(client, base, token, engine, organization_id, cid, ACTOR)
            sets = await _all(client, f"{base}/{camp}/adsets", token,
                              {"fields": "id,status,effective_status,daily_budget"})
            ads = await _all(client, f"{base}/{camp}/ads", token,
                             {"fields": "id,adset_id,status,effective_status"})
            rows = await _all(client, f"{base}/{camp}/insights", token, {
                "level": "ad", "date_preset": "maximum",
                "fields": "ad_id,adset_id,spend,impressions,inline_link_clicks"})
            ours = {str(a["id"]) for a in pub["ads"]}
            leads = [x for x in await run_in_threadpool(
                stored_leads, engine, settings, organization_id, cid)
                if str(x.get("ad_id")) in ours]  # fmt: skip
            if leads and not any(exp["area_field"] in (x.get("fields") or {}) for x in leads):
                lines.append(f"  no lead answers '{exp['area_field']}': check the form's "
                             "question key; nothing decided")  # fmt: skip
                return
            real = real_signups(leads, exp["area_field"], exp["outside"])
            live = _Live(pub, sets, ads, rows, real)
            minimum = 0
            if exp["switched"] is not None:
                acct = await meta.call("GET", str(pub["ad_account"]), "minimum budget",
                                       params={"fields": "min_daily_budget"})  # fmt: skip
                minimum = int(acct.get("min_daily_budget") or 0)
            run = _Step(engine, meta, rec, live, cfg, now, minimum, lines)
            if exp["switched"] is None:
                await run.switch()
            else:
                await run.rebalance(s2_end)
    except (PublishError, MetaError, httpx.HTTPError) as exc:
        lines.append(f"  Meta: {exc}")
    await run_in_threadpool(_save_exp, engine, rec, exp)
