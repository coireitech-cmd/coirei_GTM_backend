"""Where a company is on the way from its URL to its GTM strategy, computed from the
latest job of each kind (the thin chain keeps no state of its own).

Two steps are the user's: confirming the profile (then starting discovery) and
approving competitors (then starting the analysis). After the analysis the worker
queues the voice of customer, the strategy and its reasoning on its own (``worker.chain``).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import Engine, select

from .analysis import approved_count
from .db.models import CrawlJob

STEPS = ("crawl", "confirm_profile", "discovery", "approve_competitors", "analysis", "voc",
         "strategy", "reasoning")  # fmt: skip
GATES = {
    "confirm_profile": "confirm the business profile, then start discovery "
                       "(POST /v1/companies/{id}/competitors/discover)",
    "approve_competitors": "approve competitors, then start the analysis "
                           "(POST /v1/companies/{id}/competitors/analyse)",
}  # fmt: skip
START = {
    "crawl": "enter the company's URL (POST /v1/crawls)",
    "voc": "start VoC (POST /v1/companies/{id}/voice)",
    "strategy": "regenerate strategy (POST /v1/companies/{id}/strategy)",
    "reasoning": "run the reasoning (POST /v1/companies/{id}/reasoning)",
}
KINDS = ("crawl", "discovery", "analysis", "voc", "strategy", "reasoning")  # steps that are jobs
Latest = dict[str, tuple[int, str] | None]


def _state(job: tuple[int, str] | None) -> str:
    if job is None:
        return "not_started"
    status = job[1]
    if status == "completed":
        return "done"
    if status in ("failed", "cancelled"):
        return "failed"
    return "waiting_user" if status == "paused" else "running"


def _id(job: tuple[int, str] | None) -> int:
    return job[0] if job is not None else 0


def steps_of(latest: Latest, approved: int) -> list[dict[str, Any]]:
    """Each step's state (done, running, waiting_user, failed, not_started) and job.

    ``latest`` holds the latest (job id, status) of each kind; ``crawl`` is the latest
    crawl or refresh. A step whose job is older than the step it follows has not run
    for what is there now: not started."""
    crawl, disc, ana, voc, strat, why = (latest.get(k) for k in KINDS)
    out: dict[str, tuple[str, tuple[int, str] | None]] = {"crawl": (_state(crawl), crawl)}
    newer = disc is not None and _id(disc) > _id(crawl)
    confirm = "not_started" if out["crawl"][0] != "done" else ("done" if newer else
                                                                "waiting_user")  # fmt: skip
    out["confirm_profile"] = (confirm, None)
    out["discovery"] = (_state(disc) if confirm == "done" else "not_started", disc)
    approve = "not_started"
    if out["discovery"][0] == "done":
        analysed = ana is not None and _id(ana) > _id(disc)
        approve = "done" if analysed and approved > 0 else "waiting_user"
    out["approve_competitors"] = (approve, None)
    out["analysis"] = (_state(ana) if approve == "done" else "not_started", ana)
    ready = out["analysis"][0] == "done"
    out["voc"] = (_state(voc) if ready and _id(voc) > _id(ana) else "not_started", voc)
    after = _id(voc) if out["voc"][0] == "done" else _id(ana)
    out["strategy"] = (_state(strat) if ready and _id(strat) > after else "not_started", strat)
    planned = out["strategy"][0] == "done"
    out["reasoning"] = (_state(why) if planned and _id(why) > _id(strat) else "not_started", why)
    steps = []
    for k in STEPS:
        state, job = out[k]
        steps.append({"step": k, "state": state, "job_id": job[0] if job else None})
    return steps


def next_action(steps: list[dict[str, Any]]) -> str | None:
    """What to do next, for the first step not done ({id}: the company); None at the end."""
    s = next((s for s in steps if s["state"] != "done"), None)
    if s is None:
        return None
    step, st = s["step"], s["state"]
    if st == "running":
        return f"wait: {step} is running"
    if step in GATES:
        return GATES[step]
    if st == "waiting_user":  # a paused job
        return f"resume {step} (POST /v1/crawls/{s['job_id']}/resume)"
    if step in START:
        return START[step]
    return f"{step} failed: start it again"


def progress(engine: Engine, organization_id: int) -> dict[str, Any]:
    """The company's steps from URL to strategy and what to do next."""
    with engine.connect() as conn:
        rows = conn.execute(
            select(CrawlJob.kind, CrawlJob.id, CrawlJob.status)
            .where(CrawlJob.organization_id == organization_id).order_by(CrawlJob.id.desc())
        ).all()  # fmt: skip
    latest: Latest = {}
    for kind, job_id, status in rows:
        latest.setdefault("crawl" if kind in ("crawl", "refresh") else kind, (job_id, status))
    steps = steps_of(latest, approved_count(engine, organization_id))
    action = next_action(steps)
    if action is not None:
        action = action.replace("{id}", str(organization_id))
    return {"company_id": organization_id, "steps": steps, "next_action": action}
