"""Competitor analysis of a company's approved competitors (approved 2026-11-14).

An ``analysis`` job reads each approved competitor into one pack: its business,
pricing and positioning (from its own site, crawled and profiled the way the company's
own was), and later its funnel, content and reputation. Every fact cites the pages it
rests on, or says why it is unavailable; nothing is estimated.

The first ``analysis.max_full`` competitors (direct first, then by score) are crawled
(a crawl of theirs at most ``analysis.reuse_days`` old is reused) and profiled; the
rest are described from what discovery already read of them. A competitor's own
competitors are never crawled, and no onboarding questions are written for it.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import Engine, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, aliased

from .assess import field_gaps
from .battlecard import grid, positioning_map
from .commercial import COMMERCIAL_FACTS, commercial
from .compare import (
    funnel_table,
    marketing_table,
    messaging_table,
    pricing_table,
    social_consistency,
    theme_list,
    themes,
)
from .config import Settings
from .connect import stored, token_for
from .content import channels, content
from .crawl import crawl
from .db.evidence import EvidenceError, EvidenceStore
from .db.models import (
    CompetitorPack,
    Crawl,
    CrawlJob,
    CrawlUrl,
    Evidence,
    Fetch,
    Observation,
    Organization,
    Page,
    Url,
    is_current,
)
from .discovery import _LoggedSearch, competitors_view, user_profiles
from .domain import JobState
from .extract import llm
from .funnel import FUNNEL_FACTS, funnel, trust_signals
from .jobs import JobStore
from .market.ads import AdView, load_ads
from .marketing import (
    MARKETING_FACTS,
    Web,
    _handle,
    _post_key,
    _strings,
    _value,
    buyer_queries,
    collect,
    read_marketing,
    share_of_search,
    tag_items,
)
from .onboarding import offerings_of
from .own_social import own_social
from .pack import SitePage, cite, fact, unavailable
from .profile import build_profile, stored_profile
from .rawstore import RawStoreError, make_rawstore
from .reputation import REVIEW_SOURCES, reputation
from .search import make_search
from .social import (
    SOCIAL_FACTS,
    instagram_posts,
    load_captures,
    merge_profiles,
    read_social,
    social,
)
from .urls import registrable_domain, url_host

log = logging.getLogger(__name__)

CLASS_ORDER = ("direct", "indirect", "substitute", "emerging")
APPROVED = ("approved", "user_added")
PRIVATE_PRICING = "negotiated prices, discounts and contract values are not public"
UNREAD = "its site could not be read"
NO_MODEL = "no model configured"
NOT_FOUND = "not found on its public pages"
VP_KEYS = ("value_proposition", "for_whom", "problem", "outcome")
UNREAD_FACETS = {
    "funnel": FUNNEL_FACTS, "trust": ("logos", "certifications", "testimonials", "awards"),
    "content": ("seo_summary", "by_type", "published_90d", "published_365d", "last_published",
                "topics", "seo_pages", "distribution", "traffic"),
    "channels": ("platforms", "profiles", "accounts", "posts"),
    "reputation": ("ratings", "self_published", "review_text"),
    "ads": ("ads",), "marketing": MARKETING_FACTS, "social": SOCIAL_FACTS,
}  # fmt: skip
NO_ADS = ("no ads imported; add them with gtm-market --import-ads "
          "(public ad libraries cannot be read automatically)")  # fmt: skip

# Where each pack fact comes from in the model's profile (profile.py): a dotted path,
# "[]" taking a field of each item of a list.
PROFILE_PATHS: dict[str, dict[str, str]] = {
    "business": {
        "name": "company.name", "description": "company.description",
        "headquarters": "company.headquarters", "locations": "company.locations",
        "founded_year": "company.founded_year", "size": "company.size",
        "stage": "company.stage", "customer_type": "business_model.customer_type",
        "revenue_model": "business_model.revenue_model",
        "sales_motion": "business_model.sales_motion",
        "offerings": "catalogue.offerings[].name",
        "target_market": "icp.stated_target_market", "industries": "icp.industries[].name",
        "company_sizes": "icp.company_sizes", "buyer_roles": "icp.buyer_roles",
        "category": "market.category", "geography": "market.geography",
        "named_customers": "target_customers.named_customers",
        "ownership": "facts.ownership", "total_funding": "facts.total_funding",
        "investors": "facts.investors", "funding_rounds": "facts.funding_rounds",
        "customer_count": "facts.customer_count", "delivery": "business_model.delivery",
        "case_studies": "target_customers.case_studies",
    },
    # What each offering is and does, its modules included (features of the product).
    "product": {
        "descriptions": "catalogue.offerings[].description",
        "modules": "catalogue.offerings[].components",
        "features": "catalogue.offerings[].key_features",
        "benefits": "catalogue.offerings[].benefits",
        "use_cases": "catalogue.offerings[].use_cases",
        "problems_solved": "catalogue.offerings[].problems_solved",
        "target_users": "catalogue.offerings[].target_users",
        "maturity": "catalogue.offerings[].maturity",
    },
    "pricing": {
        "plans": "business_model.plans", "pricing_summary": "business_model.pricing_summary",
        "price_range": "business_model.price_range",
        "offering_prices": "catalogue.offerings[].price",
        "pricing_models": "catalogue.offerings[].pricing_model",
    },
    "positioning": {
        "tagline": "brand.tagline", "positioning_statement": "brand.positioning_statement",
        "key_messages": "brand.key_messages", "selling_points": "brand.selling_points",
        "claims": "brand.claims", "calls_to_action": "brand.calls_to_action",
        "value_proposition": "value_proposition.statement",
        "for_whom": "value_proposition.for_whom", "problem": "value_proposition.problem",
        "outcome": "value_proposition.outcome", "proof": "value_proposition.proof[].claim",
        "differentiators": "differentiators", "promise": "brand.promise",
        "consistency": "brand.consistency",
    },
}  # fmt: skip
# What discovery read of a competitor (discovery.py profile) where a pack fact goes.
LIGHT_PATHS = {"business": {"offerings": "sells", "target_customers": "target_customers",
                            "founded_year": "founded"},
               "pricing": {"pricing_summary": "pricing"},
               "positioning": {"positioning_statement": "positioning"}}  # fmt: skip


def choose_rivals(
    view: dict[str, Any], max_full: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The approved competitors of ``competitors_view``: the first ``max_full`` (direct
    first, then by score, unscored last) to crawl, and the rest; pure."""
    approved = [i for cls in CLASS_ORDER for i in view["competitors"].get(cls, [])
                if i.get("review") in APPROVED]  # fmt: skip
    approved.sort(key=lambda i: (CLASS_ORDER.index(i["class"]), i["score"] is None,
                                 -(i["score"] or 0.0)))  # fmt: skip
    return approved[:max_full], approved[max_full:]


def _pick(data: Any, path: str) -> list[dict[str, Any]]:
    """The cited leaves ({value, citations}) at ``path`` of ``data``."""
    head, _, rest = path.partition(".")
    each = head.endswith("[]")
    node = data.get(head.removesuffix("[]")) if isinstance(data, dict) else None
    if node is None:
        return []
    if each:
        return [leaf for item in (node if isinstance(node, list) else [node])
                for leaf in _pick(item, rest)]  # fmt: skip
    if rest:
        return _pick(node, rest)
    nodes = node if isinstance(node, list) else [node]
    return [n for n in nodes if isinstance(n, dict) and n.get("value") is not None]


def _fact_of(leaves: list[dict[str, Any]], many: bool, missing: str) -> dict[str, Any]:
    if not leaves:
        return unavailable(missing)
    citations = list({(c.get("url"), c.get("quote")): c for leaf in leaves
                      for c in leaf.get("citations") or []}.values())  # fmt: skip
    values = list(dict.fromkeys(leaf["value"] for leaf in leaves))
    return fact(values if many else values[0], citations)


def _facets(data: Any, paths: dict[str, dict[str, str]], missing: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for facet, fields in paths.items():
        out[facet] = {}
        for key, path in fields.items():
            leaves = _pick(data, path)
            many = "[]" in path or isinstance(_node(data, path), list)
            out[facet][key] = _fact_of(leaves, many, missing)
    out.setdefault("pricing", {})["private_pricing"] = unavailable(PRIVATE_PRICING)
    return out


def _node(data: Any, path: str) -> Any:
    for part in path.split("."):
        data = data.get(part.removesuffix("[]")) if isinstance(data, dict) else None
    return data


def business_facets(profile: dict[str, Any] | None, missing: str = NO_MODEL) -> dict[str, Any]:
    """A competitor's business, pricing and positioning facts from its profile
    (``profile.build_profile``'s ``profile``); pure. With no profile every fact is
    unavailable for ``missing``; private pricing always is."""
    if profile is None:
        facets = _facets({}, PROFILE_PATHS, missing)
        facets["business"]["sold_as"] = unavailable(missing)
        facets["positioning"]["pains"] = unavailable(missing)
        return facets
    facets = _facets(profile, PROFILE_PATHS, NOT_FOUND)
    # What it sells as onboarding shows it: modules folded into the platform they belong
    # to, a platform named after the company ("Clay", not its "Activation Ads" module).
    sold = offerings_of(profile)
    if sold:
        facets["business"]["offerings"] = _fact_of([o["name"] for o in sold], True, NOT_FOUND)
        for key, field in (("offering_prices", "price"), ("pricing_models", "pricing_model")):
            leaves = [o[field] for o in sold if isinstance(o.get(field), dict)]
            facets["pricing"][key] = _fact_of(leaves, True, NOT_FOUND)
    elif isinstance(why := (profile.get("catalogue") or {}).get("reasoning"), dict):
        facets["business"]["offerings"] = fact(
            [why["value"]], why.get("citations") or [],
            note="no product named: what its catalogue says it sells")  # fmt: skip
    # How it sells (one product, several, services...): a label the model gives the
    # catalogue, cited by the catalogue's reasoning.
    catalogue = profile.get("catalogue") or {}
    if isinstance(sold_as := catalogue.get("sold_as"), str):
        why = catalogue.get("reasoning")
        facets["business"]["sold_as"] = fact(
            sold_as, (why.get("citations") or []) if isinstance(why, dict) else []
        )
    else:
        facets["business"]["sold_as"] = unavailable(NOT_FOUND)
    # The pains it addresses: its value proposition's problem and each offering's.
    facets["positioning"]["pains"] = _fact_of(
        _pick(profile, "value_proposition.problem")
        + _pick(profile, "catalogue.offerings[].problems_solved"),
        True,
        NOT_FOUND,
    )
    basis = (profile.get("value_proposition") or {}).get("basis")
    if (basis.get("value") if isinstance(basis, dict) else basis) == "inferred":
        # The model drew the value proposition from the pages, not their words.
        for key in (*VP_KEYS, "pains"):  # pains include the value proposition's problem
            if facets["positioning"][key]["status"] == "found":
                facets["positioning"][key]["status"] = "inferred"
    return facets


def unread_pack(note: str = UNREAD) -> dict[str, Any]:
    """A crawled competitor whose site could not be read: every section a read one has,
    every fact unavailable for ``note`` (private pricing keeps its own reason)."""
    pack = business_facets(None, note)
    pack["business"]["announcements"] = unavailable(note)
    for facet, keys in COMMERCIAL_FACTS.items():
        pack[facet].update({k: unavailable(note) for k in keys})
    for facet, keys in UNREAD_FACETS.items():
        pack[facet] = {k: unavailable(note) for k in keys}
    return pack


def light_pack(candidate: dict[str, Any]) -> dict[str, Any]:
    """A competitor not crawled, described from what discovery read of it; pure."""
    return _facets(candidate.get("profile") or {}, LIGHT_PATHS, "not read by discovery")


def announcements(engine: Engine, organization_id: int, limit: int = 5) -> dict[str, Any]:
    """The company's dated announcements on its site (``recent_update``), newest first."""
    final = aliased(Url)
    with engine.connect() as conn:
        rows = conn.execute(
            select(Observation.value_verbatim, Observation.as_of, Evidence.quote,
                   func.coalesce(final.url, Url.url).label("url"))
            .join(Evidence, Evidence.id == Observation.evidence_id)
            .join(Page, Page.id == Evidence.page_id)
            .join(Fetch, Fetch.id == Page.fetch_id)
            .join(Url, Url.id == Fetch.url_id)
            .outerjoin(final, final.id == Fetch.final_url_id)
            .where(Observation.organization_id == organization_id,
                   Observation.field == "recent_update", is_current())
            .order_by(Observation.as_of.desc().nulls_last(), Observation.id.desc())
            .limit(limit)
        ).all()  # fmt: skip
    if not rows:
        return unavailable("no dated announcements on its site")
    return fact([r.value_verbatim for r in rows], [{"url": r.url, "quote": r.quote} for r in rows])


def approved_count(engine: Engine, organization_id: int) -> int:
    view = competitors_view(engine, organization_id)
    full, light = choose_rivals(view, max_full=10**6)
    return len(full) + len(light)


def rival_org(engine: Engine, domain: str) -> int | None:
    with engine.connect() as conn:
        found: int | None = conn.execute(
            select(Organization.id).where(Organization.registrable_domain == domain)
        ).scalar()  # fmt: skip
    return found


def recent_crawl(engine: Engine, domain: str, days: int) -> int | None:
    """The latest finished crawl of ``domain``'s site at most ``days`` old, if any."""
    since = datetime.now(UTC) - timedelta(days=days)
    with engine.connect() as conn:
        found: int | None = conn.execute(
            select(Crawl.id).join(Organization, Organization.id == Crawl.organization_id)
            .where(Organization.registrable_domain == domain,
                   Crawl.status.in_(("completed", "partial")), Crawl.finished_at >= since,
                   Crawl.seed_url.not_like("upload://%"))  # documents are not its site
            .order_by(Crawl.id.desc()).limit(1)
        ).scalar()  # fmt: skip
    return found


def store_packs(engine: Engine, job_id: int, organization_id: int,
                packs: list[dict[str, Any]]) -> None:  # fmt: skip
    """Save one row per competitor; a resumed job's second write replaces its first."""
    if not packs:
        return
    rows = [{"job_id": job_id, "organization_id": organization_id, **p} for p in packs]
    stmt = pg_insert(CompetitorPack).values(rows)
    with engine.begin() as conn:
        conn.execute(stmt.on_conflict_do_update(
            index_elements=["job_id", "domain"],
            set_={c: stmt.excluded[c] for c in ("rival_organization_id", "name", "class",
                                                "tier", "pack")},
        ))  # fmt: skip


def _bounded(settings: Settings) -> Settings:
    """A competitor's crawl: its own pages, a little outside research, never its own
    competitors."""
    a, ext = settings.analysis, settings.external
    return replace(
        settings,
        crawl=replace(settings.crawl, max_pages=ext.competitor_max_pages),
        search=replace(settings.search, max_queries_per_crawl=a.max_search_pages),
        external=replace(ext, max_search_pages=a.max_search_pages,
                         max_reference_pages=a.max_reference_pages, max_competitor_queries=0,
                         max_competitor_search_pages=0, second_hop_competitors=0,
                         max_competitor_crawls=0),
    )  # fmt: skip


async def run_analysis(
    engine: Engine,
    settings: Settings,
    job: Any,
    owner: str,
    stage: Any,
    stop: asyncio.Event | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    search_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Run one analysis job; its competitors' packs are stored, the job's result returned."""
    from .pipeline import COMPETITOR_CRAWLS_AT_ONCE, _job_crawl, reextract

    out: dict[str, Any] = {"job_id": job.id, "organization_id": job.organization_id,
                           "status": "completed", "job_status": str(JobState.COMPLETED),
                           "stats": {}, "competitors": [],
                           "analysis": {"full": [], "light": [], "failed": []}}  # fmt: skip
    summary = out["analysis"]

    def stopped() -> bool:
        return stop is not None and stop.is_set()

    await stage("rivals")
    view = await asyncio.to_thread(competitors_view, engine, job.organization_id)
    full, light = choose_rivals(view, settings.analysis.max_full)
    summary["full"] = [r["domain"] for r in full]
    summary["light"] = [r["domain"] for r in light]
    light_rows = [{"domain": r["domain"], "name": r["name"], "class": r["class"],
                   "tier": "light", "rival_organization_id": None, "pack": light_pack(r)}
                  for r in light]  # fmt: skip
    await asyncio.to_thread(store_packs, engine, job.id, job.organization_id, light_rows)

    await stage("crawl")
    bounded = _bounded(settings)
    gate = asyncio.Semaphore(COMPETITOR_CRAWLS_AT_ONCE)

    def gaps(crawl_id: int, organization_id: int) -> set[str]:
        reextract(engine, settings, crawl_id, organization_id)
        return field_gaps(engine, organization_id)

    async def one(r: dict[str, Any]) -> tuple[int | None, int | None, str]:
        """One competitor's crawl; an error makes it unread, never the job failed (and
        never leaves a sibling crawl running for a job the worker gave up)."""
        try:
            return await crawl_one(r)
        except Exception:  # noqa: BLE001 - one competitor's site must not fail the analysis
            log.exception("analysis.rival_failed", extra={"job_id": job.id,
                                                          "domain": r["domain"]})  # fmt: skip
            return None, None, "failed"

    async def crawl_one(r: dict[str, Any]) -> tuple[int | None, int | None, str]:
        async with gate:
            if stopped():
                return None, None, "paused"
            domain = r["domain"]
            org = await asyncio.to_thread(rival_org, engine, domain)
            previous = await asyncio.to_thread(_job_crawl, engine, job.id, org)
            if previous is None and org is not None:
                reused = await asyncio.to_thread(recent_crawl, engine, domain,
                                                 settings.analysis.reuse_days)  # fmt: skip
                if reused is not None:
                    return org, reused, "reused"
            done = await crawl(f"https://{domain}/", bounded, engine, transport=transport,
                               search_transport=search_transport, gaps=gaps, job_id=job.id,
                               resume=previous, stop=stop, owner=owner)  # fmt: skip
            return done.organization_id, done.crawl_id, done.status

    crawled = await asyncio.gather(*(one(r) for r in full))
    if stopped() or any(status == "paused" for _, _, status in crawled):
        out["job_status"] = str(JobState.PAUSED)
        return out

    await stage("read")
    packs = []
    now = datetime.now(UTC)
    provider = make_search(settings.search, search_transport)
    search = None if provider is None else _LoggedSearch(provider, engine, job.id,
                                                         settings.search.cache_hours)  # fmt: skip
    web = Web.open(settings, transport)
    captures = await asyncio.to_thread(load_captures, engine, [r["domain"] for r in full])
    given = await asyncio.to_thread(user_profiles, engine, job.organization_id)
    ig_auth = await _connected_instagram(engine, settings, job.organization_id, transport)
    try:
        for r, (org, crawl_id, status) in zip(full, crawled, strict=True):
            pack, own, reviews = await asyncio.to_thread(_read, engine, settings, org, crawl_id,
                                                         status, reextract)  # fmt: skip
            if pack is None:
                summary["failed"].append(r["domain"])
                pack = unread_pack()
            else:
                pack["reputation"] = await reputation(own, reviews, search, r["name"],
                                                      r["domain"], now)  # fmt: skip
                await _social_posts(pack, own, r, captures.get(r["domain"]) or {},
                                    given.get(r["domain"]) or {}, web, search, settings, now,
                                    transport, ig_auth)  # fmt: skip
            packs.append({"domain": r["domain"], "name": r["name"], "class": r["class"],
                          "tier": "full", "rival_organization_id": org, "pack": pack})  # fmt: skip
        you = await asyncio.to_thread(you_pack, engine, settings, job.organization_id)
        own_domain = await asyncio.to_thread(_own_domain, engine, job.organization_id)
        parties = {own_domain: "you", **{r["domain"]: r["name"] for r in full + light}}
        parties.pop("", None)
        you_name = ((you.get("business") or {}).get("name") or {}).get("value")
        summary["share_of_search"] = await share_of_search(
            buyer_queries([p for p in packs if p["domain"] not in summary["failed"]],
                          settings.analysis.share_queries, you), search, parties,
            you_name if isinstance(you_name, str) else None)
    finally:
        await web.aclose()
        if search is not None:
            await search.aclose()

    await stage("synthesise")
    read = [p for p in packs if p["domain"] not in summary["failed"]]
    previous = await asyncio.to_thread(previous_packs, engine, job.organization_id, job.id)
    social = await asyncio.to_thread(_marketing, settings, read, previous, now,
                                     list(theme_list(you)))  # fmt: skip
    mine = await own_social(engine, settings, job.organization_id, now, transport)
    summary["you_social"] = await asyncio.to_thread(_you_social, settings, you, mine, now,
                                                    list(theme_list(you)))  # fmt: skip
    overlap = {r["domain"]: overlap_of(r) for r in full + light}
    summary["grid"] = grid(you, [{**p, "overlap": overlap[p["domain"]]}
                                 for p in packs + light_rows])  # fmt: skip
    summary["pricing_table"] = pricing_table(you, packs + light_rows)
    summary["messaging_table"] = messaging_table(you, packs + light_rows)
    summary["funnel_table"] = funnel_table(you, packs + light_rows)
    summary["marketing_table"] = marketing_table(you, packs + light_rows)
    summary["positioning_map"], summary["themes"] = await asyncio.to_thread(
        _synthesise, settings, you, read, own_domain
    )
    if summary["themes"].get("status") == "ready":
        matrix = summary["themes"]
        for name, posted in social.items():
            matrix["consistency"].setdefault(name, {})["social"] = social_consistency(
                matrix["themes"], name, posted)  # fmt: skip
    await asyncio.to_thread(store_packs, engine, job.id, job.organization_id, packs)

    await stage("done")
    await asyncio.to_thread(JobStore(engine).set_stage, job.id, owner, JobState.FINALIZING)
    return out


async def _connected_instagram(engine: Engine, settings: Settings, organization_id: int,
                               transport: httpx.AsyncBaseTransport | None
                               ) -> tuple[str, str] | None:  # fmt: skip
    """The token and account id of the company's connected Instagram professional
    account, to ask Business Discovery about competitors as; None without one."""
    if not settings.integrations.encryption_key:
        return None
    rows = [r for r in await asyncio.to_thread(stored, engine, organization_id)
            if r.account_kind == "instagram" and r.status == "connected"]  # fmt: skip
    if not rows:
        return None
    async with httpx.AsyncClient(timeout=settings.integrations.timeout, transport=transport,
                                 trust_env=False) as client:  # fmt: skip
        token = await token_for(engine, settings.integrations, rows[0], client)
    return (token, rows[0].account_id) if token else None


async def _social_posts(pack: dict[str, Any], own: list[SitePage], r: dict[str, Any],
                        capture: dict[str, Any], given: dict[str, str], web: Web, search: Any,
                        settings: Settings, now: datetime,
                        transport: httpx.AsyncBaseTransport | None,
                        ig_auth: tuple[str, str] | None = None) -> None:  # fmt: skip
    """One read competitor's accounts (the user's word, then an import, then its own
    site's links) and its posts: imported ones, Instagram's API (as the company's
    connected Instagram account, ``ig_auth``: token and account id, else the configured
    token), then its feed, YouTube and the search provider's copies (``channels``)."""
    ch = pack["channels"]
    accounts = merge_profiles(ch["profiles"]["value"] or {}, capture.get("profiles") or {},
                              given)  # fmt: skip
    profiles = {p: a["url"] for p, a in accounts.items()}
    extra = list(capture.get("posts") or [])
    covered: set[str] = set()
    notes = [f"import: {len(extra)} posts"] if extra else []
    handle = _handle("Instagram", profiles["Instagram"]) if "Instagram" in profiles else None
    if handle and (ig_auth or settings.instagram.access_token):
        token, user_id = ig_auth or (None, None)
        ig, followers = await instagram_posts(handle, settings.instagram, transport,
                                              token=token, user_id=user_id)  # fmt: skip
        if followers is not None:
            accounts["Instagram"]["followers"] = followers
        if ig["status"] == "found":
            covered.add("Instagram")
            seen = {_post_key(i["channel"], i["url"]) for i in extra}
            extra += [i for i in ig["value"] if _post_key(i["channel"], i["url"]) not in seen]
        notes.append(f"Instagram: {ig['note']}")
    site_cites = {c["quote"]: c for c in ch["profiles"]["citations"]}
    cites = [site_cites.get(a["url"]) or cite(a["url"], f"{p} profile ({a['source']})")
             for p, a in accounts.items()]  # fmt: skip
    if accounts:
        ch["platforms"] = fact(sorted(accounts), cites)
        ch["profiles"] = fact(profiles, cites)
        ch["accounts"] = fact(accounts, cites)
    else:
        ch["accounts"] = unavailable("no social account linked from its site, given or imported")
    ch["posts"] = await collect(own, profiles, r["name"], web, search, settings, now, transport,
                                extra=extra, covered=covered,
                                extra_note="; ".join(notes))  # fmt: skip


def _read(engine: Engine, settings: Settings, org: int | None, crawl_id: int | None,
          status: str, reextract: Any
          ) -> tuple[dict[str, Any] | None, list[SitePage], list[SitePage]]:  # fmt: skip
    """One crawled competitor's pack (None when its site could not be read), its own
    pages and the review-site pages its crawl fetched."""
    if org is None or crawl_id is None or status == "failed":
        return None, [], []
    if status != "reused":
        reextract(engine, settings, crawl_id, org)
    built = build_profile(engine, settings, org) if settings.llm.model else None
    profile = (built or {}).get("profile")
    missing = NO_MODEL if built is None else f"its profile could not be built ({built['status']})"
    pack = business_facets(profile, missing)
    pack["business"]["announcements"] = announcements(engine, org)
    site = load_site(engine, settings, crawl_id)
    _site_facets(pack, site, load_sitemap(engine, crawl_id))
    pack["channels"] = channels(site)
    with engine.connect() as conn:
        domain = conn.execute(select(Organization.registrable_domain)
                              .where(Organization.id == org)).scalar_one()  # fmt: skip
    pack["ads"] = ads_fact(load_ads(engine, [domain] if domain else []))
    return pack, site, load_site(engine, settings, crawl_id, review_sites=True)


def _site_facets(pack: dict[str, Any], site: list[SitePage],
                 sitemap: list[tuple[str, datetime | None]]) -> None:  # fmt: skip
    """The facts read by rule from a company's own pages, into its pack."""
    now = datetime.now(UTC)
    pack["funnel"] = funnel(site)
    pack["trust"] = trust_signals(site)
    pack["content"] = content(site, sitemap, now)
    for facet, facts in commercial(site, sitemap, now).items():
        pack.setdefault(facet, {}).update(facts)


def load_sitemap(engine: Engine, crawl_id: int) -> list[tuple[str, datetime | None]]:
    """Every URL the crawl's sitemaps listed, fetched or not, with its <lastmod>."""
    with engine.connect() as conn:
        rows = conn.execute(
            select(Url.url, CrawlUrl.lastmod).join(Url, Url.id == CrawlUrl.url_id)
            .where(CrawlUrl.crawl_id == crawl_id, CrawlUrl.discovered_via == "sitemap")
        ).all()  # fmt: skip
    return [(r.url, r.lastmod) for r in rows]


def load_site(engine: Engine, settings: Settings, crawl_id: int,
              review_sites: bool = False) -> list[SitePage]:  # fmt: skip
    """The crawl's own-site pages (no duplicates) as stored, or with ``review_sites`` the
    review-site pages its outside research fetched; unreadable ones left out."""
    final = aliased(Url)
    with engine.connect() as conn:
        domain = conn.execute(
            select(Organization.registrable_domain)
            .join(Crawl, Crawl.organization_id == Organization.id)
            .where(Crawl.id == crawl_id)
        ).scalar_one()
        rows = conn.execute(
            select(Page.id, Fetch.raw_sha256, Fetch.duration_ms, Fetch.content_length,
                   CrawlUrl.lastmod, func.coalesce(final.url, Url.url).label("url"))
            .join(Fetch, Fetch.id == Page.fetch_id)
            .join(Url, Url.id == Fetch.url_id)
            .outerjoin(final, final.id == Fetch.final_url_id)
            .outerjoin(CrawlUrl, (CrawlUrl.crawl_id == Fetch.crawl_id)
                       & (CrawlUrl.url_id == Fetch.url_id))
            .where(Fetch.crawl_id == crawl_id, Page.duplicate_of_page_id.is_(None))
            .order_by(Page.id)
        ).all()  # fmt: skip
    store = EvidenceStore(engine, make_rawstore(settings.rawstore), settings.sources)
    site = []
    for r in rows:
        own = registrable_domain(url_host(r.url)) == domain
        wanted = registrable_domain(url_host(r.url)) in REVIEW_SOURCES if review_sites else own
        if not wanted or r.raw_sha256 is None:
            continue
        try:
            _, parsed = store.load_page(r.id)
            body = store.rawstore.get(r.raw_sha256)
        except (EvidenceError, RawStoreError):
            continue
        site.append(SitePage(r.url, parsed, body, r.duration_ms, r.content_length or len(body),
                             r.lastmod))  # fmt: skip
    return site


def _field(fields: dict[str, Any], key: str) -> Any:
    value = fields.get(key)
    return value.get("value") if isinstance(value, dict) else value


def ads_fact(views: list[AdView]) -> dict[str, Any]:
    """The competitor's imported ads (``gtm-market --import-ads``), each as its latest
    observation shows it; unavailable when none was imported."""
    if not views:
        return {"ads": unavailable(NO_ADS)}
    values, citations = [], []
    for v in views:
        fields = (v.observations[-1] if v.observations else {}).get("fields") or {}
        headline, body = _field(fields, "headline"), _field(fields, "body")
        values.append({"platform": v.platform, "headline": headline, "body": body,
                       "cta": _field(fields, "cta"),
                       "landing_page": _field(fields, "destination_url")})  # fmt: skip
        citations.append(cite(v.url, headline or body or v.url))
    return {"ads": fact(values, citations)}


# -- the two views -----------------------------------------------------------------

DISABLED = {"status": "disabled", "reason": "no llm.model"}
OVERLAP_KEYS = ("same_buyers", "same_problem", "same_budget")


def overlap_of(candidate: dict[str, Any]) -> dict[str, Any]:
    """How discovery judged a competitor's overlap with the company (buyers, problem,
    budget: yes, partly, no); empty for one the user added."""
    profile = candidate.get("profile") or {}
    return {k.removeprefix("same_"): (profile.get(k) or {}).get("value") for k in OVERLAP_KEYS
            if (profile.get(k) or {}).get("value")}  # fmt: skip


def you_pack(engine: Engine, settings: Settings, organization_id: int) -> dict[str, Any]:
    """The company's own facts in pack form, from its stored profile and latest site
    crawl; nothing is fetched and no model is called."""
    crawl_id = own_crawl(engine, organization_id)
    stored = stored_profile(engine, settings, organization_id)
    missing = NO_MODEL if stored["status"] == "disabled" else "its profile is not built yet"
    pack = business_facets(stored.get("profile"), missing)
    if crawl_id is not None:
        _site_facets(pack, load_site(engine, settings, crawl_id), load_sitemap(engine, crawl_id))
    return pack


def own_crawl(engine: Engine, organization_id: int) -> int | None:
    """The company's latest crawl of its own site (not a document upload), if any."""
    with engine.connect() as conn:
        found: int | None = conn.execute(
            select(Crawl.id).where(Crawl.organization_id == organization_id,
                                   Crawl.job_id.is_not(None),
                                   Crawl.seed_url.not_like("upload://%"))
            .order_by(Crawl.id.desc()).limit(1)
        ).scalar()  # fmt: skip
    return found


def _own_domain(engine: Engine, organization_id: int) -> str:
    with engine.connect() as conn:
        return conn.execute(select(Organization.registrable_domain)
                            .where(Organization.id == organization_id)).scalar() or ""  # fmt: skip


def previous_packs(engine: Engine, organization_id: int, job_id: int
                   ) -> dict[str, tuple[dict[str, Any], str]]:  # fmt: skip
    """Per competitor domain, its latest full pack from an analysis before ``job_id``
    and that analysis's date. A pack of an unread site is no baseline (every fact would
    look new): the one before it is used, or none."""
    p = CompetitorPack
    read = p.pack["funnel"]["page_kinds"]["note"].astext.is_distinct_from(UNREAD)
    with engine.connect() as conn:
        rows = conn.execute(
            select(p.domain, p.pack, p.created_at)
            .where(p.organization_id == organization_id, p.job_id < job_id, p.tier == "full",
                   read)
            .distinct(p.domain).order_by(p.domain, p.job_id.desc())
        ).all()  # fmt: skip
    return {r.domain: (r.pack, r.created_at.date().isoformat()) for r in rows}


def _marketing(settings: Settings, read: list[dict[str, Any]],
               previous: dict[str, tuple[dict[str, Any], str]], now: datetime,
               themes: list[str]) -> dict[str, dict[str, list[dict[str, Any]]]]:  # fmt: skip
    """Each read competitor's marketing facet, into its pack; per competitor name, the
    themes (from the company's list) its social posts carry."""
    reader = None
    if settings.llm.model:
        reader = llm.PageReader(replace(settings.llm, timeout=settings.llm.profile_timeout))
    try:
        out = {}
        for r in read:
            before = previous.get(r["domain"])
            out[r["name"]], items, tags = read_marketing(reader, settings, r["pack"], before,
                                                         now, themes)  # fmt: skip
            read_social(r["pack"], items, tags, before, now)
        return out
    finally:
        if reader is not None:
            reader.close()


def _you_social(settings: Settings, you: dict[str, Any], own: dict[str, Any], now: datetime,
                themes: list[str]) -> dict[str, Any]:  # fmt: skip
    """The company's own social facet (the "you" column) from its connected accounts:
    public side read like a competitor's, plus ``private`` (only it can see; never
    compared) and ``notes`` (accounts that could not be read)."""
    tags: dict[int, dict[str, Any]] = {}
    if settings.llm.model and own["items"]:
        reader = llm.PageReader(replace(settings.llm, timeout=settings.llm.profile_timeout))
        try:
            tags = tag_items(reader, settings, own["items"],
                             _strings(_value(you, "business", "offerings")),
                             _strings(_value(you, "business", "industries")), themes)
        finally:
            reader.close()
    return {**social(own["items"], tags, own["accounts"], now), "private": own["private"],
            "notes": own["notes"]}  # fmt: skip


def _synthesise(settings: Settings, you: dict[str, Any], read: list[dict[str, Any]],
                own_domain: str) -> tuple[dict[str, Any], dict[str, Any]]:  # fmt: skip
    """The positioning map (a label per competitor, open angles) and the theme matrix
    (overlaps and differentiators) of the company and its read competitors."""
    if not settings.llm.model:
        return dict(DISABLED), dict(DISABLED)
    reader = llm.PageReader(replace(settings.llm, timeout=settings.llm.profile_timeout))
    try:
        return (positioning_map(reader, settings, you, read),
                themes(reader, settings, you, read, own_domain or None))  # fmt: skip
    finally:
        reader.close()


def _latest(engine: Engine, organization_id: int, kind: str = "analysis") -> tuple[Any, Any]:
    """(the company's latest job of ``kind``, its latest completed one)."""
    with engine.connect() as conn:
        jobs = conn.execute(
            select(CrawlJob.id, CrawlJob.status, CrawlJob.stage, CrawlJob.result)
            .where(CrawlJob.organization_id == organization_id, CrawlJob.kind == kind)
            .order_by(CrawlJob.id.desc())
        ).all()  # fmt: skip
    done = next((j for j in jobs if j.status == JobState.COMPLETED), None)
    return (jobs[0] if jobs else None), done


def _rows(engine: Engine, job_id: int) -> list[CompetitorPack]:
    with Session(engine) as session:
        return list(session.execute(
            select(CompetitorPack).where(CompetitorPack.job_id == job_id)
            .order_by(CompetitorPack.tier, CompetitorPack.id)
        ).scalars())  # fmt: skip


def _rival(row: CompetitorPack, full: bool) -> dict[str, Any]:
    pack = dict(row.pack)
    pack.pop("battlecard", None)  # an older analysis wrote sales battlecards; not shown
    out = {"domain": row.domain, "name": row.name, "class": row.class_, "tier": row.tier}
    return {**out, "pack": pack} if full else out


def analysis_view(engine: Engine, organization_id: int) -> dict[str, Any]:
    """The latest completed analysis: the grid, the positioning map, the theme matrix
    and each competitor. ``job`` is the latest analysis job, perhaps still running."""
    latest, done = _latest(engine, organization_id)
    result = ((done.result or {}).get("analysis") or {}) if done is not None else {}
    return {
        "company_id": organization_id,
        "job": ({"job_id": latest.id, "status": latest.status, "stage": latest.stage}
                if latest is not None else None),
        "analysed_by_job": done.id if done is not None else None,
        "grid": result.get("grid"),
        "positioning_map": result.get("positioning_map"),
        "themes": result.get("themes"),
        "pricing_table": result.get("pricing_table"),
        "messaging_table": result.get("messaging_table"),
        "funnel_table": result.get("funnel_table"),
        "marketing_table": result.get("marketing_table"),
        "share_of_search": result.get("share_of_search"),
        "you_social": result.get("you_social"),
        "failed": result.get("failed", []),
        "rivals": [_rival(r, False) for r in _rows(engine, done.id)] if done is not None else [],
    }  # fmt: skip


def rival_view(engine: Engine, organization_id: int, domain: str) -> dict[str, Any] | None:
    """One competitor of the latest completed analysis, with its whole pack."""
    _, done = _latest(engine, organization_id)
    if done is None:
        return None
    row = next((r for r in _rows(engine, done.id) if r.domain == domain), None)
    return _rival(row, True) if row is not None else None
