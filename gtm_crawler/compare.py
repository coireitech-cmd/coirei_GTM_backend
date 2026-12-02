"""How the company and its competitors compare (analysis.py, spec B and C).

A theme matrix of their positioning. The themes are a fixed list (``THEMES``), so two
parties saying the same thing land in the same row. The model tags one party at a time:
which listed themes each of its cited claims, pains, benefits and differentiators makes.
Code builds the matrix: a theme two or more parties claim is an overlap; one only the
company claims, its differentiator; one a single competitor claims, that competitor's.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any
from urllib.parse import urlsplit

from .battlecard import CITES_PER_FACT, MAX_LINE_CHARS, _text
from .config import Settings
from .extract.llm import LlmError, PageReader
from .pack import fact, unavailable
from .profile import _S, _json, _tag, clean, lift
from .urls import registrable_domain

YOU = "you"
# The facts a party positions itself with; ads when imported, for consistency.
THEME_FACTS = (
    ("positioning", "tagline"), ("positioning", "positioning_statement"),
    ("positioning", "value_proposition"), ("positioning", "key_messages"),
    ("positioning", "selling_points"), ("positioning", "claims"),
    ("positioning", "differentiators"), ("positioning", "pains"),
    ("positioning", "promise"), ("positioning", "outcome"), ("product", "benefits"),
    ("ads", "ads"),
)  # fmt: skip
# The positions a business seller can take, each with what counts as it.
THEMES = {
    "price": "low price, free tier, value for money, cheaper than a rival",
    "data coverage": "how much data, how accurate or fresh, how many sources",
    "AI automation": "AI agents or automation doing work for the user",
    "ease of use": "fast setup, no code, simple to learn",
    "integrations": "works with other tools, APIs, connectors",
    "security and compliance": "certifications, privacy, enterprise-grade security",
    "support and service": "help, onboarding, a team that does the work",
    "speed": "real-time, fast results, performance",
    "industry focus": "built for one industry, role or kind of team",
    "enterprise scale": "large companies, scale, governance",
    "self-serve": "buy and start without talking to sales",
    "outcomes": "results promised: revenue, pipeline, time or cost saved",
}  # fmt: skip
# The positions a seller to people (shops, brands, restaurants) can take.
CONSUMER_THEMES = {
    "price": "low price, deals, value for money, cheaper than a rival",
    "quality and materials": "craftsmanship, ingredients, materials, durability",
    "sustainability": "eco-friendly, recycled, ethical sourcing, carbon footprint",
    "design and style": "looks, style, colours, collections",
    "comfort and fit": "comfort, fit, feel, easy to wear or use",
    "health and wellness": "health, nutrition, wellbeing, safety",
    "freshness and taste": "fresh, taste, flavour, made or baked daily",
    "community and story": "brand story, founders, mission, community, belonging",
    "convenience and delivery": "fast shipping, delivery, easy returns, locations, hours",
    "local and craft": "local, handmade, artisan, small-batch",
    "gifting and occasions": "gifts, seasons, holidays, celebrations",
    "exclusivity": "limited editions, drops, members only, new releases",
}  # fmt: skip
# Customer types (profile business_model.customer_type) that sell to people.
CONSUMER_TYPES = frozenset({"b2c", "direct_to_consumer"})


def theme_list(you: dict[str, Any]) -> dict[str, str]:
    """The theme list that fits the company: consumer themes when it sells to people,
    the business themes otherwise (and when its customer type is not known)."""
    f = (you.get("business") or {}).get("customer_type") or {}
    kind = f.get("value") if f.get("status") in ("found", "inferred") else None
    return CONSUMER_THEMES if kind in CONSUMER_TYPES else THEMES


def themes_system(listed: dict[str, str]) -> str:
    example = next(iter(listed))
    return (
        """You tag how ONE company positions itself. Each numbered line is one of its
facts. For each line that makes a claim, give the themes it fits, ONLY from this list:
"""
        + "\n".join(f"- {name}: {hint}" for name, hint in listed.items())
        + '\nAnswer {"tags": [{"theme": "' + example + '", "claim": "a few words", '
        + """"evidence": ["e3"]}]}:
"theme" exactly as listed, "claim" in a few words, "evidence" the lines that make it.
A line can fit several themes; skip lines that fit none. Use only the evidence.
Answer with JSON only."""
    )


TAGS_SCHEMA: dict[str, Any] = {"tags": [{"theme": _tag(*THEMES), "claim": _S}]}
THEMES_SYSTEM = themes_system(THEMES)
MAX_PARTY_LINES = 60
NO_SOCIAL = "no social post was tagged with a theme"
NO_ADS = "no ads imported to compare with its site"


def _site(url: Any) -> str:
    return registrable_domain(urlsplit(url).hostname or "") if isinstance(url, str) else ""


def _lines(who: str, pack: dict[str, Any], domain: str | None = None
           ) -> list[tuple[str, dict[str, Any]]]:  # fmt: skip
    """One line per cited positioning fact of a party, with the citation it rests on.
    Themes are how one company positions itself, so a fact resting on another site (a
    revenue database, a directory) is left out; its ads are its own wherever they are
    shown. ``domain``: its own site, else the one most of its facts rest on."""
    found = []
    for facet, key in THEME_FACTS:
        f = (pack.get(facet) or {}).get(key)
        if isinstance(f, dict) and f.get("status") in ("found", "inferred") and f.get("citations"):
            found.append((facet, key, f))
    sites = Counter(_site(f["citations"][0].get("url")) for facet, _, f in found
                    if facet != "ads")  # fmt: skip
    own = domain or next(iter(sites.most_common(1)), ("", 0))[0]
    out = []
    for facet, key, f in found:
        if facet == "ads" or _site(f["citations"][0].get("url")) == own:
            text = f"{key}: {_text(f['value'], CITES_PER_FACT + 2)}"
            out.append((text[:MAX_LINE_CHARS], {**f["citations"][0], "competitor": who}))
    return out[:MAX_PARTY_LINES]


def party_evidence(who: str, pack: dict[str, Any], domain: str | None = None
                   ) -> tuple[str, dict[str, dict[str, Any]]]:  # fmt: skip
    """One party's positioning facts as numbered lines, and what each id stands for."""
    out, refs = [], {}
    for i, (text, c) in enumerate(_lines(who, pack, domain), start=1):
        refs[f"e{i}"] = {"text": text, "url": c.get("url"), "quote": c.get("quote"),
                         "competitor": who}  # fmt: skip
        out.append(f"[e{i}] {text}")
    return "\n".join(out), refs


def theme_matrix(built: dict[str, Any], parties: list[str],
                 ad_urls: dict[str, set[str]] | None = None) -> dict[str, Any]:  # fmt: skip
    """The themes (``built``: name, claims each citing one party's lines) as a matrix:
    who claims each, its kind, and the overlaps and differentiators that follow. Pure.

    ``ad_urls``: per party, the URLs of its imported ads, to tell which themes its ads
    carry and which its site does (messaging consistency)."""
    merged: dict[str, dict[str, Any]] = {}
    for t in built.get("themes") or []:
        name = (t.get("name") or {}).get("value") if isinstance(t, dict) else None
        if not isinstance(name, str) or not name.strip():
            continue
        row = merged.setdefault(name.strip().casefold(), {"theme": name.strip(), "by": {}})
        for claim in t.get("claims") or []:
            cites = (claim.get("citations") or []) if isinstance(claim, dict) else []
            whose = {c.get("competitor") for c in cites}
            # A claim citing several parties' lines says nothing about who makes it.
            if len(whose) != 1 or (who := whose.pop()) not in parties:
                continue
            said = row["by"].setdefault(who, [])
            if all(x["claim"] != claim["value"] for x in said):
                c = cites[0]
                said.append({"url": c.get("url"), "quote": c.get("quote"),
                             "claim": claim["value"]})  # fmt: skip
    themes = []
    for row in merged.values():
        owners = [p for p in parties if p in row["by"]]
        if not owners:  # claimed by nobody the evidence names
            continue
        kind = "shared" if len(owners) > 1 else "yours_only" if owners == [YOU] else "rival_only"
        claimed = {w: row["by"][w][:CITES_PER_FACT] for w in owners}
        themes.append({"theme": row["theme"], "kind": kind, "claimed_by": claimed})
    themes.sort(key=lambda t: (-len(t["claimed_by"]), t["theme"].casefold()))
    rival_only: dict[str, list[str]] = {}
    for t in themes:
        if t["kind"] == "rival_only":
            rival_only.setdefault(next(iter(t["claimed_by"])), []).append(t["theme"])
    return {
        "status": "ready", "parties": parties, "themes": themes,
        "overlaps": [t["theme"] for t in themes if t["kind"] == "shared"],
        "your_differentiators": [t["theme"] for t in themes if t["kind"] == "yours_only"],
        "rival_differentiators": rival_only,
        "consistency": {p: consistency(themes, p, (ad_urls or {}).get(p, set()))
                        for p in parties},
    }  # fmt: skip


def consistency(themes: list[dict[str, Any]], who: str, ads: set[str]) -> dict[str, Any]:
    """Whether a party's ads carry the themes its site does; social is not collected."""
    if not ads:
        return {"ads": unavailable(NO_ADS), "social": unavailable(NO_SOCIAL)}
    site: set[str] = set()
    paid: set[str] = set()
    for t in themes:
        for c in t["claimed_by"].get(who, []):
            (paid if c["url"] in ads else site).add(t["theme"])
    cites = [c for t in themes for c in t["claimed_by"].get(who, []) if c["url"] in ads]
    value = {"on_both": sorted(site & paid), "ads_only": sorted(paid - site),
             "site_only": sorted(site - paid)}  # fmt: skip
    return {"ads": fact(value, cites[:CITES_PER_FACT]) if paid
            else unavailable("its ads carry none of its positioning themes"),
            "social": unavailable(NO_SOCIAL)}  # fmt: skip


def social_consistency(themes: list[dict[str, Any]], who: str,
                       posted: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:  # fmt: skip
    """Whether a party's social posts (``posted``: theme -> the posts carrying it,
    marketing.py) carry the themes its site does."""
    if not posted:
        return unavailable(NO_SOCIAL)
    site = {t["theme"] for t in themes if t["claimed_by"].get(who)}
    social = set(posted)
    value = {"on_both": sorted(site & social), "social_only": sorted(social - site),
             "site_only": sorted(site - social)}  # fmt: skip
    return fact(value, [c for t in sorted(social) for c in posted[t]][:CITES_PER_FACT])


def tidy(data: Any, listed: dict[str, str] = THEMES) -> Any:
    """The model's tags made checkable: a theme matched to the list whatever its case,
    a claim written as bare text with its evidence beside it wrapped. Pure, in place."""
    names = {name.casefold(): name for name in listed}
    for t in (data.get("tags") or []) if isinstance(data, dict) else []:
        if not isinstance(t, dict):
            continue
        if isinstance(theme := t.get("theme"), str):
            t["theme"] = names.get(theme.strip().casefold(), theme)
        if isinstance(t.get("claim"), str) and isinstance(t.get("evidence"), list):
            t["claim"] = {"value": t["claim"], "evidence": t["evidence"]}
    return data


def _ask(reader: PageReader, settings: Settings, text: str,
         refs: dict[str, dict[str, Any]],
         listed: dict[str, str] = THEMES) -> dict[str, Any] | None:  # fmt: skip
    """One party's tags (themes from ``listed``), cleaned against ``refs``; asked once
    more on an unusable answer; None when the model gave none."""
    schema: dict[str, Any] = {"tags": [{"theme": _tag(*listed), "claim": _S}]}
    for _ in range(2):
        try:
            answer = reader.complete(themes_system(listed), f"Evidence:\n{text}",
                                     settings.llm.profile_max_tokens,
                                     settings.llm.profile_reasoning_effort)  # fmt: skip
        except LlmError:
            return None
        try:
            data = tidy(_json(re.sub(r"<think>.*?</think>", "", answer, flags=re.S)), listed)
        except ValueError:
            continue
        stats = {"uncited": 0, "invalid": 0, "number_not_in_evidence": 0}
        built = clean(schema, lift(schema, data), refs, stats)
        tags = [t for t in (built or {}).get("tags") or []
                if t.get("theme") and isinstance(t.get("claim"), dict)]  # fmt: skip
        if tags:
            return {"tags": tags}
    return None


def themes(reader: PageReader, settings: Settings, you: dict[str, Any],
           rivals: list[dict[str, Any]], own_domain: str | None = None
           ) -> dict[str, Any]:  # fmt: skip
    """The theme matrix of the company and its read competitors (``rivals``: name, pack,
    domain): each party's claims, from its own pages, tagged on their own, then laid side
    by side. ``own_domain``: the company's site."""
    parties = [(YOU, you, own_domain), *((r["name"], r["pack"], r.get("domain"))
                                         for r in rivals)]  # fmt: skip
    if not any(_lines(name, pack, d) for name, pack, d in parties[1:]):
        return {"status": "unavailable", "note": "no competitor's positioning was read"}
    rows: dict[str, list[dict[str, Any]]] = {}
    listed = theme_list(you)
    for who, pack, domain in parties:
        text, refs = party_evidence(who, pack, domain)
        tagged = _ask(reader, settings, text, refs, listed) if refs else None
        for t in (tagged or {}).get("tags") or []:
            rows.setdefault(t["theme"], []).append(t["claim"])
    if not rows:
        return {"status": "unavailable", "note": "the model tagged no claim with a theme"}
    built = {"themes": [{"name": {"value": name}, "claims": claims}
                        for name, claims in rows.items()]}  # fmt: skip
    ad_urls = {p: {c["url"] for c in ((pack.get("ads") or {}).get("ads") or {})
                   .get("citations") or []} for p, pack, _ in parties}  # fmt: skip
    return theme_matrix(built, [p for p, _, _ in parties], ad_urls)


# -- side-by-side tables (pure) ------------------------------------------------------

# Each row: its name and the pack facts it shows, the first known one winning.
PRICING_ROWS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("offerings", (("business", "offerings"),)),
    ("plans", (("pricing", "plans"),)),
    ("price", (("pricing", "price_range"), ("pricing", "offering_prices"),
               ("pricing", "pricing_summary"))),
    ("pricing_model", (("pricing", "pricing_models"), ("business", "revenue_model"))),
    ("free_trial", (("funnel", "free_trial"),)),
    ("demo", (("funnel", "demo"),)),
    ("offers", (("pricing", "offers"),)),
    ("terms", (("pricing", "terms"),)),
    ("recent_releases", (("product", "recent_releases"),)),
    ("private_pricing", (("pricing", "private_pricing"),)),
)  # fmt: skip
MESSAGING_ROWS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("tagline", (("positioning", "tagline"),)),
    ("positioning", (("positioning", "positioning_statement"),)),
    ("value_proposition", (("positioning", "value_proposition"),)),
    ("for_whom", (("positioning", "for_whom"), ("business", "target_market"))),
    ("pains", (("positioning", "pains"),)),
    ("benefits", (("product", "benefits"), ("positioning", "outcome"))),
    ("differentiators", (("positioning", "differentiators"),)),
    ("calls_to_action", (("positioning", "calls_to_action"), ("funnel", "primary_ctas"))),
    ("trust", (("trust", "logos"), ("trust", "certifications"), ("trust", "testimonials"),
               ("trust", "awards"))),
    ("consistency", (("positioning", "consistency"),)),
)  # fmt: skip
FUNNEL_ROWS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("homepage", (("funnel", "homepage"),)),
    ("page_kinds", (("funnel", "page_kinds"),)),
    ("primary_ctas", (("funnel", "primary_ctas"),)),
    ("forms", (("funnel", "forms"),)),
    ("demo", (("funnel", "demo"),)),
    ("free_trial", (("funnel", "free_trial"),)),
    ("booking_tools", (("funnel", "booking_tools"),)),
    ("lead_magnets", (("funnel", "lead_magnets"),)),
    ("journey", (("funnel", "journey"),)),
    ("trust", ()),
    ("mobile_ready", (("funnel", "mobile_ready"),)),
    ("speed", (("funnel", "speed"),)),
)  # fmt: skip
# Spec E: one row per question the marketing report answers.
MARKETING_ROWS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("channels", (("channels", "platforms"),)),
    ("activity", (("marketing", "channels"),)),
    ("promoted", (("marketing", "promoted"),)),
    ("segments", (("marketing", "segments"),)),
    ("themes", (("marketing", "themes"),)),
    ("offers", (("marketing", "offers"), ("pricing", "offers"))),
    ("campaigns", (("marketing", "campaigns"),)),
    ("blog", (("content", "published_90d"),)),
    ("email", (("content", "distribution"),)),
    ("seo", (("content", "seo_summary"),)),
    ("changes", (("marketing", "changes"),)),
)  # fmt: skip
SHOWN = 4  # items of a list shown in a cell
NOT_READ = "not read: described from discovery only"
NOT_FOUND = "not found on its public pages"


def _show(key: str, value: Any) -> str | None:
    if value is True:
        return "yes"
    if value is False:
        return "no"
    if key == "homepage" and isinstance(value, list):  # its sections, in order
        kinds = [s["kind"] for s in value if isinstance(s, dict)]
        return " → ".join(k for i, k in enumerate(kinds) if not i or kinds[i - 1] != k) or None
    if key == "page_kinds" and isinstance(value, dict):
        return ", ".join(value) or None
    if key == "forms" and isinstance(value, list):
        purposes = list(dict.fromkeys(f["purpose"] for f in value if isinstance(f, dict)))
        return ", ".join(purposes) or None
    if key == "journey" and isinstance(value, list):
        return " → ".join(str(v) for v in value) or None
    if key == "channels" and isinstance(value, dict):  # posts in 90 days per channel
        busy = sorted(((c, v.get("items_90d") or 0, v.get("undated") or 0)
                       for c, v in value.items() if isinstance(v, dict)),
                      key=lambda cv: (-cv[1], -cv[2]))  # fmt: skip
        return ", ".join(f"{c} {n}" + (f" (+{u} undated)" if u else "") for c, n, u in busy) \
            + " (posts, 90 days)" if busy else None  # fmt: skip
    if key == "campaigns" and isinstance(value, list):
        return _text([f"{c['name']} ({', '.join(c['channels'])})" for c in value
                      if isinstance(c, dict)], SHOWN)  # fmt: skip
    if key == "changes" and isinstance(value, dict):
        parts = []
        for k, v in value.items():
            if k == "cadence":  # posts in 90 days, then and now
                v = [f"{c['channel']} {c['before']}→{c['now']}" for c in v]
            parts.append(f"{k.replace('_', ' ')}: {_text(v, SHOWN)}")
        return "; ".join(parts) or "no change"
    if key == "speed" and isinstance(value, dict):
        parts = [f"{value[k]} {unit}" for k, unit in (("median_ms", "ms"), ("median_kb", "KB"))
                 if value.get(k) is not None]  # fmt: skip
        return "median " + ", ".join(parts) if parts else None
    if key == "primary_ctas" and isinstance(value, dict):  # the home page's, else any
        value = value.get("home") or [c for cs in value.values() for c in cs]
    if isinstance(value, dict):
        return "; ".join(f"{k}: {_text(v, SHOWN)}" for k, v in value.items() if v) or None
    return _text(value, SHOWN)


def _trust(pack: dict[str, Any]) -> dict[str, Any]:
    """Trust signals as counts by kind, certifications by name."""
    facts = pack.get("trust") or {}
    known = {k: f for k, f in facts.items() if isinstance(f, dict) and f.get("status") == "found"}
    if not known:
        f = next(iter(facts.values()), None)
        return {"value": None, "status": "unavailable",
                "note": f.get("note") if f else NOT_READ, "sources": 0}  # fmt: skip
    parts = [", ".join(known["certifications"]["value"])] if "certifications" in known else []
    parts += [f"{len(known[k]['value'])} {k}" for k in ("logos", "testimonials", "awards")
              if k in known]  # fmt: skip
    return {"value": "; ".join(parts), "status": "found", "note": None,
            "sources": sum(len(f.get("citations") or []) for f in known.values())}  # fmt: skip


def _cell(pack: dict[str, Any], keys: tuple[tuple[str, str], ...]) -> dict[str, Any]:
    first: dict[str, Any] | None = None
    for facet, key in keys:
        f = (pack.get(facet) or {}).get(key)
        if not isinstance(f, dict):
            continue
        first = first or f
        if f.get("status") in ("found", "inferred") and (text := _show(key, f["value"])):
            return {"value": text, "status": f["status"], "note": f.get("note"),
                    "sources": len(f.get("citations") or [])}  # fmt: skip
    note = (first or {}).get("note") or (NOT_FOUND if first else NOT_READ)
    return {"value": None, "status": "unavailable", "note": note, "sources": 0}


def table(rows: tuple[tuple[str, tuple[tuple[str, str], ...]], ...], you: dict[str, Any],
          rivals: list[dict[str, Any]]) -> dict[str, Any]:  # fmt: skip
    """One column for the company (``you``) and one per competitor (``rivals``: domain,
    pack), a cell per row: its value as short text, status, note and how many sources
    it cites; unavailable with the reason when nothing is known."""
    columns = [("you", you), *((r["domain"], r["pack"]) for r in rivals)]
    return {"columns": [c for c, _ in columns],
            "rows": {name: {c: _trust(p) if name == "trust" else _cell(p, keys)
                            for c, p in columns}
                     for name, keys in rows}}  # fmt: skip


def pricing_table(you: dict[str, Any], rivals: list[dict[str, Any]]) -> dict[str, Any]:
    """Products and pricing side by side (spec B); private pricing always unavailable."""
    return table(PRICING_ROWS, you, rivals)


def messaging_table(you: dict[str, Any], rivals: list[dict[str, Any]]) -> dict[str, Any]:
    """How each party communicates its value, side by side (spec C)."""
    return table(MESSAGING_ROWS, you, rivals)


def marketing_table(you: dict[str, Any], rivals: list[dict[str, Any]]) -> dict[str, Any]:
    """Channels, posting, what is promoted to whom, offers, campaigns and changes (spec E)."""
    return table(MARKETING_ROWS, you, rivals)


def funnel_table(you: dict[str, Any], rivals: list[dict[str, Any]]) -> dict[str, Any]:
    """How each party's website turns visitors into enquiries, side by side (spec D)."""
    return table(FUNNEL_ROWS, you, rivals)
