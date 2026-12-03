"""Publish an accepted campaign brief (adcopy.campaign_workflow) to the company's Meta
ad account, everything PAUSED: one campaign (its daily budget, traffic objective), one
ad set per brief ad set (the country given, link clicks), and per variant an ad creative
(the company's Facebook Page, the brief's landing page) and an ad. Nothing delivers or
spends until a person turns it on in Ads Manager.

Guards: only a ``campaign`` recommendation a person accepted, published once; only
through the company's own connected Meta ad account whose token was granted
``ads_management`` (checked at Meta before anything is created). A failure part way
leaves what was created (paused) and says so; nothing is retried.

Each Meta call is timed: ``timings`` lists them in order with the total, from the first
call to the last object created paused.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import Engine, select, update
from starlette.concurrency import run_in_threadpool

from .config import Settings
from .connect import stored, token_for
from .db.models import Recommendation

# The brief's objective -> Meta's. Conversion objectives need a pixel or event the
# company may not have: every brief starts as traffic (link clicks).
# ponytail: traffic only; map signups/leads/sales to OUTCOME_LEADS/OUTCOME_SALES once a
# pixel and conversion event can be chosen at publish time.
OBJECTIVE = "OUTCOME_TRAFFIC"
PAUSED = "PAUSED"


class PublishError(Exception):
    pass


class _Meta:
    def __init__(self, client: httpx.AsyncClient, base: str, token: str) -> None:
        self.client, self.base, self.token = client, base, token
        self.steps: list[dict[str, Any]] = []

    async def call(self, method: str, path: str, label: str,
                   data: dict[str, Any] | None = None) -> Any:  # fmt: skip
        t0 = time.monotonic()
        got = await self.client.request(method, f"{self.base}/{path}", data=data,
                                        headers={"Authorization": f"Bearer {self.token}"})
        self.steps.append({"object": label, "ms": round((time.monotonic() - t0) * 1000)})
        body = got.json()
        if got.status_code != 200:
            err = (body.get("error") or {}) if isinstance(body, dict) else {}
            raise PublishError(f"Meta refused the {label}: "
                               f"{err.get('message') or got.status_code}")  # fmt: skip
        return body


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


async def publish(engine: Engine, settings: Settings, organization_id: int,
                  recommendation_id: int, connection_id: int, page_id: str,
                  daily_budget: int, country: str,
                  transport: httpx.AsyncBaseTransport | None = None
                  ) -> dict[str, Any]:  # fmt: skip
    """Create the accepted brief in Meta, paused (see the module). ``daily_budget`` in
    the ad account's minor currency unit (paise, cents); ``country`` ISO 3166 alpha-2."""
    brief = await run_in_threadpool(_brief, engine, organization_id, recommendation_id)
    rows = [r for r in await run_in_threadpool(stored, engine, organization_id)
            if r.id == connection_id and r.account_kind == "meta_ad_account"]  # fmt: skip
    if not rows:
        raise PublishError(f"no Meta ad account connection {connection_id} for this company")
    if daily_budget <= 0 or not (len(country) == 2 and country.isalpha()) or not page_id:
        raise PublishError("a positive daily budget, a 2-letter country and a Page are needed")
    row, t0 = rows[0], time.monotonic()
    base = f"https://graph.facebook.com/{settings.integrations.graph_version}"
    async with httpx.AsyncClient(timeout=settings.integrations.timeout, transport=transport,
                                 trust_env=False) as client:  # fmt: skip
        token = await token_for(engine, settings.integrations, row, client)
        if token is None:
            raise PublishError("reconnect the Meta account")
        meta = _Meta(client, base, token)
        granted = await meta.call("GET", "me/permissions", "permissions")
        if not any(p.get("permission") == "ads_management" and p.get("status") == "granted"
                   for p in granted.get("data") or []):  # fmt: skip
            raise PublishError("the connection was not granted ads_management: add it to the "
                               "login configuration and reconnect")  # fmt: skip
        act, name = row.account_id, f"GTM · {brief['angle']['text']}"[:200]
        out: dict[str, Any] = {"status": PAUSED, "ad_account": act, "ad_sets": [], "ads": []}
        try:
            camp = await meta.call("POST", f"{act}/campaigns", "campaigns", {
                "name": name, "objective": OBJECTIVE, "status": PAUSED,
                "special_ad_categories": "[]", "daily_budget": str(daily_budget),
                "bid_strategy": "LOWEST_COST_WITHOUT_CAP"})  # fmt: skip
            out["campaign_id"] = camp["id"]
            link = brief["landing_page"]
            for s in brief["ad_sets"]:
                adset = await meta.call("POST", f"{act}/adsets", "adsets", {
                    "name": s["name"][:200], "campaign_id": camp["id"], "status": PAUSED,
                    "billing_event": "IMPRESSIONS", "optimization_goal": "LINK_CLICKS",
                    "targeting": json.dumps({"geo_locations": {"countries": [country.upper()]}}),
                })  # fmt: skip
                out["ad_sets"].append({"name": s["name"], "id": adset["id"]})
                for n, v in enumerate(s["variants"], 1):
                    data = {"link": link, "name": v["headline"], "message": v["primary_text"],
                            "call_to_action": {"type": v["cta"], "value": {"link": link}}}
                    if v.get("description"):
                        data["description"] = v["description"]
                    creative = await meta.call("POST", f"{act}/adcreatives", "adcreatives", {
                        "name": f"{s['name']} · {n}"[:200],
                        "object_story_spec": json.dumps({"page_id": page_id,
                                                         "link_data": data})})  # fmt: skip
                    ad = await meta.call("POST", f"{act}/ads", "ads", {
                        "name": f"{s['name']} · {n}"[:200], "adset_id": adset["id"],
                        "creative": json.dumps({"creative_id": creative["id"]}),
                        "status": PAUSED})  # fmt: skip
                    out["ads"].append({"ad_set": s["name"], "variant": n, "id": ad["id"],
                                       "creative_id": creative["id"]})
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
