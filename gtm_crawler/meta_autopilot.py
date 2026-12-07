"""Meta autopilot: the latest campaign brief, from the analysis to running ads, with no
person in between (design: docs/superpowers/specs/2026-12-03-meta-autopilot-design.md).

After each reasoning job, for every Meta ad account of the company with ``autopilot``
on: the brief's copy is checked again (Meta's limits and calls to action, no
placeholder, no promised outcome; a failing variant is dropped), the brief is accepted
by ``autopilot``, posters are taken from ``poster_dir``, the campaign is published
(paused) and turned on. The daily budget is the monthly one / 30, never over
``daily_cap``. While a campaign of ours runs on the account nothing new is published
(the optimizer changes it instead). What happened is kept on the brief
(``payload.autopilot``). It never raises into the worker.

``compare`` splits the account's synced results into our campaigns and theirs.
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import Engine, select, update

from . import campaigns, creatives, experiments
from .adcopy import META_CTAS, META_LIMITS, PLACEHOLDER, TEXTS, promises
from .config import Settings
from .connect import stored
from .db.models import CreativeAsset, Recommendation
from .meta_ads import KIND
from .meta_api import PublishError
from .meta_publish import ads_settings, publish
from .meta_run import _published, activate
from .rawstore import make_rawstore

log = logging.getLogger(__name__)

ACTOR = "autopilot"
DAYS_A_MONTH = 30
IMAGES = (".jpg", ".jpeg", ".png")
_WORDS = re.compile(r"[a-z0-9]+")


def _why_not(v: dict[str, Any]) -> str | None:
    """Why a variant may not run, or None."""
    for k in TEXTS:
        text = str(v.get(k) or "")
        if len(text) > META_LIMITS[k]:
            return f"{k} over {META_LIMITS[k]} characters"
        if PLACEHOLDER.search(text):
            return f"a placeholder in the {k}"
        if promises(text):
            return f"the {k} promises an outcome"
    if not v.get("headline") or not v.get("primary_text"):
        return "no headline or text"
    if str(v.get("cta") or "").upper() not in META_CTAS:
        return f"call to action {v.get('cta')} is not Meta's"
    return None


def clean_brief(brief: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    """The brief with only the variants that may run (an ad set with none dropped), and
    why each dropped one was; None when nothing is left."""
    why: list[str] = []
    sets = []
    for s in brief.get("ad_sets") or []:
        kept = []
        for n, v in enumerate(s.get("variants") or [], 1):
            reason = _why_not(v)
            if reason:
                why.append(f"{s.get('name')} #{n}: {reason}")
            else:
                kept.append({**v, "cta": str(v["cta"]).upper()})
        if kept:
            sets.append({**s, "variants": kept})
        else:
            why.append(f"{s.get('name')}: no variant left")
    if not sets:
        return None, why
    names = [s["name"] for s in sets]
    first = brief.get("test_first") if brief.get("test_first") in names else names[0]
    return {**brief, "ad_sets": sets, "test_first": first}, why


def _words(text: str) -> set[str]:
    return set(_WORDS.findall(text.lower().replace("_", " ")))


def match_posters(names: list[str], files: list[str]) -> dict[str, str]:
    """Each ad set's poster: the file whose name shares the most words with the ad set's
    (``it-courses.jpg`` for "IT courses Tambaram"); the others get the files no ad set
    matched, in turn, then all files in turn. Empty when there is no file."""
    if not files:
        return {}
    files = sorted(files)
    out: dict[str, str] = {}
    for name in names:
        score = {f: len(_words(name) & _words(Path(f).stem)) for f in files}
        best = max(files, key=lambda f: score[f])
        if score[best]:
            out[name] = best
    spare = [f for f in files if f not in out.values()] or files
    for i, name in enumerate(n for n in names if n not in out):
        out[name] = spare[i % len(spare)]
    return out


def ingest(engine: Engine, settings: Settings, organization_id: int, folder: Path
           ) -> tuple[dict[str, int], list[str]]:  # fmt: skip
    """The folder's JPEG and PNG files as the company's creative assets (each file once,
    by content): file name to asset id, and why any file was left out."""
    a = CreativeAsset
    with engine.connect() as c:
        have = {r.digest: r.id for r in c.execute(select(a.id, a.digest).where(
            a.organization_id == organization_id))}  # fmt: skip
    raw = make_rawstore(settings.rawstore)
    out: dict[str, int] = {}
    why: list[str] = []
    for f in sorted(p for p in folder.iterdir() if p.suffix.lower() in IMAGES and p.is_file()):
        data = f.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest in have:
            out[f.name] = have[digest]
            continue
        try:
            got = creatives.add(engine, raw, organization_id, f.name, data)
        except creatives.CreativeError as exc:
            why.append(f"{f.name}: {exc}")
            continue
        have[digest] = out[f.name] = got["id"]
    return out, why


def _brief_row(engine: Engine, organization_id: int) -> Any:
    """The latest campaign brief not yet published, if it is still open."""
    r = Recommendation
    with engine.connect() as c:
        row = c.execute(select(r.id, r.status, r.payload).where(
            r.organization_id == organization_id, r.workflow == "campaign")
            .order_by(r.id.desc()).limit(1)).first()  # fmt: skip
    if row is None or not (row.payload or {}).get("brief") or row.payload.get("published"):
        return None
    return row if row.status in ("proposed", "accepted") else None


def _note(engine: Engine, recommendation_id: int, record: dict[str, Any],
          brief: dict[str, Any] | None = None) -> None:  # fmt: skip
    r = Recommendation
    with engine.begin() as c:
        payload = dict(c.execute(select(r.payload).where(r.id == recommendation_id)
                                 .with_for_update()).scalar_one())  # fmt: skip
        if brief is not None and brief != payload["brief"]:
            payload.setdefault("brief_original", payload["brief"])
            payload["brief"] = brief
        payload["autopilot"] = record
        c.execute(update(r).where(r.id == recommendation_id).values(payload=payload))


async def _account(engine: Engine, settings: Settings, organization_id: int, cid: int,
                   cfg: Any, transport: httpx.AsyncBaseTransport | None,
                   now: datetime) -> dict[str, Any]:  # fmt: skip
    out: dict[str, Any] = {"connection_id": cid, "recommendation_id": None, "steps": [],
                           "note": None}  # fmt: skip
    if cfg.kill:
        return {**out, "note": "kill switch on"}
    if cfg.monthly_budget <= 0 or cfg.daily_cap <= 0:
        return {**out, "note": "set monthly_budget and daily_cap first"}
    ours = [(i, p) for i, p in _published(engine, organization_id)
            if p.get("connection_id") == cid]  # fmt: skip
    if any(p.get("status") == "ACTIVE" for _, p in ours):
        return {**out, "note": "a campaign of ours is running: the optimizer changes it"}
    waiting = [i for i, p in ours if p.get("status") == "PAUSED" and p.get("campaign_id")
               and not p.get("activated_at") and not p.get("killed_at")]  # fmt: skip
    if waiting:  # published before, its turning on failed
        out["recommendation_id"] = waiting[-1]
        await activate(engine, settings, organization_id, waiting[-1], transport)
        out["steps"].append("activated")
        return out
    row = _brief_row(engine, organization_id)
    if row is None:
        return {**out, "note": "no new campaign brief"}
    rec = out["recommendation_id"] = row.id
    record = {"at": now.isoformat(), "connection_id": cid, "steps": out["steps"],
              "dropped": [], "note": None}  # fmt: skip
    try:
        brief, record["dropped"] = clean_brief(row.payload["brief"])
        if brief is None:
            raise PublishError("no ad in the brief may run")
        out["steps"].append("checked")
        if row.status == "proposed":
            experiments.decide(engine, organization_id, rec, "accepted", ACTOR)
        out["steps"].append("accepted")
        _note(engine, rec, record, brief)
        folder = Path(cfg.poster_dir or "")
        if not cfg.poster_dir or not folder.is_dir():
            raise PublishError(f"no poster folder {cfg.poster_dir!r}")
        files, record["poster_problems"] = ingest(engine, settings, organization_id, folder)
        chosen = match_posters([s["name"] for s in brief["ad_sets"]], list(files))
        if not chosen:
            raise PublishError(f"no usable JPEG or PNG in {folder}")
        record["posters"] = chosen
        out["steps"].append("posters")
        budget = min(cfg.monthly_budget // DAYS_A_MONTH, cfg.daily_cap)
        await publish(engine, settings, organization_id, rec, cid, budget,
                      {n: files[f] for n, f in chosen.items()}, transport)  # fmt: skip
        out["steps"].append("published")
        await activate(engine, settings, organization_id, rec, transport)
        out["steps"].append("activated")
    except (PublishError, experiments.ExperimentError, OSError) as exc:
        out["note"] = record["note"] = str(exc)[:500]
    _note(engine, rec, {**record, "steps": out["steps"]})
    return out


async def run_company(engine: Engine, settings: Settings, organization_id: int,
                      transport: httpx.AsyncBaseTransport | None = None,
                      now: datetime | None = None) -> list[dict[str, Any]]:  # fmt: skip
    """Autopilot for each of the company's Meta ad accounts that has it on."""
    now = now or datetime.now(UTC)
    out = []
    for row in stored(engine, organization_id):
        if row.account_kind != KIND:
            continue
        cfg = ads_settings(engine, row.id)
        if cfg is None or not cfg.autopilot:
            continue
        try:
            got = await _account(engine, settings, organization_id, row.id, cfg, transport,
                                 now)  # fmt: skip
        except (PublishError, OSError) as exc:  # activating a waiting campaign failed
            got = {"connection_id": row.id, "steps": [], "note": str(exc)[:500]}
        log.info("meta_autopilot.done", extra={"organization_id": organization_id, **got})
        out.append(got)
    return out


# -- ours vs theirs ----------------------------------------------------------------------


def _ratio(a: Any, b: Any) -> float | None:
    return round(float(a) / float(b), 4) if b else None


def compare(engine: Engine, organization_id: int, connection_id: int, since: date
            ) -> dict[str, Any]:  # fmt: skip
    """The account's Meta results since ``since`` (as synced), for the campaigns we
    published (``ours``) and every other (``theirs``): totals, CTR, CPC and cost per
    conversion (leads, when the account's conversion event is set), in the account
    currency's major unit (rupees)."""
    mine = {str(p["campaign_id"]) for _, p in _published(engine, organization_id)
            if p.get("connection_id") == connection_id and p.get("campaign_id")}  # fmt: skip
    keys = ("spend", "impressions", "clicks", "link_clicks", "conversions")
    sides: dict[str, dict[str, Any]] = {s: {k: Decimal(0) for k in keys} | {"campaigns": set()}
                                        for s in ("ours", "theirs")}  # fmt: skip
    currency = None
    for r in campaigns.rows(engine, organization_id, since):
        if r.get("platform") != "meta":
            continue
        side = sides["ours" if str(r["campaign_id"]) in mine else "theirs"]
        side["campaigns"].add(str(r["campaign_id"]))
        for k in keys:
            side[k] += Decimal(str(r.get(k) or 0))
        currency = currency or r.get("currency")
    out: dict[str, Any] = {"since": since.isoformat(), "currency": currency}
    for name, s in sides.items():
        out[name] = {"campaigns": len(s["campaigns"]), "spend": float(s["spend"]),
                     **{k: int(s[k]) for k in ("impressions", "clicks", "link_clicks")},
                     "conversions": float(s["conversions"]),
                     "ctr": _ratio(s["clicks"], s["impressions"]),
                     "cpc": _ratio(s["spend"], s["link_clicks"] or s["clicks"]),
                     "cost_per_conversion": _ratio(s["spend"], s["conversions"])}  # fmt: skip
    return out
