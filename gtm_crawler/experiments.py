"""From recommendations to experiments and their verdicts: all of it Python.

* ``rank`` orders the reasoning workflows' recommendations by what their cited facts
  show: a significant and practical signal first (BH-adjusted), then the size of its
  effect, the events behind it and the number of facts cited. The model never ranks.
* A recommendation stays ``proposed`` until a person accepts or rejects it (``decide``).
* ``design`` turns an accepted one into an experiment: exactly one control and one
  treatment, each mapped to the campaign, ad group or ad ids that make it up (an id in
  one variant only; a campaign in both only when mapped ad by ad). The baseline is the
  control's own rows over the ``BASELINE_DAYS`` before the start; the sample size per
  variant, expected duration and the effect detectable in that time follow from it. A
  design that needs longer than ``max_days`` is ``underpowered``, not runnable. Only
  proportion metrics are designed (CTR; CVR under click-only, one-per-click counting):
  a ratio has no test to size.
* ``evaluate`` compares treatment with control on the same metric, window and conversion
  definition, after the window and its attribution lag, once both reached the planned
  sample; any mismatch is ``invalid_comparison``.

No code path here, or anywhere, writes to an ad platform: an experiment is a record the
operator sets up by hand.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import Engine, insert, select, update

from . import campaigns
from .config import ReasoningSettings
from .db.models import (
    ConversionDefinition,
    Experiment,
    ExperimentVariant,
    Outcome,
    Recommendation,
    VariantMapping,
)

ALPHA, POWER = 0.05, 0.8
BASELINE_DAYS = 14
STOP_RULE = ("fixed horizon: evaluated once, after the measurement window and its attribution "
             "lag, when both variants reached the planned sample; no early stopping")  # fmt: skip
OBSERVATIONAL = ("an observational comparison (not randomised): the difference is reported, "
                 "no causal verdict")  # fmt: skip


class ExperimentError(ValueError):
    pass


# --- ranking ------------------------------------------------------------------------------


def score(rec: dict[str, Any], used: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """What a recommendation's cited facts show, from their computed statistics only."""
    stats = [used[i]["stats"] for i in rec["facts"] if i in used and used[i].get("stats")]
    signals = [s for s in stats if s.get("status") == "signal"]
    best = max(signals, key=lambda s: (1 - s["p_adjusted"], abs(s["change"] or 0)),
               default=None)  # fmt: skip
    events = [min(c[0] for c in s["counts"].values()) for s in signals if s.get("counts")]
    return {"signal": best is not None,
            "significance": round(1 - best["p_adjusted"], 6) if best else 0.0,
            "effect": round(abs(best["change"] or 0), 6) if best else 0.0,
            "volume": int(max(events, default=0)),
            "evidence": len({i for i in rec["facts"] if i in used})}  # fmt: skip


LEVEL = {"low": 0, "medium": 1, "high": 2}


def rank(outputs: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Every inferred workflow's recommendations, best first, each with its score.
    Deterministic: on equal evidence the lower effort, then the lower risk, goes first;
    then workflow, then action."""
    out = []
    for workflow, o in outputs.items():
        if o.get("status") != "inferred":
            continue
        used = {f["id"]: f for f in o.get("facts_used") or []}
        for rec in o.get("recommendations") or []:
            out.append({"workflow": workflow, "payload": rec, "score": score(rec, used),
                        "facts": [used[i] for i in rec["facts"] if i in used]})  # fmt: skip
    def order(r: dict[str, Any]) -> tuple[Any, ...]:
        s, p = r["score"], r["payload"]
        return (-s["signal"], -s["significance"], -s["effect"], -s["volume"], -s["evidence"],
                LEVEL.get(p.get("effort"), 3), LEVEL.get(p.get("risk"), 3), r["workflow"],
                p["action"])

    out.sort(key=order)
    return [{**r, "rank": n} for n, r in enumerate(out, 1)]


def store(engine: Engine, organization_id: int, job_id: int,
          ranked: list[dict[str, Any]]) -> list[int]:  # fmt: skip
    """Store a job's ranked recommendations, all ``proposed``."""
    if not ranked:
        return []
    with engine.begin() as conn:
        return list(conn.execute(insert(Recommendation).returning(Recommendation.id), [
            {"organization_id": organization_id, "job_id": job_id, "workflow": r["workflow"],
             "rank": r["rank"], "payload": r["payload"], "facts": r["facts"],
             "score": r["score"]} for r in ranked]).scalars())  # fmt: skip


def decide(engine: Engine, organization_id: int, recommendation_id: int,
           status: Literal["accepted", "rejected", "done"], decided_by: str
           ) -> dict[str, Any]:  # fmt: skip
    """A person accepts or rejects a proposed recommendation, or marks an accepted one
    done; nothing else changes."""
    if status not in ("accepted", "rejected", "done"):
        raise ExperimentError("a decision is accepted, rejected or done")
    if not decided_by.strip():
        raise ExperimentError("a decision needs who made it")
    before = "accepted" if status == "done" else "proposed"
    r = Recommendation
    with engine.begin() as conn:
        row = conn.execute(update(r).where(
            r.id == recommendation_id, r.organization_id == organization_id,
            r.status == before).values(status=status, decided_by=decided_by.strip(),
                                       decided_at=datetime.now(UTC))
            .returning(r.id, r.status, r.decided_by, r.decided_at)).one_or_none()  # fmt: skip
    if row is None:
        raise ExperimentError(f"no {before} recommendation {recommendation_id}")
    return dict(row._mapping)


# --- design ---------------------------------------------------------------------------------


class MappingIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    platform: str = Field(min_length=1)
    campaign_id: str = Field(min_length=1)
    ad_group_id: str = ""
    ad_id: str = ""
    creative_id: str | None = None


class VariantIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["control", "treatment"]
    name: str = Field(min_length=1, max_length=200)
    allocation_share: float = Field(gt=0, le=1)
    mappings: list[MappingIn] = Field(min_length=1)


class DesignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    primary_metric: Literal["ctr", "cvr"]
    conversion_definition_id: int | None = None
    measure_start: date
    max_days: int | None = Field(default=None, gt=0, le=365)
    variants: list[VariantIn]
    # How control and treatment were assigned. "none": an observational comparison,
    # which never gets a causal verdict.
    randomisation: Literal["platform_split_test", "random_holdout", "none"]
    randomisation_source: str = Field(default="", max_length=300)
    audience_overlap_policy: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def _source(self) -> DesignIn:
        if self.randomisation != "none" and not self.randomisation_source.strip():
            raise ValueError("a randomised experiment names what randomised it "
                             "(randomisation_source)")  # fmt: skip
        return self


def _key(m: MappingIn | dict[str, Any]) -> tuple[str, str, str, str]:
    g = m.get if isinstance(m, dict) else lambda k: getattr(m, k)
    return (str(g("platform")).lower(), str(g("campaign_id")), str(g("ad_group_id") or ""),
            str(g("ad_id") or ""))  # fmt: skip


def check_variants(variants: list[VariantIn]) -> None:
    """Exactly one control and one treatment, and no id in both."""
    roles = sorted(v.role for v in variants)
    if roles != ["control", "treatment"]:
        raise ExperimentError(f"an experiment has exactly one control and one treatment "
                              f"(got {roles or 'none'})")  # fmt: skip
    if sum(v.allocation_share for v in variants) > 1 + 1e-9:
        raise ExperimentError("allocation shares add up to more than 1")
    control, treatment = (next(v for v in variants if v.role == r) for r in roles)
    a, b = {_key(m) for m in control.mappings}, {_key(m) for m in treatment.mappings}
    if a & b:
        raise ExperimentError(f"mapped to both variants: {sorted(a & b)[0]}")
    for k in a:  # one id containing another: a campaign in one, its ad in the other
        for other in b:
            if k[:2] == other[:2] and not (k[3] and other[3]):
                raise ExperimentError("a campaign in both variants must be mapped ad by ad: "
                                      f"{k} and {other} overlap")  # fmt: skip


def matches(row: dict[str, Any], mappings: list[Any]) -> bool:
    """Whether a campaign row belongs to one of ``mappings`` (an empty ad group or ad id in
    a mapping covers all of them)."""
    k = _key(row)
    return any(k[:2] == m[:2] and m[2] in ("", k[2]) and m[3] in ("", k[3])
               for m in map(_key, mappings))  # fmt: skip


def _definition(engine: Engine, organization_id: int, def_id: int | None) -> dict[str, Any] | None:
    if def_id is None:
        return None
    d = ConversionDefinition
    with engine.connect() as conn:
        row = conn.execute(select(d).where(d.id == def_id, d.organization_id == organization_id)
                           ).one_or_none()  # fmt: skip
    if row is None:
        raise ExperimentError(f"no conversion definition {def_id} for this company")
    return {c: getattr(row, c) for c in ("id", "counting", "includes_view_through",
                                          "click_window_days", "view_window_days",
                                          "event_name")}  # fmt: skip


def baseline(rows: list[dict[str, Any]], mappings: list[Any], metric: str, start: date,
             def_id: int | None) -> dict[str, Any] | None:  # fmt: skip
    """The control's metric over the ``BASELINE_DAYS`` before ``start``, its daily volume
    (the metric's denominator a day) and the days seen; None without every day."""
    first = start - timedelta(days=BASELINE_DAYS)
    mine = [r for r in rows if first <= r["day"] < start and matches(r, mappings)
            and (metric == "ctr" or r["conversion_definition_id"] == def_id)]  # fmt: skip
    days = {r["day"] for r in mine}
    if len(days) < BASELINE_DAYS:
        return None
    t = campaigns._sum(mine)
    num, den = campaigns.METRICS[metric][:2]
    if t[num] is None or not t[den]:
        return None
    return {"rate": t[num] / t[den], "daily": t[den] / BASELINE_DAYS, "days": len(days),
            "from": str(first), "to": str(start - timedelta(days=1))}  # fmt: skip


def design(engine: Engine, organization_id: int, recommendation_id: int, spec: dict[str, Any],
           s: ReasoningSettings) -> dict[str, Any]:  # fmt: skip
    """Design and store the experiment of an accepted recommendation (see the module)."""
    try:
        d = DesignIn.model_validate(spec)
    except ValidationError as exc:
        raise ExperimentError(f"invalid design: {exc}") from exc
    check_variants(d.variants)
    r = Recommendation
    with engine.connect() as conn:
        rec = conn.execute(select(r).where(r.id == recommendation_id,
                                           r.organization_id == organization_id)
                           ).one_or_none()  # fmt: skip
    if rec is None or rec.status != "accepted":
        raise ExperimentError("only a recommendation a person accepted becomes an experiment")
    definition = _definition(engine, organization_id, d.conversion_definition_id)
    cvr_tested = definition is not None and campaigns.metric_kind("cvr", definition) == "proportion"
    if d.primary_metric == "cvr" and not cvr_tested:
        raise ExperimentError("CVR is tested only under one-per-click, click-only counting: "
                              "give such a conversion definition, or test CTR")  # fmt: skip
    control = next(v for v in d.variants if v.role == "control")
    base = baseline(campaigns.rows(engine, organization_id), control.mappings, d.primary_metric,
                    d.measure_start, d.conversion_definition_id)  # fmt: skip
    if base is None or not 0 < base["rate"] < 1:
        raise ExperimentError(f"no baseline: the control needs {BASELINE_DAYS} days of imported "
                              f"rows for {d.primary_metric.upper()} before the start")  # fmt: skip
    max_days = d.max_days or s.max_experiment_days
    mde = s.min_relative_effect
    n = campaigns.sample_size(base["rate"], mde, ALPHA, POWER)
    duration = math.ceil(n / base["daily"]) if base["daily"] else math.inf
    planned = int(min(duration, max_days))
    detectable = campaigns.mde_at(base["rate"], int(base["daily"] * planned), ALPHA, POWER)
    status = "designed" if duration <= max_days else "underpowered"
    # A conversion counts until its latest window closes (view-through included, should a
    # tested metric ever allow one).
    lag = max(definition["click_window_days"], definition["view_window_days"]
              if definition["includes_view_through"] else 0) \
        if d.primary_metric == "cvr" and definition else 0  # fmt: skip
    payload = rec.payload
    direction = {"increase": "rise", "decrease": "fall", "hold": "hold"}[payload["direction"]]
    hypothesis = (f"If we {payload['action'][:1].lower()}{payload['action'][1:].rstrip('.')}, "
                  f"{d.primary_metric.upper()} will {direction} by at least {mde:.0%} against "
                  "the control.")  # fmt: skip
    plan = {"baseline": base, "direction": direction,
            "expected_days": None if duration == math.inf else duration,
            "detectable_at_planned_days": None if detectable == math.inf else detectable,
            "test": "two-proportion z-test (pooled, two-sided)",
            "randomisation": d.randomisation, "randomised": d.randomisation != "none",
            "randomisation_source": d.randomisation_source.strip(),
            "audience_overlap_policy": d.audience_overlap_policy.strip(),
            "assumptions": "independent trials; n·p and n·(1-p) >= 10 per variant; fixed "
                           "horizon; equal daily volume in both variants"}  # fmt: skip
    with engine.begin() as conn:
        exp_id = conn.execute(insert(Experiment).values(
            organization_id=organization_id, recommendation_id=recommendation_id,
            hypothesis=hypothesis, primary_metric=d.primary_metric, metric_kind="proportion",
            conversion_definition_id=d.conversion_definition_id, alpha=ALPHA, power=POWER,
            mde=mde, baseline=base["rate"], min_sample_per_variant=n,
            measure_start=d.measure_start,
            measure_end=d.measure_start + timedelta(days=planned - 1),
            attribution_lag_days=lag, max_days=max_days, stop_rule=STOP_RULE, design=plan,
            status=status).returning(Experiment.id)).scalar_one()  # fmt: skip
        for v in d.variants:
            vid = conn.execute(insert(ExperimentVariant).values(
                experiment_id=exp_id, role=v.role, name=v.name,
                allocation_share=v.allocation_share).returning(ExperimentVariant.id)
            ).scalar_one()  # fmt: skip
            conn.execute(insert(VariantMapping), [
                {"variant_id": vid, "experiment_id": exp_id, **m.model_dump()}
                for m in v.mappings])  # fmt: skip
    return experiment_view(engine, organization_id, exp_id)


def experiment_view(engine: Engine, organization_id: int, experiment_id: int) -> dict[str, Any]:
    """One of the company's experiments with its variants and mappings."""
    with engine.connect() as conn:
        exp = conn.execute(select(Experiment).where(
            Experiment.id == experiment_id, Experiment.organization_id == organization_id)
        ).one_or_none()  # fmt: skip
        if exp is None:
            raise ExperimentError(f"no experiment {experiment_id}")
        variants = conn.execute(select(ExperimentVariant).where(
            ExperimentVariant.experiment_id == experiment_id)
            .order_by(ExperimentVariant.role)).all()  # fmt: skip
        maps = conn.execute(select(VariantMapping).where(
            VariantMapping.experiment_id == experiment_id)
            .order_by(VariantMapping.id)).all()  # fmt: skip
    cols = [c.name for c in Experiment.__table__.columns]
    out = {c: getattr(exp, c) for c in cols}
    out["variants"] = [{"id": v.id, "role": v.role, "name": v.name,
                        "allocation_share": v.allocation_share,
                        "mappings": [{k: getattr(m, k) for k in ("platform", "campaign_id",
                                     "ad_group_id", "ad_id", "creative_id")}
                                     for m in maps if m.variant_id == v.id]}
                       for v in variants]  # fmt: skip
    return out


# --- outcomes and evaluation ------------------------------------------------------------


class OutcomeIn(BaseModel):
    """A variant's result the operator imports (when the rows are not imported)."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["control", "treatment"]
    metric: Literal["ctr", "cvr"]
    numerator: int = Field(ge=0)
    denominator: int = Field(gt=0)
    window_start: date
    window_end: date
    conversion_definition_id: int | None = None
    source: str = Field(min_length=1, max_length=200)


def import_outcome(engine: Engine, organization_id: int, experiment_id: int,
                   data: dict[str, Any]) -> int:  # fmt: skip
    """Store one imported outcome row for a variant of the company's experiment; it is
    compared only if its metric, window and definition are the experiment's."""
    try:
        o = OutcomeIn.model_validate(data)
    except ValidationError as exc:
        raise ExperimentError(f"invalid outcome: {exc}") from exc
    if o.numerator > o.denominator:
        raise ExperimentError("an outcome's events cannot exceed its trials")
    exp = experiment_view(engine, organization_id, experiment_id)
    variant = next(v for v in exp["variants"] if v["role"] == o.role)
    with engine.begin() as conn:
        return int(conn.execute(insert(Outcome).values(
            experiment_id=experiment_id, variant_id=variant["id"], metric=o.metric,
            numerator=o.numerator, denominator=o.denominator,
            value=o.numerator / o.denominator, window_start=o.window_start,
            window_end=o.window_end, conversion_definition_id=o.conversion_definition_id,
            source=f"import:{o.source}").returning(Outcome.id)).scalar_one())  # fmt: skip


def _measured(exp: dict[str, Any], rows: list[dict[str, Any]], role: str
              ) -> dict[str, Any] | None:  # fmt: skip
    """A variant's events and trials from its mapped rows inside the window, under the
    experiment's definition; None without a row."""
    v = next(x for x in exp["variants"] if x["role"] == role)
    num, den = campaigns.METRICS[exp["primary_metric"]][:2]
    mine = [r for r in rows if exp["measure_start"] <= r["day"] <= exp["measure_end"]
            and matches(r, v["mappings"])
            and (exp["primary_metric"] == "ctr"
                 or r["conversion_definition_id"] == exp["conversion_definition_id"])]  # fmt: skip
    if not mine:
        return None
    t = campaigns._sum(mine)
    if t[num] is None or not t[den]:
        return None
    return {"variant_id": v["id"], "numerator": t[num], "denominator": t[den],
            "source": "computed"}  # fmt: skip


def _imported(engine: Engine, exp: dict[str, Any], role: str
              ) -> tuple[dict[str, Any] | None, str | None]:  # fmt: skip
    """The variant's imported outcome, or why it cannot be compared."""
    v = next(x for x in exp["variants"] if x["role"] == role)
    with engine.connect() as conn:
        got = conn.execute(select(Outcome).where(
            Outcome.variant_id == v["id"], Outcome.source.like("import:%"))
            .order_by(Outcome.id.desc()).limit(1)).one_or_none()  # fmt: skip
    if got is None:
        return None, None
    if got.metric != exp["primary_metric"]:
        return None, (f"{role}: imported {got.metric}, the experiment measures "
                      f"{exp['primary_metric']}")  # fmt: skip
    if (got.window_start, got.window_end) != (exp["measure_start"], exp["measure_end"]):
        return None, f"{role}: imported for another window"
    if got.conversion_definition_id != exp["conversion_definition_id"]:
        return None, f"{role}: imported under another conversion definition"
    return {"variant_id": v["id"], "numerator": got.numerator,
            "denominator": got.denominator, "source": got.source}, None  # fmt: skip


def evaluate(engine: Engine, organization_id: int, experiment_id: int,
             today: date | None = None) -> dict[str, Any]:  # fmt: skip
    """The experiment's verdict (stored once it is final): pending until the window and
    its attribution lag are over and both variants reached the planned sample; past
    ``max_days`` without it, inconclusive; any mismatch, invalid_comparison."""
    today = today or date.today()
    exp = experiment_view(engine, organization_id, experiment_id)
    if exp["status"] == "evaluated":
        return exp
    ready = exp["measure_end"] + timedelta(days=exp["attribution_lag_days"])
    if today <= ready:
        return {**exp, "verdict": "pending", "note": f"evaluated after {ready}"}
    rows = campaigns.rows(engine, organization_id, exp["measure_start"])
    found: dict[str, dict[str, Any] | None] = {}
    why: list[str] = []
    if any(exp["measure_start"] <= r["day"] <= exp["measure_end"]
           and all(matches(r, v["mappings"]) for v in exp["variants"]) for r in rows):  # fmt: skip
        why.append("a row belongs to both variants")
    for role in ("control", "treatment"):
        found[role] = _measured(exp, rows, role)
        if found[role] is None:
            found[role], problem = _imported(engine, exp, role)
            why += [problem] if problem else []
            if found[role] is None and not problem:
                why.append(f"no data for the {role}")
    if why:
        return _store_verdict(engine, exp, "invalid_comparison", {"why": why}, found)
    c, t = found["control"], found["treatment"]
    assert c is not None and t is not None
    if min(c["denominator"], t["denominator"]) < (exp["min_sample_per_variant"] or 0):
        if today > exp["measure_start"] + timedelta(days=exp["max_days"]):
            return _store_verdict(engine, exp, "inconclusive",
                                  {"why": ["the planned sample was not reached in max_days"]},
                                  found)  # fmt: skip
        return {**exp, "verdict": "pending", "note": "the planned sample is not reached yet"}
    test = campaigns.two_proportion(int(c["numerator"]), int(c["denominator"]),
                                    int(t["numerator"]), int(t["denominator"]))  # fmt: skip
    pc, pt = c["numerator"] / c["denominator"], t["numerator"] / t["denominator"]
    lift = (pt - pc) / pc if pc else None
    result = {"test": test, "control_rate": pc, "treatment_rate": pt, "lift": lift,
              "practical_threshold": exp["mde"],
              "caveat": "only an experiment's comparison supports a causal claim"}  # fmt: skip
    rise = exp["design"].get("direction", "rise") != "fall"
    # A design that did not record randomisation is not taken as randomised.
    result["causal"] = exp["design"].get("randomised") is True
    if not result["causal"]:
        verdict = "inconclusive"
        result["why"] = [OBSERVATIONAL]
    elif test["status"] != "tested" or lift is None:
        verdict = "inconclusive"
    elif test["p_value"] < exp["alpha"] and abs(lift) >= exp["mde"]:
        verdict = "win" if (lift > 0) == rise else "loss"
    else:
        verdict = "inconclusive"
    return _store_verdict(engine, exp, verdict, result, found)


def _store_verdict(engine: Engine, exp: dict[str, Any], verdict: str, result: dict[str, Any],
                   found: dict[str, dict[str, Any] | None]) -> dict[str, Any]:  # fmt: skip
    test = result.get("test") or {}
    with engine.begin() as conn:
        conn.execute(update(Experiment).where(Experiment.id == exp["id"]).values(
            status="evaluated", verdict=verdict, diff=test.get("diff"),
            # What it teaches stays provisional until a person validates it; an invalid
            # comparison teaches nothing.
            learning_status=None if verdict == "invalid_comparison" else "provisional",
            ci_low=test.get("ci_low"), ci_high=test.get("ci_high"),
            p_value=test.get("p_value"), evaluation=result))  # fmt: skip
        for o in found.values():
            if o is not None and o["source"] == "computed":
                conn.execute(insert(Outcome).values(
                    experiment_id=exp["id"], variant_id=o["variant_id"],
                    metric=exp["primary_metric"], numerator=o["numerator"],
                    denominator=o["denominator"], value=o["numerator"] / o["denominator"],
                    window_start=exp["measure_start"], window_end=exp["measure_end"],
                    conversion_definition_id=exp["conversion_definition_id"],
                    source="computed"))  # fmt: skip
    return experiment_view(engine, exp["organization_id"], exp["id"])


class LearningIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    status: Literal["validated", "deprecated"]
    decided_by: str = Field(min_length=1, max_length=200)
    confounders: list[str] = Field(default_factory=list, max_length=20)


def learn(engine: Engine, organization_id: int, experiment_id: int,
          data: dict[str, Any]) -> dict[str, Any]:  # fmt: skip
    """A person validates what an evaluated experiment teaches (from provisional) or
    retires it (deprecated, from provisional or validated), noting what may have
    confounded it. A deprecated result is no longer given to the reasoning workflows."""
    try:
        d = LearningIn.model_validate(data)
    except ValidationError as exc:
        raise ExperimentError(f"invalid learning decision: {exc}") from exc
    allowed = ("provisional",) if d.status == "validated" else ("provisional", "validated")
    e = Experiment
    with engine.begin() as conn:
        row = conn.execute(update(e).where(
            e.id == experiment_id, e.organization_id == organization_id,
            e.learning_status.in_(allowed)).values(
                learning_status=d.status, learning_decided_by=d.decided_by,
                confounders=d.confounders).returning(e.id)).one_or_none()  # fmt: skip
    if row is None:
        raise ExperimentError(f"no experiment {experiment_id} with a {' or '.join(allowed)} "
                              "result")  # fmt: skip
    return experiment_view(engine, organization_id, experiment_id)


def experiments_of(engine: Engine, organization_id: int) -> list[dict[str, Any]]:
    """The company's experiments, oldest first."""
    with engine.connect() as conn:
        found = list(conn.execute(select(Experiment.id).where(
            Experiment.organization_id == organization_id).order_by(Experiment.id)
        ).scalars())  # fmt: skip
    return [experiment_view(engine, organization_id, i) for i in found]
