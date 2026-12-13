"""What the company should do with its ads now: rule actions from the campaign signals
(the Rules workflow, no model) and the action plan that lists every open
recommendation (``plan_view``).

Rules: each signal that calls for an action gives one recommendation, its words fixed
here and its numbers only those of the signal fact it cites:

* spend rose while conversions did not (``spend_without_results``) -> pause or cut it;
* an ad's CTR or link CTR fell, a significant and practical change -> test new copy;
* a CTR, link CTR or CVR rose, a significant and practical change -> shift budget
  toward it;
* delivery (impressions) fell notably while spend did not -> check fatigue.

Each carries ``key`` (rule, platform, level, entity) so the plan can tell the same
action from one run to the next, and ``target`` (the same, with its campaign) for the
optimizer (meta_apply.py).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, or_, select

from .config import ReasoningSettings, Settings
from .db.models import Recommendation
from .extract.llm import PageReader

RATES = ("ctr", "link_ctr", "cvr")
LABEL = {"ctr": "CTR", "link_ctr": "link CTR", "cvr": "CVR"}


def _rec(rule: str, i: dict[str, Any], fact: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {"facts": [fact["id"]], "rationale": fact["text"], "missing": [],
            "key": f"rules:{rule}:{i['platform']}:{i['entity_level']}:{i['entity_id']}",
            "target": {"platform": i["platform"], "level": i["entity_level"],
                       "id": i["entity_id"], "campaign_id": i["campaign_id"]},
            **fields}  # fmt: skip


def _action(i: dict[str, Any], fact: dict[str, Any], fell: set[tuple[Any, ...]]
            ) -> dict[str, Any] | None:  # fmt: skip
    level, ident, campaign = i["entity_level"], i["entity_id"], i["campaign_id"]
    who = f"{level} {ident}" + (f" (campaign {campaign})" if level != "campaign" else "")
    metric, change = i["metric"], i.get("change")
    if metric == "spend_without_results":
        return _rec("pause", i, fact, title=f"Pause or cut {level} {ident}",
                    problem="Spend rose while conversions did not.",
                    action=f"In Ads Manager, pause {who} or cut its budget, then watch its "
                           "conversions.",
                    direction="decrease", metric="spend", effort="low", risk="low",
                    confidence="medium", needs_experiment=False,
                    measurement=f"conversions and spend of {level} {ident} next period")
    if i.get("status") == "signal" and metric in RATES and change is not None:
        name = LABEL[metric]
        if change < 0 and level == "ad" and metric != "cvr":
            return _rec("copy", i, fact, title=f"New copy for ad {ident}",
                        problem=f"Its {name} fell, a significant change.",
                        action=f"Test new copy against ad {ident} (campaign {campaign}) in a "
                               "Meta A/B test; see the copy suggestions for this ad.",
                        direction="increase", metric="ctr", effort="low", risk="low",
                        confidence="high", needs_experiment=True,
                        measurement=f"{name} of the new ad against ad {ident}")
        if change > 0:
            return _rec("shift", i, fact, title=f"Move budget toward {level} {ident}",
                        problem=f"Its {name} rose, a significant change.",
                        action=f"In campaign {campaign}, shift budget toward {level} {ident} "
                               f"from the weakest {level}.",
                        direction="increase", metric=metric, effort="low", risk="medium",
                        confidence="high", needs_experiment=False,
                        measurement=f"{name} of campaign {campaign}")
    if (metric == "impressions" and i.get("status") == "change" and change is not None
            and change < 0 and (i["platform"], level, ident) not in fell):  # fmt: skip
        return _rec("fatigue", i, fact, title=f"Check fatigue on {level} {ident}",
                    problem="Its delivery fell while its spend did not.",
                    action=f"Check frequency and audience size for {who}; refresh its copy "
                           "if people see it too often.",
                    direction="increase", metric="impressions", effort="medium",
                    risk="low", confidence="medium", needs_experiment=False,
                    measurement=f"impressions and frequency of {level} {ident}")
    return None


def rules_workflow(engine: Engine | None, settings: Settings, reader: PageReader | None,
                   organization_id: int, inputs: dict[str, Any]) -> dict[str, Any]:  # fmt: skip
    """The rule actions the company's signals call for (see the module); no model."""
    from .reasoning import SIGNAL_STATS, signal_facts, unavailable
    from .strategy_facts import number

    items = list((inputs.get("signals") or {}).get("items") or [])
    fell = {(i["platform"], i["entity_level"], i["entity_id"]) for i in items
            if i["metric"] == "spend" and (i.get("change") or 0) < 0}  # fmt: skip
    facts = number(signal_facts({"items": items}))
    recs, used = [], []
    for i, f in zip(items, facts, strict=True):
        if (rec := _action(i, f, fell)) is not None:
            recs.append(rec)
            used.append({**{k: f[k] for k in ("id", "key", "text", "status", "citations")},
                         "stats": {k: f["value"].get(k) for k in SIGNAL_STATS}})
    if not recs:
        out = unavailable("no signal calls for an action")
        return {**out, "recommendations": [], "facts_used": []}
    return {"status": "inferred", "note": None, "facts": [], "hypotheses": [], "missing": [],
            "recommendations": recs, "facts_used": used, "dropped": 0}  # fmt: skip


# --- the action plan ------------------------------------------------------------------------

# Dismissed items of these workflows stay away for ``period_days`` (their keys are stable
# from one run to the next; a model workflow's are not).
SUPPRESSED = ("rules", "copy", "campaign")
SHOWN = ("variants", "test_plan", "brief")


def _item(r: Any) -> dict[str, Any]:
    p = r.payload or {}
    return {"id": r.id, "status": r.status, "workflow": r.workflow, "rank": r.rank,
            "job_id": r.job_id, **{k: p.get(k) for k in (
                "title", "action", "metric", "direction", "effort", "risk", "measurement")},
            "why": [p.get("rationale"), *(f.get("text") for f in r.facts or [])],
            **{k: p[k] for k in SHOWN if k in p}}  # fmt: skip


def plan_view(engine: Engine, organization_id: int, s: ReasoningSettings,
              now: datetime | None = None) -> dict[str, Any]:  # fmt: skip
    """What to do now: every accepted, not yet done recommendation, then the latest
    completed reasoning job's proposed ones (its campaign brief first, then by rank).
    A proposed item whose key is already in progress is left out, and so is a rules or
    copy item a person dismissed in the last ``period_days``."""
    from .analysis import _latest
    from .connect import connections

    now = now or datetime.now(UTC)
    _, done = _latest(engine, organization_id, "reasoning")
    r = Recommendation
    with engine.connect() as conn:
        rows = conn.execute(select(r).where(r.organization_id == organization_id, or_(
            r.status.in_(("accepted", "rejected")),
            r.job_id == (done.id if done is not None else -1)))
            .order_by(r.rank, r.id)).all()  # fmt: skip

    def key(x: Any) -> str | None:
        return (x.payload or {}).get("key")

    doing = [x for x in rows if x.status == "accepted"]
    busy = {key(x) for x in doing if key(x)}
    dismissed = {key(x) for x in rows if x.status == "rejected" and x.workflow in SUPPRESSED
                 and x.decided_at is not None and now - x.decided_at < timedelta(
                     days=s.period_days)}  # fmt: skip
    proposed = [x for x in rows if x.status == "proposed" and done is not None
                and x.job_id == done.id and key(x) not in busy | dismissed]  # fmt: skip
    proposed.sort(key=lambda x: (x.workflow != "campaign", x.rank))
    result = (done.result or {}).get("reasoning") or {} if done is not None else {}
    workflows = result.get("workflows") or {}
    return {"company_id": organization_id, "from_job": done.id if done is not None else None,
            "synced": [{k: c[k] for k in ("account_name", "status", "last_synced_at")}
                       for c in connections(engine, organization_id)
                       if c["account_kind"] == "meta_ad_account"],
            "unavailable": [{"workflow": w, "missing": o.get("missing") or []}
                            for w, o in workflows.items() if o.get("status") == "unavailable"],
            "items": [_item(x) for x in [*doing, *proposed]]}  # fmt: skip
