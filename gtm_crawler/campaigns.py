"""The company's own campaign results: import, metrics, statistics and signals.

No model is involved anywhere here. Every number a reasoning workflow may state is
computed in this module from imported rows, and nothing is ever estimated, imputed
or corrected:

* ``import_campaigns`` stores an operator's CSV export (one company's, private to
  it). Every import declares how its conversions were counted and attributed
  (``ConversionDefinition``); a file with conversions and no definition is refused.
  A row that cannot be right (clicks above impressions, a negative count, an unknown
  currency, no date, the same key twice) is rejected and listed, never fixed.
  Conversions above clicks are impossible only when each click converts at most once
  and only click-through conversions count; under any other definition they are kept.
* ``METRICS``: CTR is a proportion (clicks of impressions). CVR is one only under that
  same click-only, one-per-click definition; otherwise, like CPC, CPA and ROAS, it is
  a ratio: reported as a value and a change, labelled ``not tested``.
* Statistics use the standard library only (``statistics.NormalDist``): the Wilson
  interval, the pooled two-proportion z-test (only when n·p and n·(1-p) are at least 10
  in both groups, else ``insufficient_data``), Benjamini-Hochberg over every test of a
  run, and the sample size and minimum detectable effect of a two-proportion test.
* ``signals``: per campaign and metric, the last ``period_days`` against the period
  before, within one conversion definition (rows under different definitions are never
  compared). A change is a signal only when it is statistically significant after
  Benjamini-Hochberg *and* practically significant (``min_relative_effect``, with at
  least ``min_events`` events in both periods).

Caveats carried by every output (``CAVEATS``): impressions are not independent people,
so CTR tests are approximate; a change between periods is a signal, not a cause (only an
experiment supports a causal claim); comparisons stay within one campaign, so a change in
mix is not read as a change in performance.
"""

from __future__ import annotations

import csv
import hashlib
import io
import math
import re
from collections import defaultdict
from datetime import date, timedelta
from statistics import NormalDist
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import Engine, func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from .config import ReasoningSettings
from .db.models import AdCreative, CampaignMetric, ConversionDefinition, Organization

MAX_FILE_BYTES = 20_000_000
# ISO 4217 active codes.
CURRENCIES = frozenset("""
AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD BTN BWP
BYN BZD CAD CDF CHF CLP CNY COP CRC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP
GEL GHS GIP GMD GNF GTQ GYD HKD HNL HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR
KMF KPW KRW KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK
MXN MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD RUB RWF SAR
SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS
UAH UGX USD UYU UZS VES VND VUV WST XAF XCD XOF XPF YER ZAR ZMW ZWL
""".split())
COUNTS = ("impressions", "clicks", "spend", "conversions", "revenue")
CAVEATS = (
    "Impressions are not independent people (one person sees an ad many times), so "
    "tests on CTR are approximate.",
    "A change between periods is a signal, not a cause; only an experiment supports a "
    "causal claim.",
    "Each comparison is within one campaign, so a change in mix is not read as a change "
    "in performance.",
)  # fmt: skip


class CampaignImportError(ValueError):
    pass


class ConversionDefinitionIn(BaseModel):
    """How the export's conversions were counted and attributed (declared per import)."""

    model_config = ConfigDict(extra="forbid")

    platform: str = Field(min_length=1, max_length=40)
    event_name: str = Field(min_length=1, max_length=200)
    counting: Literal["one_per_click", "every"]
    attribution_model: Literal["last_click", "first_click", "linear", "data_driven", "other"]
    attribution_label: str | None = Field(default=None, max_length=200)
    click_window_days: int = Field(ge=0, le=365)
    view_window_days: int = Field(default=0, ge=0, le=365)
    includes_view_through: bool = False

    @model_validator(mode="after")
    def _label(self) -> ConversionDefinitionIn:
        if self.attribution_model == "other" and not (self.attribution_label or "").strip():
            raise ValueError("attribution_model 'other' needs an attribution_label")
        if self.includes_view_through and self.view_window_days == 0:
            raise ValueError("view-through conversions need a view_window_days")
        return self


def click_only_once(d: dict[str, Any] | ConversionDefinitionIn) -> bool:
    """Whether each click converts at most once and only clicks are credited: then
    conversions are a subset of clicks (CVR is a proportion; more conversions than
    clicks is impossible)."""
    get = d.get if isinstance(d, dict) else lambda k: getattr(d, k)
    return get("counting") == "one_per_click" and not get("includes_view_through")


# --- import -----------------------------------------------------------------------------


# Exported as is when present; never derived (reach and frequency do not add up over days).
OPTIONAL = ("reach", "frequency", "link_clicks", "landing_page_views", "video_views")
CREATIVE = ("headline", "primary_text", "description", "cta", "destination_url", "format",
            "asset_ref")  # fmt: skip
COLUMNS = ("platform", "campaign_id", "ad_group_id", "ad_id", "creative_id", "day", *COUNTS,
           "currency", *OPTIONAL, *CREATIVE)  # fmt: skip
# Platform export headers (lower case) -> our columns. Columns whose meaning varies with
# the account's settings (Meta "Results", "Cost per result") are never mapped here: the
# operator maps them explicitly (``columns``) or they stay unmapped. "_starts"/"_ends":
# Meta's reporting period, which must be one day.
ALIASES: dict[str, dict[str, str]] = {
    "meta": {"campaign id": "campaign_id", "ad set id": "ad_group_id", "ad id": "ad_id",
             "day": "day", "reporting starts": "_starts", "reporting ends": "_ends",
             "impressions": "impressions", "reach": "reach", "frequency": "frequency",
             "clicks (all)": "clicks", "link clicks": "link_clicks",
             "landing page views": "landing_page_views", "3-second video plays": "video_views",
             "currency": "currency", "headline": "headline", "body": "primary_text",
             "call to action type": "cta", "website url": "destination_url"},
    "google": {"campaign id": "campaign_id", "ad group id": "ad_group_id", "ad id": "ad_id",
               "day": "day", "impr.": "impressions", "impressions": "impressions",
               "clicks": "clicks", "cost": "spend", "currency code": "currency",
               "conversions": "conversions", "conv. value": "revenue",
               "video views": "video_views"},
}  # fmt: skip
_META_SPEND = re.compile(r"amount spent \(([a-z]{3})\)")
_MARKERS = {"meta": ("ad set id", "reporting starts", "clicks (all)", "amount spent ("),
            "google": ("impr.", "conv. value", "currency code", "ad group id")}  # fmt: skip


def _format(headers: list[str]) -> str:
    if "campaign_id" in headers:
        return "columns"
    for name, marks in _MARKERS.items():
        if any(h.startswith(m) for h in headers for m in marks):
            return name
    return "columns"


def _rows(data: bytes, columns: dict[str, str] | None = None
          ) -> tuple[list[tuple[int, dict[str, str]]], str, list[str]]:  # fmt: skip
    """The file's rows under our column names with their line numbers, the export format
    it was read as (``columns``: ours; ``meta``; ``google``) and the columns not mapped.
    Title lines before the header (Google Ads reports) are skipped; "--" is no value."""
    try:
        body = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CampaignImportError(f"not UTF-8 ({exc})") from exc
    reader = csv.reader(io.StringIO(body))
    lines = [(reader.line_num, row) for row in reader]
    at = next((i for i, (_, r) in enumerate(lines[:10])
               if {c.strip().lower() for c in r} & {"campaign_id", "campaign id"}), 0)  # fmt: skip
    if not lines:
        return [], "columns", []
    headers = [h.strip().lower() for h in lines[at][1]]
    fmt = _format(headers)
    own = {k.strip().lower(): v for k, v in (columns or {}).items()}
    if bad := sorted(v for v in own.values() if v not in COLUMNS):
        raise CampaignImportError(f"not a known column: {bad[0]!r}")
    names: list[str | None] = []
    currency = None
    for h in headers:
        if h in own:
            names.append(own[h])
        elif fmt == "columns":
            names.append(h if h in COLUMNS else None)
        elif fmt == "meta" and (m := _META_SPEND.fullmatch(h)):
            names.append("spend")
            currency = m.group(1).upper()
        else:
            names.append(ALIASES[fmt].get(h))
    mapped = [n for n in names if n]
    if dup := sorted({n for n in mapped if mapped.count(n) > 1}):
        raise CampaignImportError(f"two columns map to {dup[0]!r}")
    unmapped = [h for h, n in zip(headers, names, strict=True) if n is None and h]
    out = []
    for line, cells in lines[at + 1:]:
        if not any(c.strip() for c in cells):
            continue
        row = {n: ("" if (v := c.strip()) == "--" else v)
               for n, c in zip(names, cells, strict=False) if n}  # fmt: skip
        if fmt != "columns":
            row.setdefault("platform", fmt)
        if currency:
            row.setdefault("currency", currency)
        if "_starts" in row and not row.get("day"):
            row["day"] = row["_starts"]
        out.append((line, row))
    return out, fmt, unmapped


def _number(raw: str, integer: bool) -> int | float | None:
    if raw == "":
        return None
    value = float(raw.replace(",", ""))
    if not math.isfinite(value):
        raise ValueError("not a number")
    if integer:
        if value != int(value):
            raise ValueError("not a whole number")
        return int(value)
    return value


def _check(row: dict[str, str], definition: ConversionDefinitionIn | None
           ) -> tuple[dict[str, Any] | None, list[str]]:  # fmt: skip
    """The row as stored, or None and why not. Nothing is corrected."""
    why: list[str] = []
    out: dict[str, Any] = {"platform": row.get("platform", "").lower(),
                           "campaign_id": row.get("campaign_id", ""),
                           "ad_group_id": row.get("ad_group_id", ""),
                           "ad_id": row.get("ad_id", ""),
                           "creative_id": row.get("creative_id") or None,
                           "currency": row.get("currency", "").upper()}  # fmt: skip
    if not out["platform"]:
        why.append("no platform")
    if not out["campaign_id"]:
        why.append("no campaign_id")
    try:
        out["day"] = date.fromisoformat(row.get("day", ""))
    except ValueError:
        why.append("missing or invalid date (YYYY-MM-DD)")
    if row.get("_ends") and row.get("_ends") != row.get("_starts"):
        why.append(f"not a daily row (reporting starts {row.get('_starts')}, ends "
                   f"{row['_ends']})")  # fmt: skip
    for k in (*COUNTS, *OPTIONAL):
        try:
            out[k] = _number(row.get(k, ""), integer=k not in ("spend", "conversions",
                                                                "revenue", "frequency"))
        except ValueError:
            why.append(f"{k} is not a number")
            out[k] = None
    for k in ("impressions", "clicks", "spend"):
        if row.get(k, "") == "":
            why.append(f"no {k}")
    if any(isinstance(out.get(k), int | float) and out[k] < 0 for k in (*COUNTS, *OPTIONAL)):
        why.append("a negative value")
    if out["currency"] not in CURRENCIES:
        why.append(f"unknown currency {out['currency']!r}")
    imp, clicks, conv = out.get("impressions"), out.get("clicks"), out.get("conversions")
    if isinstance(imp, int) and isinstance(clicks, int) and clicks > imp:
        why.append("clicks above impressions")
    if isinstance(imp, int) and isinstance(out["link_clicks"], int) and out["link_clicks"] > imp:
        why.append("link clicks above impressions")
    out["_creative"] = {k: row[k] for k in CREATIVE if row.get(k)}
    if (definition is not None and click_only_once(definition) and isinstance(clicks, int)
            and isinstance(conv, int | float) and 0 <= clicks < conv):  # fmt: skip
        why.append("conversions above clicks under one-per-click, click-only counting")
    return (None, why) if why else (out, [])


def _level(r: dict[str, Any]) -> str:
    return "ad" if r["ad_id"] else "ad group" if r["ad_group_id"] else "campaign"


def _eq(x: Any, y: Any) -> bool:
    if x is None or y is None:
        return x is y
    if isinstance(x, str) or isinstance(y, str):
        return bool(x == y)
    return float(x) == float(y)


_VALUES = (*COUNTS, *OPTIONAL, "currency", "creative_id")
_DEF_FIELDS = tuple(ConversionDefinitionIn.model_fields)
_GRAIN = ("platform", "campaign_id", "ad_group_id", "ad_id", "day")
_IMPORT_LOCK = 734_001  # with the company id: one company's imports run one at a time


def _canonical(conn: Any, organization_id: int, kept: list[dict[str, Any]]
               ) -> dict[tuple[Any, ...], list[dict[str, Any]]]:  # fmt: skip
    """The company's unsuperseded rows on the file's campaigns and days, by platform,
    campaign and day, each with its conversion definition."""
    m, d = CampaignMetric, ConversionDefinition
    q = (select(m.__table__, *(getattr(d, f).label(f"def_{f}") for f in _DEF_FIELDS))
         .outerjoin(d, d.id == m.conversion_definition_id)
         .where(m.organization_id == organization_id, m.superseded_by.is_(None),
                m.campaign_id.in_({r["campaign_id"] for r in kept}),
                m.day.between(min(r["day"] for r in kept), max(r["day"] for r in kept))))
    out: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for row in conn.execute(q).mappings():
        r = dict(row)
        r["definition"] = (None if r["def_counting"] is None
                           else {f: r[f"def_{f}"] for f in _DEF_FIELDS})  # fmt: skip
        out[(r["platform"], r["campaign_id"], r["day"])].append(r)
    return out


def import_campaigns(engine: Engine, data: bytes, operator: str, organization_id: int,
                     definition: dict[str, Any] | None, replace: bool = False,
                     columns: dict[str, str] | None = None) -> dict[str, Any]:  # fmt: skip
    """Store one CSV export of the company's own campaign metrics, private to
    ``organization_id``: our columns (``COLUMNS``: platform, campaign_id, ad_group_id,
    ad_id, creative_id, day, impressions, clicks, spend, conversions, revenue, currency,
    and optionally reach, frequency, link_clicks, landing_page_views, video_views and the
    creative's text), a Meta Ads Manager daily export or a Google Ads report, read by
    their headers (``detected_format``); ``columns`` maps any other header to one of ours.
    Valid rows are stored; each invalid one is listed with its reasons and not stored.
    The same file, definition and mapping is the same import (stored once).

    One canonical row per platform, campaign, ad group, ad and day, so overlapping
    imports are never summed. Against what is stored: the same numbers under the same
    conversion definition are a ``duplicate`` (not stored again); different numbers,
    another definition, or the same campaign and day at another level (campaign, ad
    group, ad: levels are never summed together) are a conflict. A conflict is rejected
    and listed, unless ``replace``: then the stored rows are marked superseded by this
    import (kept, no longer read) and the new ones stored. MVP limit: a grain holds one
    conversion definition, so a second conversion event for it needs ``replace``."""
    operator = operator.strip()
    if not operator:
        raise CampaignImportError("an import needs the operator's name")
    if len(data) > MAX_FILE_BYTES:
        raise CampaignImportError(f"import file over {MAX_FILE_BYTES // 1_000_000} MB")
    try:
        spec = ConversionDefinitionIn.model_validate(definition) if definition else None
    except ValidationError as exc:
        raise CampaignImportError(f"invalid conversion definition: {exc}") from exc
    rows, fmt, unmapped = _rows(data, columns)
    if not rows:
        raise CampaignImportError("the file has no rows")
    if spec is None and any(r.get("conversions") for _, r in rows):
        raise CampaignImportError("conversions need a conversion definition (how they were "
                                  "counted and attributed)")  # fmt: skip
    with engine.connect() as conn:
        if conn.execute(select(Organization.id)
                        .where(Organization.id == organization_id)).scalar() is None:  # fmt: skip
            raise CampaignImportError(f"no company {organization_id}")
    raw = hashlib.sha256(data).hexdigest()
    spec_json = spec.model_dump() if spec else None
    key = f"{raw}|{sorted((spec_json or {}).items())}"
    if columns:  # another mapping of the same file is another import
        key += f"|{sorted(columns.items())}"
    import_id = "cmp_" + hashlib.sha256(key.encode()).hexdigest()[:16]
    kept: list[tuple[int, dict[str, Any]]] = []
    rejected: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    levels: dict[tuple[Any, ...], str] = {}
    for n, row in rows:
        out, why = _check(row, spec)
        if out is not None:
            k = tuple(out[f] for f in _GRAIN)
            first = levels.setdefault((out["platform"], out["campaign_id"], out["day"]),
                                      _level(out))  # fmt: skip
            if k in seen:
                out, why = None, ["the same platform, campaign, ad group, ad and day twice"]
            elif first != _level(out):
                why = [f"campaign {out['campaign_id']} on {out['day']} at two levels "
                       f"({first} and {_level(out)}) in one file"]  # fmt: skip
                out = None
            seen.add(k)
        if out is None:
            rejected.append({"line": n, "reasons": why})
        else:
            kept.append((n, out))
    duplicates = conflicts = superseded = added = 0
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(:k, :o)"),
                     {"k": _IMPORT_LOCK, "o": organization_id})  # fmt: skip
        stored = _canonical(conn, organization_id, [r for _, r in kept]) if kept else {}
        new: list[dict[str, Any]] = []
        accepted: list[dict[str, Any]] = []  # stored or already there: their creatives count
        replaced: set[int] = set()
        for n, r in kept:
            there = stored.get((r["platform"], r["campaign_id"], r["day"]), [])
            grain = [e for e in there if all(e[f] == r[f] for f in _GRAIN)]
            if grain and grain[0]["definition"] == spec_json and all(
                    _eq(grain[0][k], r.get(k)) for k in _VALUES):  # fmt: skip
                duplicates += 1
                accepted.append(r)
                continue
            clash = grain + [e for e in there if _level(e) != _level(r)]
            if clash and not replace:
                conflicts += 1
                rejected.append({"line": n, "reasons": [
                    f"conflicts with import {clash[0]['import_id']}: re-import with replace "
                    "to supersede it"]})  # fmt: skip
                continue
            replaced.update(e["id"] for e in clash)
            new.append(r)
            accepted.append(r)
        definition_id = None
        if spec_json is not None:
            definition_id = conn.execute(pg_insert(ConversionDefinition).values(
                organization_id=organization_id, import_id=import_id, **spec_json)
                .on_conflict_do_update(index_elements=["organization_id", "import_id"],
                                       set_={"import_id": import_id})
                .returning(ConversionDefinition.id)).scalar_one()  # fmt: skip
        if replaced:
            superseded = len(conn.execute(update(CampaignMetric).where(
                CampaignMetric.id.in_(replaced)).values(
                    superseded_by=import_id, superseded_at=func.now())
                .returning(CampaignMetric.id)).all())  # fmt: skip
        if new:
            added = len(conn.execute(insert(CampaignMetric).values([
                {**{k: v for k, v in r.items() if k != "_creative"},
                 "organization_id": organization_id, "import_id": import_id,
                 "conversion_definition_id": definition_id, "operator": operator,
                 "raw_sha256": raw} for r in new]).returning(CampaignMetric.id)).all())  # fmt: skip
        texts = {(r["platform"], r["creative_id"]): {**r["_creative"], "ad_id": r["ad_id"]}
                 for r in accepted if r["creative_id"] and r["_creative"]}  # fmt: skip
        for (platform, creative), fields in sorted(texts.items()):
            values = {"organization_id": organization_id, "platform": platform,
                      "creative_id": creative, "import_id": import_id,
                      **{k: fields.get(k) for k in CREATIVE}, "ad_id": fields["ad_id"]}
            conn.execute(pg_insert(AdCreative).values(**values).on_conflict_do_update(
                index_elements=["organization_id", "platform", "creative_id"],
                set_={**{k: v for k, v in values.items() if k not in (
                    "organization_id", "platform", "creative_id")},
                      "updated_at": func.now()}))  # fmt: skip
    return {"import_id": import_id, "conversion_definition_id": definition_id,
            "detected_format": fmt, "unmapped": unmapped,
            "rows": len(rows), "stored": added + duplicates, "added": added,
            "duplicates": duplicates, "conflicts": conflicts, "superseded": superseded,
            "rejected": sorted(rejected, key=lambda x: x["line"])}  # fmt: skip


# --- statistics (stdlib only) ------------------------------------------------------------

_N = NormalDist()


def wilson(successes: int, n: int, confidence: float = 0.95) -> tuple[float, float] | None:
    """The Wilson score interval of a proportion; None without trials."""
    if n <= 0:
        return None
    z = _N.inv_cdf(0.5 + confidence / 2)
    p = successes / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return centre - half, centre + half


def enough(x: int, n: int, minimum: int = 10) -> bool:
    """The z-test's success-failure condition for one group: n·p and n·(1-p) >= 10."""
    return x >= minimum and n - x >= minimum


def two_proportion(x1: int, n1: int, x2: int, n2: int) -> dict[str, Any]:
    """The pooled, two-sided two-proportion z-test of group 2 against group 1 (no
    continuity correction): z, p, the difference and its 95% interval (unpooled), or
    ``insufficient_data`` when the success-failure condition fails in either group."""
    out: dict[str, Any] = {"test": "two-proportion z-test (pooled, two-sided)"}
    if not (enough(x1, n1) and enough(x2, n2)):
        return {**out, "status": "insufficient_data",
                "why": "n·p and n·(1-p) must both be at least 10 in each group"}  # fmt: skip
    p1, p2 = x1 / n1, x2 / n2
    pooled = (x1 + x2) / (n1 + n2)
    se = math.sqrt(pooled * (1 - pooled) * (1 / n1 + 1 / n2))
    z = (p2 - p1) / se if se else 0.0
    se_diff = math.sqrt(p1 * (1 - p1) / n1 + p2 * (1 - p2) / n2)
    zc = _N.inv_cdf(0.975)
    return {**out, "status": "tested", "z": z, "p_value": 2 * (1 - _N.cdf(abs(z))),
            "diff": p2 - p1, "ci_low": p2 - p1 - zc * se_diff,
            "ci_high": p2 - p1 + zc * se_diff}  # fmt: skip


def benjamini_hochberg(p_values: list[float], q: float = 0.05) -> list[tuple[bool, float]]:
    """Per p-value (in the given order): rejected at false discovery rate ``q``, and its
    BH-adjusted p-value."""
    m = len(p_values)
    order = sorted(range(m), key=lambda i: p_values[i])
    adjusted = [0.0] * m
    running = 1.0
    for rank in range(m, 0, -1):
        i = order[rank - 1]
        running = min(running, p_values[i] * m / rank)
        adjusted[i] = running
    return [(adjusted[i] <= q, adjusted[i]) for i in range(m)]


def sample_size(p_base: float, relative_mde: float, alpha: float = 0.05,
                power: float = 0.8) -> int:  # fmt: skip
    """Trials per variant for a two-sided two-proportion test to detect a relative change
    of ``relative_mde`` from ``p_base`` (equal split)."""
    p2 = p_base * (1 + relative_mde)
    if not 0 < p_base < 1 or not 0 < p2 < 1:
        raise ValueError("proportions must be between 0 and 1")
    za, zb = _N.inv_cdf(1 - alpha / 2), _N.inv_cdf(power)
    bar = (p_base + p2) / 2
    top = za * math.sqrt(2 * bar * (1 - bar)) + zb * math.sqrt(p_base * (1 - p_base)
                                                                + p2 * (1 - p2))  # fmt: skip
    return math.ceil(top * top / (p2 - p_base) ** 2)


def mde_at(p_base: float, n: int, alpha: float = 0.05, power: float = 0.8) -> float:
    """The smallest relative increase from ``p_base`` a test with ``n`` trials per variant
    detects (the inverse of ``sample_size``, by bisection)."""
    lo, hi = 1e-6, (1 - p_base) / p_base - 1e-9
    if sample_size(p_base, hi, alpha, power) > n:
        return math.inf
    for _ in range(100):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if sample_size(p_base, mid, alpha, power) > n else (lo, mid)
    return hi


# --- metrics and signals -----------------------------------------------------------------

# name -> (numerator, denominator, kind when it is not CVR's definition-dependent case)
METRICS: dict[str, tuple[str, str, str]] = {
    "ctr": ("clicks", "impressions", "proportion"),
    "cvr": ("conversions", "clicks", "proportion"),
    "cpc": ("spend", "clicks", "ratio"),
    "cpa": ("spend", "conversions", "ratio"),
    "roas": ("revenue", "spend", "ratio"),
    "cpm": ("spend", "impressions", "ratio"),  # per thousand impressions (SCALE)
    "link_ctr": ("link_clicks", "impressions", "proportion"),
}
SCALE = {"cpm": 1000.0}
MONEY = ("cpc", "cpa", "cpm")
# Amounts that add up over days (reach and frequency do not, so they are never summed).
ADDITIVE = (*COUNTS, "link_clicks", "landing_page_views", "video_views")
LEVELS = (("campaign", "campaign_id"), ("ad group", "ad_group_id"), ("ad", "ad_id"),
          ("creative", "creative_id"))  # fmt: skip
# A volume change is notable when its base (the "before" period's count named here) has
# at least min_events.
VOLUMES = {"impressions": "clicks", "spend": "clicks", "conversions": "conversions"}
RULE_VERSION = "signals-2"
UNAVAILABLE_RULES = {
    "pacing": "no budget is imported, so spend cannot be compared with a plan",
    "frequency": "frequency is kept as exported, never derived over a period: daily reach "
                 "does not add up",
}  # fmt: skip


def metric_kind(metric: str, definition: dict[str, Any] | None) -> str:
    """``proportion`` (tested) or ``ratio`` (descriptive only, ``not tested``)."""
    if metric == "cvr":
        return "proportion" if definition is not None and click_only_once(definition) \
            else "ratio"  # fmt: skip
    return METRICS[metric][2]


def value(metric: str, totals: dict[str, Any]) -> float | None:
    """``metric`` of summed rows; None when a part is missing or the base is zero."""
    num, den = METRICS[metric][:2]
    a, b = totals.get(num), totals.get(den)
    if a is None or not b:
        return None
    return float(a) / float(b) * SCALE.get(metric, 1.0)


def rows(engine: Engine, organization_id: int, since: date | None = None) -> list[dict[str, Any]]:
    """The company's own imported rows (no other company's), with their definitions."""
    m, d = CampaignMetric, ConversionDefinition
    q = (select(m.__table__, d.counting, d.includes_view_through, d.attribution_model,
                d.event_name)
         .outerjoin(d, d.id == m.conversion_definition_id)
         .where(m.organization_id == organization_id, m.superseded_by.is_(None)))  # fmt: skip
    if since is not None:
        q = q.where(m.day >= since)
    with engine.connect() as conn:
        return [{**{c: r._mapping[c] for c in (
                    "platform", "campaign_id", "ad_group_id", "ad_id", "creative_id", "day",
                    "impressions", "clicks", "spend", "conversions", "revenue", "currency",
                    *OPTIONAL, "conversion_definition_id", "import_id")},
                 "definition": None if r.counting is None else {
                     "counting": r.counting, "includes_view_through": r.includes_view_through,
                     "attribution_model": r.attribution_model, "event_name": r.event_name}}
                for r in conn.execute(q).all()]  # fmt: skip


def creatives(engine: Engine, organization_id: int) -> list[dict[str, Any]]:
    """The company's own creatives' text and metadata (no other company's)."""
    a = AdCreative
    with engine.connect() as conn:
        return [{c: r[c] for c in ("platform", "creative_id", "ad_id", *CREATIVE, "import_id")}
                for r in conn.execute(select(a.__table__)
                                      .where(a.organization_id == organization_id)
                                      .order_by(a.platform, a.creative_id)).mappings()]  # fmt: skip


def _sum(group: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in ADDITIVE:
        vals: list[Any] = [r.get(k) for r in group]
        # A metric needs every row's part: a missing one is not taken as zero.
        out[k] = None if None in vals else math.fsum(float(v) for v in vals)
    return out


PERFORMANCE_LEVELS = {"account": None, **{lvl.replace(" ", "_"): col for lvl, col in LEVELS}}


def _formula(metric: str) -> str:
    num, den = METRICS[metric][:2]
    return f"{num} / {den}" + (f" x {SCALE[metric]:g}" if metric in SCALE else "")


def performance(engine: Engine, organization_id: int, level: str,
                since: date | None = None) -> dict[str, Any]:  # fmt: skip
    """The company's own results at one ``level`` (account: each platform; campaign, ad
    group, ad or creative), from canonical rows only, each total kept apart by conversion
    definition and currency. Every metric carries its value (None when a part was not
    exported or its base is zero: never estimated), formula, period, currency, kind
    (``proportion`` or a descriptive ``ratio``) and the imports it came from."""
    if level not in PERFORMANCE_LEVELS:
        raise CampaignImportError(f"level is one of {', '.join(PERFORMANCE_LEVELS)}")
    col = PERFORMANCE_LEVELS[level]
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for r in rows(engine, organization_id, since):
        if col is None or r.get(col):
            groups[(r["platform"], r["campaign_id"] if col else "", r[col] if col else "",
                    r["conversion_definition_id"], r["currency"])].append(r)  # fmt: skip
    out = []
    for (platform, campaign, entity, def_id, currency), g in sorted(groups.items(), key=str):
        t, definition = _sum(g), g[0]["definition"]
        metrics = {}
        for m in METRICS:
            v = value(m, t)
            num, den = METRICS[m][:2]
            metrics[m] = {"value": v, "formula": _formula(m), "kind": metric_kind(m, definition),
                          "currency": currency if m in MONEY else None,
                          "available": v is not None}  # fmt: skip
            if v is None:
                metrics[m]["why"] = (f"no {num} exported on every row" if t.get(num) is None
                                     else f"no {den} exported on every row"
                                     if t.get(den) is None else f"{den} is zero")  # fmt: skip
        out.append({"platform": platform, "level": level, "entity_id": entity or None,
                    "campaign_id": campaign or None, "conversion_definition_id": def_id,
                    "definition": definition, "currency": currency,
                    "period": [str(min(r["day"] for r in g)), str(max(r["day"] for r in g))],
                    "days": len({r["day"] for r in g}), "totals": t, "metrics": metrics,
                    "imports": sorted({r["import_id"] for r in g})})  # fmt: skip
    return {"level": level, "items": out, "caveats": list(CAVEATS),
            "comparability": "totals under different conversion definitions or currencies "
                             "are listed apart and never added together"}  # fmt: skip


def imports(engine: Engine, organization_id: int) -> list[dict[str, Any]]:
    """The company's campaign imports, newest first: who sent them, the days covered,
    rows stored and how many a later import superseded."""
    m = CampaignMetric
    q = (select(m.import_id, func.min(m.operator).label("operator"),
                func.min(m.raw_sha256).label("raw_sha256"),
                func.min(m.conversion_definition_id).label("conversion_definition_id"),
                func.min(m.created_at).label("imported_at"), func.min(m.day).label("first_day"),
                func.max(m.day).label("last_day"), func.count().label("rows"),
                func.count(m.superseded_by).label("superseded"))
         .where(m.organization_id == organization_id).group_by(m.import_id)
         .order_by(func.min(m.created_at).desc(), m.import_id))  # fmt: skip
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(q).mappings()]


def _change(before: float | None, now: float | None) -> float | None:
    return (now - before) / before if before and now is not None else None


def signals(data: list[dict[str, Any]], s: ReasoningSettings) -> dict[str, Any]:
    """Per entity (campaign, ad group, ad, creative; within one conversion definition and
    currency) and metric: the last ``s.period_days`` against the period before.
    Proportions are tested, BH-adjusted over the whole run, then checked for practical
    significance; ratios are described. Volume rules (delivery, spend, conversions, and
    spend rising without conversions) are descriptive and listed only when notable
    (``change``): a relative change of at least ``min_relative_effect`` on a base of at
    least ``min_events``. Each item names its entity, its ``severity`` and the
    ``RULE_VERSION``; rules the data cannot support are in ``unavailable_rules``."""
    if not data:
        return {"status": "unavailable", "why": "no imported campaign rows", "items": []}
    end = max(r["day"] for r in data)
    cut = end - timedelta(days=s.period_days)
    start = cut - timedelta(days=s.period_days)
    groups: dict[tuple[Any, ...], dict[str, list[dict[str, Any]]]] = defaultdict(
        lambda: {"now": [], "before": []})  # fmt: skip
    for r in data:
        if r["day"] <= start:
            continue
        for level, col in LEVELS:
            if r.get(col):
                k = (r["platform"], LEVELS.index((level, col)), r[col], r["campaign_id"],
                     r["conversion_definition_id"], r["currency"])  # fmt: skip
                groups[k]["now" if r["day"] > cut else "before"].append(r)
    items: list[dict[str, Any]] = []
    thr = s.min_relative_effect
    for (platform, lvl, entity, campaign, def_id, currency), g in sorted(groups.items(),
                                                                        key=str):  # fmt: skip
        if not g["now"] or not g["before"]:
            continue  # one period only: nothing to compare
        definition = g["now"][0]["definition"]
        a, b = _sum(g["before"]), _sum(g["now"])
        base = {"platform": platform, "entity_level": LEVELS[lvl][0], "entity_id": entity,
                "campaign_id": campaign, "conversion_definition_id": def_id,
                "periods": [str(start + timedelta(days=1)), str(cut),
                            str(cut + timedelta(days=1)), str(end)],
                "rule_version": RULE_VERSION}  # fmt: skip
        for metric, (num, den, _) in METRICS.items():
            before, now = value(metric, a), value(metric, b)
            if before is None or now is None:
                continue
            kind = metric_kind(metric, definition)
            item: dict[str, Any] = {
                **base, "metric": metric, "kind": kind,
                "currency": currency if metric in MONEY else None,
                "before": before, "now": now, "change": _change(before, now),
                "counts": {"before": [a[num], a[den]], "now": [b[num], b[den]]},
                "severity": "none", "missing": []}  # fmt: skip
            if kind == "proportion" and any(float(v) != int(v) for v in (a[num], b[num])):
                item.update(kind="ratio", status="not_tested", test=None,
                            why="fractional (attributed) conversions are not counts")
            elif kind == "ratio":
                item.update(status="not_tested", test=None,
                            why="a ratio of continuous amounts: no valid proportion test")
            else:
                x1, n1, x2, n2 = (int(a[num]), int(a[den]), int(b[num]), int(b[den]))
                test = two_proportion(x1, n1, x2, n2)
                item.update(test=test["test"], status=test["status"],
                            **{k: test[k] for k in ("z", "p_value", "diff", "ci_low",
                                                    "ci_high", "why") if k in test})  # fmt: skip
                if test["status"] == "insufficient_data":
                    item["missing"] = [f"at least 10 {num.replace('_', ' ')} and 10 without "
                                       "in each period"]  # fmt: skip
                item["practical"] = (min(x1, x2) >= s.min_events and item["change"] is not None
                                     and abs(item["change"]) >= thr)  # fmt: skip
            items.append(item)
        for metric, basis in VOLUMES.items():
            change = _change(a[metric], b[metric])
            if change is not None and abs(change) >= thr and (a[basis] or 0) >= s.min_events:
                items.append({**base, "metric": metric, "kind": "volume",
                              "currency": currency if metric == "spend" else None,
                              "before": a[metric], "now": b[metric], "change": change,
                              "status": "change", "test": None, "missing": [],
                              "severity": "medium" if abs(change) >= 2 * thr else "low",
                              "why": "a change in volume: described, not tested"})  # fmt: skip
        spent, converted = _change(a["spend"], b["spend"]), _change(a["conversions"],
                                                                    b["conversions"])  # fmt: skip
        if (spent is not None and converted is not None and spent >= thr and converted <= 0
                and (a["conversions"] or 0) >= s.min_events):  # fmt: skip
            items.append({**base, "metric": "spend_without_results", "kind": "rule",
                          "currency": currency, "before": a["spend"], "now": b["spend"],
                          "change": spent, "conversions_change": converted,
                          "counts": {"before": [a["conversions"]], "now": [b["conversions"]]},
                          "status": "change", "test": None, "missing": [],
                          "severity": "medium" if spent >= 2 * thr else "low",
                          "why": "spend rose while conversions did not: described, not "
                                 "tested"})  # fmt: skip
    tested = [i for i in items if i["status"] == "tested"]
    for i, (rejected, adj) in zip(tested, benjamini_hochberg([i["p_value"] for i in tested]),
                                  strict=True):  # fmt: skip
        i["p_adjusted"], i["significant"] = adj, rejected
        i["status"] = "signal" if rejected and i["practical"] else "no_signal"
        if i["status"] == "signal":
            i["severity"] = "high" if abs(i["change"]) >= 2 * thr else "medium"
    return {"status": "computed", "items": items, "caveats": list(CAVEATS),
            "unavailable_rules": dict(UNAVAILABLE_RULES),
            "assumptions": {
                "two-proportion z-test": "independent trials; n·p and n·(1-p) >= 10 in both "
                "periods; the numerator events are a subset of the denominator's; fixed "
                "periods, not overlapping",
                "Benjamini-Hochberg": f"false discovery rate 0.05 over the {len(tested)} "
                "tests of this run; tests independent or positively dependent",
                "practical significance": f"relative change >= {s.min_relative_effect:.0%} "
                f"and >= {s.min_events} events in both periods"}}  # fmt: skip
