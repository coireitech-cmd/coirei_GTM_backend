"""The GTM strategy's inputs as numbered facts ``[f1]…`` (approved 2026-11-27): the
business profile, the company's own site pack and connected social accounts, the voice
of customer and each rival's pack, flattened so the model cites facts by id. Pure: no
database, no model.

A fact: ``id`` (set by ``number``), ``party`` ("you" or a rival's domain), ``name``,
``parts`` (which strategy parts may use it), ``key`` (the profile field or pack facet it
comes from), ``label``, ``text`` (what the model reads), ``value`` (as found),
``citations``, ``status`` (found, inferred, derived), ``confirmed`` (the user verified a
profile field; None for anything else) and ``from`` (the facts a signal rests on)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from .discovery import subject_of, texts
from .market.analyze import not_comparable, price_key
from .market.models import Metric, MetricKind, PricingType
from .market.pricing import prices
from .pack import cite

Fact = dict[str, Any]

PARTS = ("positioning", "icp", "channels", "plan")
MAX_TEXT = 220
MAX_FACTS = 60
MAX_CITES = 6  # per signal
VOICE_TOP = 3
YOU = "you"

# Profile fields every part may use, then each part's own; any other field is skipped.
_EVERY = ("company_name", "market_domain", "customer_type", "geography_served",
          "company_description", "offerings")  # fmt: skip
_PROFILE = {
    "positioning": ("product_positioning", "tagline", "positioning_statement", "key_messages",
                    "selling_points", "differentiators", "customer_proof", "case_study",
                    "customer", "customer_count"),
    "icp": ("target_segments", "business_types", "company_sizes", "buyer_roles",
            "target_industries", "main_use_case", "icp_hypotheses", "valuable_customers",
            "priority_markets"),
    "channels": ("social_profiles", "marketing_channels", "best_channels",
                 "marketing_challenges"),
    "plan": ("sales_motion", "revenue_model", "pricing_summary", "price", "plan_name",
             "primary_objective", "products_to_promote", "monthly_marketing_budget",
             "monthly_leads", "lead_conversion_rate", "average_order_value",
             "customer_capacity"),
}  # fmt: skip
_PACK = {
    "positioning": ("positioning.tagline", "positioning.value_proposition",
                    "positioning.key_messages", "positioning.differentiators",
                    "positioning.proof", "trust.testimonials", "trust.awards",
                    "trust.certifications"),
    "icp": ("business.customer_type", "business.target_market", "business.company_sizes",
            "business.buyer_roles", "business.industries", "positioning.for_whom",
            "marketing.segments"),
    "channels": ("channels.platforms", "marketing.channels", "marketing.themes",
                 "content.published_90d", "content.topics", "ads.ads"),
    "plan": ("pricing.price_range", "pricing.plans", "pricing.pricing_models",
             "pricing.offers", "funnel.free_trial", "funnel.demo", "business.sales_motion"),
}  # fmt: skip
# The company's own pack: only what its site says that the profile does not.
_OWN_FACETS = ("channels.", "content.", "funnel.", "trust.")


def _parts_of(table: dict[str, tuple[str, ...]], every: tuple[str, ...] = ()
              ) -> dict[str, list[str]]:  # fmt: skip
    keys = dict.fromkeys([*every, *(k for p in PARTS for k in table[p])])
    return {k: [p for p in PARTS if k in every or k in table[p]] for k in keys}


_PROFILE_PARTS = _parts_of(_PROFILE, _EVERY)
_PACK_PARTS = _parts_of(_PACK)


def identity(f: Fact) -> bool:
    """Who the company is (``_EVERY``): context for every part, the topic of none."""
    return f.get("key") in _EVERY


def _fact(party: str, name: str, parts: list[str], key: str, label: str, text: str,
          value: Any, citations: list[dict[str, Any]], status: str,
          confirmed: bool | None = None, sources: list[str] | None = None) -> Fact:  # fmt: skip
    return {"id": "", "party": party, "name": name, "parts": parts, "key": key, "label": label,
            "text": _cut(text), "value": value, "citations": citations, "status": status,
            "confirmed": confirmed, "from": sources or []}  # fmt: skip


_NUMBER_TAIL = re.compile(r"\W?\d[\d.,]*$")


def _cut(text: str) -> str:
    """``text`` in at most ``MAX_TEXT`` characters, ending "…": at its last "; ", else
    ", ", else space (in the second half), else hard, dropping a number the cut would
    split ("₹1,6"): a partial number would pass for a cited one."""
    if len(text) <= MAX_TEXT:
        return text
    n = MAX_TEXT - 1  # room for "…"
    for sep in ("; ", ", ", " "):
        if (i := text.rfind(sep, n // 2, n + len(sep))) > 0:
            return text[:i].rstrip(" ;,:") + "…"
    cut = text[:n]
    return (_NUMBER_TAIL.sub("", cut) if text[n] in "0123456789.," else cut) + "…"


def _flat(value: Any) -> str:
    """A profile or pack value as one line: channels ranked by posts (JSONB keeps no
    order; one whose posts were not collected says so, not "0 posts"), ``[name, count]``
    pairs as "name (count)", a flag as yes/no."""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if (
        isinstance(value, dict)
        and value
        and all(isinstance(v, dict) and "items_90d" in v for v in value.values())
    ):
        ranked = sorted(value.items(), key=lambda kv: (
            not _collected(kv[1]), -(kv[1]["items_90d"] or 0), kv[0]))  # fmt: skip
        return "; ".join(f"{k} {v['items_90d'] or 0} posts/90 days" if _collected(v)
                         else f"{k} linked, posts not collected" for k, v in ranked)  # fmt: skip
    if (
        isinstance(value, list)
        and value
        and all(isinstance(x, list) and len(x) == 2 and isinstance(x[1], int) for x in value)
    ):
        return "; ".join(f"{a} ({b})" for a, b in value)
    return "; ".join(texts(value))


def _cites(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``cite`` dicts, each once, in order."""
    out = [cite(c["url"], c.get("quote") or "") for c in found if c.get("url")]
    return [c for i, c in enumerate(out) if c not in out[:i]]


def _name(bip: dict[str, Any]) -> str:
    return subject_of(bip, {}).name or YOU


def _fields(bip: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {f["key"]: f for s in bip["sections"] for f in s.get("fields", [])}


def _user(f: dict[str, Any] | None) -> bool:
    return f is not None and f.get("verified_by") == "user"


def _known(f: dict[str, Any]) -> bool:
    return f.get("value") is not None and f.get("status") != "Not found"


def profile_facts(bip: dict[str, Any]) -> list[Fact]:
    """One fact per profile field the strategy uses that has a value, and the catalogue
    as one "offerings" fact. A value the user gave cites their answer."""
    name, out = _name(bip), []
    for section in bip["sections"]:
        if section["key"] == "products_services":
            items = [i for i in section.get("items", []) if _known(i)]
            if not items:
                continue
            sold = [t for i in items for t in texts(i["value"])]
            confirmed = all(_user(i) for i in items)
            cites = _cites([s for i in items for s in i.get("sources") or []]) or (
                [cite("profile://offerings", "your answer")] if confirmed else []
            )
            status = "inferred" if any(i.get("status") == "Inferred" for i in items) else "found"
            out.append(_fact(YOU, name, list(PARTS), "offerings", "Offerings",
                             f"{name} · Offerings: {'; '.join(sold)}",
                             sold, cites, status, confirmed))  # fmt: skip
            continue
        for f in section.get("fields", []):
            parts = _PROFILE_PARTS.get(f["key"])
            if parts is None or not _known(f) or not (flat := _flat(f["value"])):
                continue
            # An edited value is the user's, not what the crawler's sources say.
            answer = _user(f) and (f.get("origin") == "user" or not f.get("sources"))
            cites = [cite(f"profile://{f['key']}", "your answer")] if answer \
                else _cites(f.get("sources") or [])  # fmt: skip
            out.append(_fact(YOU, name, parts, f["key"], f["label"],
                             f"{name} · {f['label']}: {flat}", f["value"], cites,
                             "inferred" if f.get("status") == "Inferred" else "found",
                             _user(f)))  # fmt: skip
    return out


def pack_facts(party: str, name: str, pack: dict[str, Any], own: bool = False) -> list[Fact]:
    """The pack's facets the strategy uses, found or inferred. ``own``: the company's own
    site pack, of which only the facets the profile lacks."""
    out = []
    for key, parts in _PACK_PARTS.items():
        if own and not key.startswith(_OWN_FACETS):
            continue
        facet, _, field = key.partition(".")
        f = (pack.get(facet) or {}).get(field) or {}
        if f.get("status") not in ("found", "inferred") or f.get("value") is None:
            continue
        if not (flat := _flat(f["value"])):
            continue
        label = field.replace("_", " ")
        out.append(_fact(party, name, parts, key, label, f"{name} · {label}: {flat}",
                         f["value"], _cites(f.get("citations") or []), f["status"]))  # fmt: skip
    return out


def voice_facts(voice: dict[str, Any]) -> list[Fact]:
    """Per party with customer opinions read, its ``VOICE_TOP`` aspects most talked about
    (pains plus praise), each citing its quotes."""
    out = []
    for party, v in (voice.get("parties") or {}).items():
        aspects = v.get("aspects") or {}
        if aspects.get("status") != "found" or not aspects.get("value"):
            continue
        name = (voice.get("names") or {}).get(party, party)
        ranked = sorted(aspects["value"].items(),
                        key=lambda kv: (-(kv[1]["pain"] + kv[1]["praise"]), kv[0]))  # fmt: skip
        for aspect, a in ranked[:VOICE_TOP]:
            text = (
                f"{name} customers · {aspect}: {a['pain']} pains, {a['praise']} praise of "
                f"{v.get('opinions')} opinions" + (" (thin)" if v.get("thin") else "")
            )
            out.append(_fact(party, name, ["icp", "positioning"], f"voice.{aspect}", aspect,
                             text, a, _cites(a.get("quotes") or []), "found"))  # fmt: skip
    return out


def social_facts(you_social: dict[str, Any] | None) -> list[Fact]:
    """The company's connected accounts: followers, posts read and each private metric's
    median per post, the baselines a plan's KPIs start from. Private to the company."""
    private = (you_social or {}).get("private") or {}
    if private.get("status") != "found" or not private.get("value"):
        return []
    out = []
    for platform, p in sorted(private["value"].items()):
        said = [f"{p['followers']} followers"] if isinstance(p.get("followers"), int) else []
        said.append(f"{p.get('posts') or 0} posts read")
        metrics = [f"{m} median {x['median']} per post ({x['posts']} posts)"
                   for m, x in sorted((p.get("metrics") or {}).items())]  # fmt: skip
        text = f"your {platform}: {', '.join(said)}" + "".join(f"; {m}" for m in metrics)
        out.append(_fact(YOU, YOU, ["channels", "plan"], f"social.{platform}", platform, text,
                         p, _cites(private.get("citations") or []), "found"))  # fmt: skip
    return out


def number(facts: list[Fact], start: int = 1) -> list[Fact]:
    return [{**f, "id": f"f{i}"} for i, f in enumerate(facts, start)]


def _signal(f: Fact) -> bool:
    return f["status"] == "derived" or str(f.get("key", "")).startswith("signal.")


def for_part(facts: list[Fact], part: str) -> list[Fact]:
    """The facts a part may use: the company's own first, then signals, then rivals'."""
    mine = [f for f in facts if part in f["parts"]]
    mine.sort(key=lambda f: 1 if _signal(f) else 0 if f["party"] == YOU else 2)
    return mine[:MAX_FACTS]


# -- signals: computed by code from the facts, then cited like them ------------------


def _derived(kind: str, label: str, text: str, parts: list[str], based: list[Fact],
             cites: list[dict[str, Any]] | None = None, status: str = "derived"
             ) -> Fact:  # fmt: skip
    """A signal resting on ``based`` (their ids), citing theirs unless ``cites``;
    unconfirmed when one of them is."""
    found = cites if cites is not None else [c for f in based for c in f["citations"]]
    confirmed = False if any(f.get("confirmed") is False for f in based) else None
    return _fact(YOU, YOU, parts, f"signal.{kind}", label, text, None,
                 _cites(found)[:MAX_CITES], status, confirmed,
                 [f["id"] for f in based])  # fmt: skip


def theme_signals(themes: dict[str, Any] | None, positioning_map: dict[str, Any] | None,
                  names: dict[str, str]) -> list[Fact]:  # fmt: skip
    """Theme gaps from the theme matrix: what only the company claims, what it and
    rivals all claim, what only one rival claims, and the open angles none claims."""
    if not themes or themes.get("status") != "ready":
        return []
    by = {t["theme"]: t["claimed_by"] for t in themes.get("themes") or []}

    def claims(theme: str, who: str | None = None) -> list[dict[str, Any]]:
        return [c for w, cs in by.get(theme, {}).items() if who in (None, w) for c in cs]

    out = [_derived("theme", "your differentiator", f"only you claim: {t}", ["positioning"], [],
                    claims(t, YOU)) for t in themes.get("your_differentiators") or []]  # fmt: skip
    for t in themes.get("overlaps") or []:
        rivals = len([w for w in by.get(t, {}) if w != YOU])
        text = f"crowded: {t} claimed by you and {rivals} rivals" if YOU in by.get(t, {}) \
            else f"crowded: {t} claimed by {rivals} rivals, not you"  # fmt: skip
        out.append(_derived("theme", "crowded theme", text, ["positioning"], [], claims(t)))
    for rival, ts in sorted((themes.get("rival_differentiators") or {}).items()):
        out += [_derived("theme", "rival differentiator",
                         f"only {names.get(rival, rival)} claims: {t}", ["positioning"], [],
                         claims(t, rival)) for t in ts]  # fmt: skip
    out += [_derived("angle", "open angle", f"open angle: {a['value']}", ["positioning"], [],
                     a.get("citations") or [], "inferred")
            for a in (positioning_map or {}).get("open_angles") or []
            if isinstance(a.get("value"), str)]  # fmt: skip
    return out


_PRICE_LABELS = ("Published prices", "Pricing", "price range")
# A free plan or tier; not a free trial ("free-trial", "Free 14-day trial", "free for
# 30 days"), shipping or demo, nor "risk-free".
_FREE = re.compile(r"(?<![\w-])free\b(?![\s-]+(?:(?:\d+[\s-]*days?[\s-]+)?trials?|"
                   r"for\s+\d+\s+days?|\d+-day|shipping|delivery|returns?|demos?|"
                   r"consultations?)\b)", re.I)  # fmt: skip


def _terms(values: list[str]) -> tuple[bool, list[Metric]]:
    """(an entry is free, the comparable subscription prices) in a party's price items:
    any free item makes a free entry, whatever else is listed."""
    free, subs = False, []
    for text in values:
        free = free or bool(_FREE.search(text))
        subs += [m for m in prices(text) if m.kind is MetricKind.PRICE_POINT
                 and m.price is not None and not_comparable(m) is None
                 and m.price.pricing_type is PricingType.SUBSCRIPTION]  # fmt: skip
    return free, subs


def price_signal(facts: list[Fact]) -> Fact | None:
    """The company's entry price against each rival's in the same terms (currency,
    period, basis: ``market.analyze.price_key``), a free entry comparable to any; else
    why the price position is unavailable. None without a price fact."""
    found = [f for f in facts if "plan" in f["parts"] and f["label"] in _PRICE_LABELS
             and not _signal(f)]  # fmt: skip
    if not found:
        return None
    parties = list(dict.fromkeys(f["party"] for f in found))
    names = {f["party"]: f["name"] for f in found}
    # Each item on its own: joined, a free tier next to a paid one reads as one price.
    terms = {p: _terms([t for f in found if f["party"] == p for t in texts(f["value"])])
             for p in parties}  # fmt: skip

    def unavailable(why: str) -> Fact:
        return _derived("price", "price position", f"price position unavailable: {why}",
                        ["plan"], found)  # fmt: skip

    free, subs = terms.get(YOU, (False, []))
    if not free and not subs:  # one-off or on-request prices are no entry price
        return unavailable("no subscription price of yours in comparable terms" if YOU in terms
                           else "no published price of yours to compare")  # fmt: skip
    # ponytail: the lowest amount whatever its terms; per-terms entries if a company
    # publishes prices in several currencies or bases.
    mine = None if free else min(subs, key=lambda m: m.value)
    yours = "free" if mine is None else mine.text
    if not (rivals := [p for p in parties if p != YOU]):
        return unavailable("no rival price found")
    compared: list[str] = []
    other: list[str] = []  # priced in other terms
    none: list[str] = []  # no free entry or subscription price (one-off, on request...)
    for p in rivals:
        r_free, r_subs = terms[p]
        same = r_subs if mine is None else [m for m in r_subs if price_key(m) == price_key(mine)]
        if not r_free and not same:
            (other if r_subs else none).append(names[p])
            continue
        theirs = None if r_free else min(same, key=lambda m: m.value)
        a, b = (0.0 if m is None else m.value for m in (mine, theirs))
        word = "lower" if a < b else "same" if a == b else "higher"
        compared.append(f"{names[p]} {'free' if theirs is None else theirs.text} ({word})")

    def caveats(named: bool) -> list[str]:
        def who(ps: list[str]) -> str:
            return ", ".join(ps) if named else f"{len(ps)} rival{'s' * (len(ps) != 1)}"

        return ([f"not comparable: {who(other)} (other currency, period or basis)"]
                if other else []) + ([f"no subscription price found: {who(none)}"]
                                     if none else [])  # fmt: skip

    if not compared:
        return unavailable("; ".join([f"no rival entry price in the same terms as your {yours}",
                                      *caveats(True)]))  # fmt: skip

    def text_of(named: bool, k: int) -> str:
        more = "…" if k < len(compared) else ""
        return "; ".join(
            [*caveats(named), f"your entry price {yours} vs {', '.join(compared[:k])}{more}"]
        )

    # The caveats first (without them the comparison reads as every rival), and the
    # comparison always in: rivals that do not fit are named by count, then the comparison
    # is shortened, never cut away.
    named = len(text_of(True, 1)) <= MAX_TEXT
    k = max((k for k in range(1, len(compared) + 1) if len(text_of(named, k)) <= MAX_TEXT),
            default=1)  # fmt: skip
    return _derived("price", "price position", text_of(named, k), ["plan"], found)


_CHANNELS = ("channels.platforms", "marketing.channels")


def _named(f: Fact) -> set[str]:
    """The channels a fact names, casefolded: a platform list, a channel map's keys, the
    profile's social profiles ({platform, url})."""
    v = f["value"]
    names = v if isinstance(v, dict) else [x.get("platform") if isinstance(x, dict) else x
                                           for x in v] if isinstance(v, list) else []  # fmt: skip
    return {n.casefold() for n in names if isinstance(n, str)}


def _collected(entry: Any) -> bool:
    """A channel whose posts were read; "linked; no post collected" says nothing of them."""
    return isinstance(entry, dict) and "no post collected" not in (entry.get("note") or "")


def channel_signal(facts: list[Fact], share_of_search: dict[str, Any] | None) -> list[Fact]:
    """Per channel any party names: how many of the rivals whose posts there were read
    post there (90 days), those linked whose posts were not collected, and whether the
    company does; plus its share of buyer searches."""
    named = [f for f in facts if f["key"] in _CHANNELS]
    social = {
        f["label"].casefold(): f for f in facts if str(f.get("key", "")).startswith("social.")
    }
    mine = [f for f in facts if f["party"] == YOU and f["key"] in (*_CHANNELS, "social_profiles")]
    rivals = [f for f in named if f["party"] != YOU]
    pool = {id(f) for f in (*named, *mine)}
    channels: dict[str, str] = {}
    for f in named:  # first spelling seen, keyed casefolded
        for k in f["value"] if isinstance(f["value"], dict) else f["value"] or []:
            if isinstance(k, str):
                channels.setdefault(k.casefold(), k)
    rows = []
    for c, ch in channels.items():
        read: dict[str, int] = {}
        for f in rivals:
            if f["key"] == "marketing.channels":
                entry = next((v for k, v in f["value"].items() if k.casefold() == c), None)
                if entry is not None and _collected(entry):
                    read[f["name"]] = entry.get("items_90d") or 0
        unknown = list(dict.fromkeys(f["name"] for f in rivals
                                     if c in _named(f) and f["name"] not in read))  # fmt: skip
        busy = sorted(((n, k) for n, k in read.items() if k > 0), key=lambda x: (-x[1], x[0]))
        s = social.get(c)
        you = "active" if s and (s["value"].get("posts") or 0) > 0 \
            else "linked, no posts read" if s or any(c in _named(f) for f in mine) \
            else "not linked" if mine or social else "unknown (no channel data)"  # fmt: skip
        text = f"{ch}: {len(busy)} of {len(read)} rivals active" if read \
            else f"{ch}: no rival's posts read"  # fmt: skip
        if busy:
            text += f" ({', '.join(f'{n} {k} posts/90 days' for n, k in busy)})"
        if unknown:
            text += f"; linked, posts not collected: {', '.join(unknown)}"
        text += f"; you: {you}"
        based = [f for f in facts if f is s or id(f) in pool and c in _named(f)]
        rows.append((-len(busy), ch, _derived("channel", "channel", text, ["channels"], based)))
    out = [r[2] for r in sorted(rows, key=lambda r: r[:2])]
    sos = share_of_search or {}
    if sos.get("status") in ("found", "inferred") and sos.get("value"):
        v = sos["value"]
        n = len(v.get("queries") or [])
        ranked = sorted(((v["parties"].get(d, d), k) for d, k in v["share"].items()),
                        key=lambda x: (-x[1], x[0]))  # fmt: skip
        said = [f"{p} {k} of {n}" + (" buyer searches" if i == 0 else "")
                for i, (p, k) in enumerate(ranked)]  # fmt: skip
        out.append(_derived("search", "share of search", f"share of search: {', '.join(said)}",
                            ["channels"], [], sos.get("citations") or []))  # fmt: skip
    return out


def voice_signals(voice: dict[str, Any] | None, facts: Sequence[Fact] = ()) -> list[Fact]:
    """The voice's openings (rivals' customers complain, the company's do not) and risks
    (the reverse), resting on the voice facts of the parties involved."""
    if not voice:
        return []
    out = []
    for kind, entries in (("opening", voice.get("openings")), ("risk", voice.get("risks"))):
        for e in entries or []:
            who = [YOU, *(e.get("rivals") or [])]
            based = [f for f in facts if f["key"] == f"voice.{e['aspect']}" and f["party"] in who]
            quotes = [q for p in who for q in
                      ((((voice.get("parties") or {}).get(p) or {}).get("aspects") or {})
                       .get("value") or {}).get(e["aspect"], {}).get("quotes") or []]  # fmt: skip
            out.append(_derived("voice", kind, f"{kind}: {e['aspect']} — {e['why']}",
                                ["positioning", "icp"], based, quotes))  # fmt: skip
    return out


_SEGMENTS = {*_PROFILE["icp"], "customer_type", *_PACK["icp"]}


def segment_signal(facts: list[Fact]) -> Fact | None:
    """Who the company says it serves next to who each rival says it does: a grouping,
    no matching of one to the other."""
    named = [f for f in facts if f.get("key") in _SEGMENTS and not _signal(f)]
    if not any(f["party"] != YOU for f in named):
        return None

    def said(party: str) -> str:
        said = [t for f in named if f["party"] == party for t in texts(f["value"])]
        return ", ".join(dict.fromkeys(said))  # target market and buyers often repeat

    names = {f["party"]: f["name"] for f in named}
    rivals = "; ".join(f"{names[p]}: {said(p)}"
                       for p in dict.fromkeys(f["party"] for f in named) if p != YOU)  # fmt: skip
    return _derived("segments", "segments",
                    f"you name: {said(YOU) or 'none found'}; rivals name: {rivals}", ["icp"],
                    named)  # fmt: skip


def gather(bip: dict[str, Any], you: dict[str, Any], rivals: list[dict[str, Any]],
           analysis: dict[str, Any], voice: dict[str, Any] | None) -> dict[str, Any]:  # fmt: skip
    """Every fact the strategy may cite, numbered: profile, own pack, own social, voice,
    rivals (``analysis_view``'s, with packs), then the signals derived from them.
    ``assumed``: the customer type the strategy takes; ``unconfirmed``: the profile
    fields it rests on that the user has not verified."""
    name = _name(bip)
    facts = number([
        *profile_facts(bip), *pack_facts(YOU, name, you, own=True),
        *social_facts(analysis.get("you_social")), *voice_facts(voice or {}),
        *(f for r in rivals for f in pack_facts(r["domain"], r["name"], r.get("pack") or {})),
    ])  # fmt: skip
    signals = [
        *theme_signals(analysis.get("themes"), analysis.get("positioning_map"),
                       {r["domain"]: r["name"] for r in rivals}),
        *([s] if (s := price_signal(facts)) else []),
        *channel_signal(facts, analysis.get("share_of_search")),
        *voice_signals(voice, facts),
        *([s] if (s := segment_signal(facts)) else []),
    ]  # fmt: skip
    facts += number(signals, len(facts) + 1)
    fields = _fields(bip)
    kind = next((f for f in facts if f["party"] == YOU and f["key"] == "customer_type"), None)
    unconfirmed = subject_of(bip, {}).unconfirmed  # discovery.KEY_FIELDS, in that order
    if not _user(fields.get("customer_type")):
        unconfirmed.append("customer_type")
    return {"facts": facts,
            "assumed": {"customer_type": next(iter(texts(kind["value"])), None) if kind else None,
                        "confirmed": _user(fields.get("customer_type")),
                        "fact": kind["id"] if kind else None},
            "unconfirmed": unconfirmed}  # fmt: skip
