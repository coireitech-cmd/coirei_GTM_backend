"""The competitor analysis as a short, readable report (HTML, and PDF through Chromium),
one section per output of the spec: the grid at a glance, (A) a business profile per
competitor, (B) products and pricing side by side, (C) positioning and messaging with
the theme matrix, (D) website and funnel side by side, (E) marketing: channels, posting,
what is promoted, campaigns, share of search and changes since the last analysis, (F)
social media: accounts, frequency, kinds of post, public engagement, best posts and
what is private.

    python scripts/competitor_analysis_report.py analysis.json out.html [out.pdf]

``analysis.json``: ``{"view": <GET /v1/companies/{id}/competitors/analysis>, "rivals":
[<GET .../competitors/analysis/{domain}>, ...]}``, or the view alone. Report only: what
it shows is what the API returned. A fact links to its sources; a fact not known is a
grey dash (hover: why); a row nobody's pages answer is left out; what is never public
is said once at the end.
"""

import html
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

GRID_ROWS = {"positioning": "Positioning", "offering": "Sells", "customers": "For",
             "pricing": "Pricing", "funnel": "Funnel", "reputation": "Ratings",
             "content": "Content", "overlap": "Overlap with you"}  # fmt: skip
PRICING_ROWS = {"offerings": "Sells", "plans": "Plans", "price": "Price",
                "pricing_model": "Pricing model", "free_trial": "Free trial", "demo": "Demo",
                "offers": "Offers & discounts", "terms": "Guarantees & terms",
                "recent_releases": "Recent releases",
                "private_pricing": "Negotiated pricing"}  # fmt: skip
MESSAGING_ROWS = {"tagline": "Headline", "positioning": "Positioning",
                  "value_proposition": "Value proposition", "for_whom": "For whom",
                  "pains": "Pains addressed", "benefits": "Benefits",
                  "differentiators": "Claimed differentiators",
                  "calls_to_action": "Calls to action", "trust": "Trust signals",
                  "consistency": "Consistency (site)"}  # fmt: skip
FUNNEL_ROWS = {"homepage": "Home page sections", "page_kinds": "Page types",
               "primary_ctas": "Main calls to action", "forms": "Forms", "demo": "Demo",
               "free_trial": "Free trial", "booking_tools": "Booking tool",
               "lead_magnets": "Lead magnets", "journey": "Journey to enquiry",
               "trust": "Trust signals", "mobile_ready": "Mobile ready",
               "speed": "Speed (observed)"}  # fmt: skip
MARKETING_ROWS = {"channels": "Channels linked", "activity": "Posts by channel",
                  "promoted": "Products promoted", "segments": "Segments targeted",
                  "themes": "Recurring themes", "offers": "Promotions",
                  "campaigns": "Campaigns", "blog": "Content pages dated (90 days)",
                  "email": "Email & distribution", "seo": "Search & content",
                  "changes": "Changes since last run"}  # fmt: skip
CHANNELS = ("Website", "Blog", "YouTube", "LinkedIn", "Instagram", "Facebook", "X", "TikTok",
            "Ads")  # fmt: skip
PROFILE_ROWS: list[tuple[str, list[tuple[str, str]]]] = [
    ("Who", [("business", "description")]),
    ("Sells", [("business", "offerings")]),
    ("For", [("business", "target_market"), ("business", "industries")]),
    ("Company sizes", [("business", "company_sizes")]),
    ("Markets", [("business", "geography")]),
    ("Customers", [("business", "named_customers")]),
    ("Funding", [("business", "total_funding"), ("business", "funding_rounds")]),
    ("Partners", [("business", "partnerships")]),
    ("Marketplaces", [("business", "distribution")]),
    ("Launches", [("business", "announcements")]),
    ("Search & content", [("content", "seo_summary")]),
]  # fmt: skip
MODEL_KEYS = ("customer_type", "revenue_model", "sales_motion", "sold_as", "delivery")
KIND_LABEL = {"shared": "overlap", "yours_only": "only you", "rival_only": "only them"}
CELL = 90  # characters of a table cell
LINE = 160  # characters of a card line
TOP = 4  # items of a list
NOTHING = "<tr><td class=na>Nothing read.</td></tr>"
CLASS_TONE = {"direct": "red", "indirect": "amber", "substitute": "blue", "emerging": "green"}
NOT_PUBLIC = (
    "negotiated prices and discounts, contract values, margins, traffic and "
    "keyword rankings, ad spend and targeting, campaign performance, social reach, "
    "impressions and saves, email open rates"
)
VOICE_ASPECTS = 5  # aspects shown per party
VOICE_SOURCES = ("Reviews from public review sites, forums, official feeds and operator "
                 "imports; robots-blocked sites contribute search snippets only.")  # fmt: skip


def esc(value: Any) -> str:
    return html.escape(str(value))


def short(text: Any, limit: int) -> str:
    words = " ".join(str(text).split())
    return words if len(words) <= limit else words[: limit - 1].rsplit(" ", 1)[0] + "…"


def words(value: Any) -> str:
    return str(value).replace("_", " ")


def flat(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(flat(v) for v in value[:TOP])
    if isinstance(value, dict):
        return ", ".join(f"{k} {flat(v)}" for k, v in value.items() if v not in (None, []))
    return "yes" if value is True else words(value)


def sources(item: dict[str, Any]) -> str:
    urls = list(dict.fromkeys(c["url"] for c in item.get("citations") or [] if c.get("url")))
    return "".join(f'<sup><a href="{esc(u)}">{i + 1}</a></sup>' for i, u in enumerate(urls[:3]))


def known(item: Any) -> bool:
    return isinstance(item, dict) and item.get("status") in ("found", "inferred")


def chip_inferred(item: dict[str, Any]) -> str:
    return ' <span class="chip inf">Inferred</span>' if item.get("status") == "inferred" else ""


def line(item: dict[str, Any], limit: int = LINE) -> str:
    return f"{esc(short(flat(item['value']), limit))}{sources(item)}{chip_inferred(item)}"


def fact(pack: dict[str, Any], *paths: tuple[str, str]) -> dict[str, Any] | None:
    """The first known fact of ``paths`` (facet, key)."""
    for facet, key in paths:
        item = (pack.get(facet) or {}).get(key)
        if known(item):
            return item
    return None


def company(view: dict[str, Any]) -> str:
    you = ((view.get("grid") or {}).get("rows", {}).get("identity") or {}).get("you")
    return (you or f"company {view.get('company_id')}").split(" · ")[0]


def columns(view: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
    """You and the competitors whose sites were read, and each column's display name."""
    names = {"you": "You", **{r["domain"]: r["name"] for r in view.get("rivals") or []}}
    full = {r["domain"] for r in view.get("rivals") or [] if r.get("tier") == "full"}
    return ["you", *(c for c in view["grid"]["columns"] if c in full)], names


def head(cols: list[str], names: dict[str, str]) -> str:
    return "<tr><th></th>" + "".join(f'<th class="col">{esc(names.get(c, c))}</th>'
                                      for c in cols) + "</tr>"  # fmt: skip


def grid(view: dict[str, Any]) -> str:
    cols, names = columns(view)
    body = ""
    for row, label in GRID_ROWS.items():
        cells = view["grid"]["rows"].get(row) or {}
        if not any(cells.get(c) for c in cols):
            continue
        body += f"<tr><th>{label}</th>" + "".join(
            f"<td>{esc(short(cells[c], CELL))}</td>" if cells.get(c) else "<td class=na>—</td>"
            for c in cols) + "</tr>"  # fmt: skip
    return f"<table class=grid>{head(cols, names)}{body}</table>"


def cell(c: dict[str, Any] | None, row: str) -> str:
    if c and c.get("value"):
        chip = chip_inferred(c)
        return f"<td>{esc(short(words(c['value']), CELL))}{chip}</td>"
    if row == "private_pricing":
        return "<td class=na>not public</td>"
    return f'<td class=na title="{esc((c or {}).get("note") or "not known")}">—</td>'


def answered(cells: dict[str, Any], cols: list[str]) -> bool:
    return any((cells.get(c) or {}).get("value") for c in cols)


def compare(view: dict[str, Any], key: str, labels: dict[str, str]) -> str:
    """One of the side-by-side tables (pricing, messaging, funnel) of the view."""
    t = view.get(key)
    if not t:
        return "<p class=na>Not in this analysis; run it again to add it.</p>"
    cols, names = columns(view)
    body = "".join(f"<tr><th>{label}</th>"
                   + "".join(cell(t["rows"][row].get(c), row) for c in cols) + "</tr>"
                   for row, label in labels.items()
                   if row in t["rows"] and (row == "private_pricing"
                                            or answered(t["rows"][row], cols)))  # fmt: skip
    return f"<table class=grid>{head(cols, names)}{body}</table>"


def model(pack: dict[str, Any]) -> str | None:
    parts = [words(f["value"]) for k in MODEL_KEYS if (f := fact(pack, ("business", k)))]
    return " · ".join(dict.fromkeys(parts)) or None


def identity(pack: dict[str, Any]) -> str | None:
    parts = [f"founded {f['value']}" if (f := fact(pack, ("business", "founded_year"))) else None,
             flat(f["value"]) if (f := fact(pack, ("business", "headquarters"))) else None,
             flat(f["value"]) if (f := fact(pack, ("business", "size"))) else None]  # fmt: skip
    return " · ".join(p for p in parts if p) or None


def profile(r: dict[str, Any]) -> str:
    """(A) Who the competitor is, what it sells, to whom, how, with whom."""
    pack = r.get("pack") or {}
    rows = []
    if text := identity(pack):
        rows.append(f"<tr><th>Company</th><td>{esc(text)}</td></tr>")
    if text := model(pack):
        rows.append(f"<tr><th>Business model</th><td>{esc(text)}</td></tr>")
    for label, paths in PROFILE_ROWS:
        if item := fact(pack, *paths):
            rows.append(f"<tr><th>{label}</th><td>{line(item)}</td></tr>")
    if fact(pack, ("business", "partner_programme")):
        rows.append("<tr><th>Programme</th><td>runs a partner, reseller or affiliate "
                    "programme</td></tr>")  # fmt: skip
    chips = f'<span class="chip {CLASS_TONE.get(r["class"], "")}">{esc(r["class"])}</span>'
    if ratings := fact(pack, ("reputation", "ratings")):
        best = ratings["value"][0]
        chips += (f" <span class=chip>★ {best['rating']:g}/{best['scale']:g} "
                  f"{esc(best['source'])}</span>")  # fmt: skip
    return f"""<section class=card><header><h3>{esc(r["name"])}</h3>
<span class=domain>{esc(r["domain"])}</span>{chips}</header>
<table class=facts>{"".join(rows) or NOTHING}</table></section>"""


def offer(r: dict[str, Any]) -> str:
    """(B) What one competitor's product does: features, modules, use cases."""
    pack = r.get("pack") or {}
    parts = []
    for label, key in (("Features", "features"), ("Modules", "modules"),
                       ("Use cases", "use_cases"), ("For", "target_users")):  # fmt: skip
        if item := fact(pack, ("product", key)):
            items = "".join(f"<li>{esc(short(v, 90))}</li>" for v in item["value"][:TOP])
            parts.append(f"<h4>{label}</h4><ul>{items}</ul>")
    if not parts:
        return ""
    return f"<div class=box><h3>{esc(r['name'])}</h3>{''.join(parts)}</div>"


def themes(view: dict[str, Any]) -> str:
    """(C) Who claims which positioning theme, and what follows: overlaps,
    differentiators, open angles."""
    t = view.get("themes") or {}
    m = view.get("positioning_map") or {}
    out = ""
    if t.get("status") == "ready" and t.get("themes"):
        parties = t["parties"]
        names = {"you": "You", **{r["name"]: r["name"] for r in view.get("rivals") or []}}
        th = "".join(f'<th class="col">{esc(names.get(p, p))}</th>' for p in parties)
        rows = ""
        for row in t["themes"]:
            tone = {"shared": "amber", "yours_only": "green"}.get(row["kind"], "")
            rows += (f"<tr><th>{esc(row['theme'])} <span class='chip {tone}'>"
                     f"{KIND_LABEL[row['kind']]}</span></th>")  # fmt: skip
            for p in parties:
                said = row["claimed_by"].get(p)
                rows += (f'<td class=tick title="{esc(said[0]["claim"])}">✓'
                         f'<sup><a href="{esc(said[0]["url"])}">1</a></sup></td>'
                         if said else "<td class=na>·</td>")  # fmt: skip
            rows += "</tr>"
        out += (
            f"<h3 class=sub>Positioning themes</h3>"
            f"<table class=grid><tr><th></th>{th}</tr>{rows}</table>"
        )
    boxes = []
    named = [r for r in m.get("rivals") or [] if known(r.get("name")) and known(r.get("label"))]
    labels = [f"<li><b>{esc(r['name']['value'])}</b> — {line(r['label'], 80)}</li>"
              for r in named]  # fmt: skip
    rival_only = [f"<li><b>{esc(who)}</b> — {esc(', '.join(ts))}</li>"
                  for who, ts in (t.get("rival_differentiators") or {}).items()]  # fmt: skip
    for title, items in (
        ("How they position", labels),
        ("Crowded ground (overlaps)", [f"<li>{esc(x)}</li>" for x in t.get("overlaps") or []]),
        ("Only you claim", [f"<li>{esc(x)}</li>" for x in t.get("your_differentiators") or []]),
        ("Only they claim", rival_only),
        ("Open angles for you", [f"<li>{line(i, 110)}</li>" for i in m.get("open_angles") or []
                                 if known(i)]),
    ):  # fmt: skip
        if items:
            boxes.append(f"<div class=box><h4>{title}</h4><ul>{''.join(items[:6])}</ul></div>")
    if boxes:
        out += f"<div class=boxes>{''.join(boxes)}</div>"
    said = (t.get("consistency") or {}).items()
    ads = [p for p, c in said if known(c.get("ads"))]
    social = []
    for p, c in said:
        if known(c.get("social")):
            v = c["social"]["value"]
            both = ", ".join(v["on_both"]) or "none"
            text = f"{p}'s social posts carry {both} of its site themes"
            social.append(text + (f", and also {', '.join(v['social_only'])}"
                                  if v["social_only"] else ""))  # fmt: skip
    out += ("<p class=foot><b>Consistency across channels</b>: "
            + (f"ads compared with the site for {esc(', '.join(ads))}; " if ads
               else "no ads imported, so ads are not compared with sites; ")
            + (esc("; ".join(social)) if social else "no social post was read with a theme")
            + ".</p>")  # fmt: skip
    return out


def _channel_cell(pack: dict[str, Any], channel: str) -> str:
    """Posts in 90 days on one channel; 'linked' when only its profile is known."""
    chans = (fact(pack, ("marketing", "channels")) or {}).get("value") or {}
    linked = (fact(pack, ("channels", "platforms")) or {}).get("value") or []
    c = chans.get(channel)
    if isinstance(c, dict) and c.get("items"):
        last = f' title="last post {esc(c["last_post"])}"' if c.get("last_post") else ""
        undated = f" <span class=na>+{c['undated']} undated</span>" if c.get("undated") else ""
        return f"<td{last}>{c['items_90d']}{undated}</td>"
    if channel in linked:
        return '<td class=na title="profile linked; no post collected">linked</td>'
    return "<td class=na>·</td>"


def changed(value: dict[str, Any]) -> str:
    """A changes fact as words: "posts YouTube 25→34; themes new: price"."""
    parts = []
    for k, v in value.items():
        if k == "cadence":
            v = [f"{c['channel']} {c['before']}→{c['now']}" for c in v]
            k = "posts (90 days)"
        parts.append(f"{words(k)}: {flat(v)}")
    return "; ".join(parts) or "no change"


def marketing(view: dict[str, Any], rivals: list[dict[str, Any]]) -> str:
    """(E) Where each competitor markets, how much, what it promotes, its campaigns,
    its share of buyer searches and what changed since the last analysis."""
    out = ""
    read = [r for r in rivals if r.get("tier", "full") == "full"]
    if read:
        th = "".join(f'<th class="col">{esc(r["name"])}</th>' for r in read)
        rows = "".join(f"<tr><th>{c}</th>"
                       + "".join(_channel_cell(r.get("pack") or {}, c) for r in read) + "</tr>"
                       for c in CHANNELS)  # fmt: skip
        out += ("<h3 class=sub>Posts in the last 90 days, by channel</h3>"
                f"<table class=grid><tr><th></th>{th}</tr>{rows}</table>")
    out += "<h3 class=sub>Side by side</h3>" + compare(view, "marketing_table", MARKETING_ROWS)
    share = view.get("share_of_search") or {}
    if known(share):
        cols, names = columns(view)
        # The share keys the company by its domain; the view's column is "you".
        own = next((d for d, n in share["value"]["parties"].items() if n == "you"), None)
        def place(q: dict[str, Any], key: str | None) -> str:
            if key in q["found"]:
                return f"<td class=tick>#{q['found'][key]}</td>"
            if places := (q.get("named") or {}).get(key):
                return f"<td>named #{', #'.join(str(p) for p in places[:3])}</td>"
            return "<td class=na>·</td>"

        body = "".join(
            f"<tr><th>{esc(q['query'])}</th>"
            + "".join(place(q, own if c == "you" else c) for c in cols) + "</tr>"
            for q in share["value"]["queries"])  # fmt: skip
        out += ("<h3 class=sub>Share of search (buyer searches, top 10)</h3>"
                f"<table class=grid>{head(cols, names)}{body}</table>"
                f"<p class=foot>{esc(share.get('note') or '')}.</p>")
    boxes = []
    for r in read:
        pack = r.get("pack") or {}
        items = [f"<li><b>{esc(c['name'])}</b> — {esc(', '.join(c['channels']))}, "
                 f"{esc(c['from'])} to {esc(c['to'])} ({c['items']} posts)</li>"
                 for c in (fact(pack, ("marketing", "campaigns")) or {}).get("value") or []][:TOP]
        if ch := fact(pack, ("marketing", "changes")):
            items.append(f"<li><i>Since last run</i>: "
                         f"{esc(short(changed(ch['value']), LINE))}</li>")
        if items:
            boxes.append(f"<div class=box><h4>{esc(r['name'])}</h4><ul>{''.join(items)}</ul>"
                         "</div>")  # fmt: skip
    if boxes:
        out += f"<h3 class=sub>Campaigns and changes</h3><div class=boxes>{''.join(boxes)}</div>"
    notes = [f"<b>{esc(r['name'])}</b>: {esc(posts['note'])}" for r in read
             if (posts := ((r.get("pack") or {}).get("channels") or {}).get("posts"))
             and posts.get("note")]  # fmt: skip
    if notes:
        out += ("<p class=foot><b>Sources</b> — blog feeds under robots.txt, YouTube through "
                "its API, social posts as the search index holds them (the platforms are "
                "never fetched): " + "; ".join(notes) + ".</p>")  # fmt: skip
    return out


def _social(r: dict[str, Any], key: str) -> Any:
    item = fact(r.get("pack") or {}, ("social", key))
    return item["value"] if item else None


def _pairs(pairs: Any, total: int | None = None) -> str:
    """[[name, n], ...] as "name n" or, given ``total``, "name n%"."""
    out = [f"{p[0]} {round(p[1] * 100 / total)}%" if total else f"{p[0]} {p[1]}"
           for p in pairs or [] if isinstance(p, list) and len(p) == 2]  # fmt: skip
    return ", ".join(out[:TOP])


def social_changed(value: dict[str, Any]) -> str:
    """A social changes fact as words: "frequency Instagram 0.1→0.3/wk; ..."."""
    parts = []
    for k, v in value.items():
        if k in ("frequency", "engagement"):
            unit = "/wk" if k == "frequency" else ""
            v = ", ".join(f"{c['platform']} {c['before']}→{c['now']}{unit}" for c in v)
        elif k == "categories":
            v = ", ".join(f"{c['category']} {c['before']}→{c['now']}%" for c in v)
        else:
            v = flat(v)
        parts.append(f"{words(k)}: {v}")
    return "; ".join(parts) or "no change"


SOCIAL_PLATFORMS = ("LinkedIn", "Instagram", "Facebook", "X", "TikTok", "YouTube")
ACCOUNT_SOURCE = {"user": "given by you", "import": "imported", "site": "linked from its site"}


def _private_box(you: dict[str, Any]) -> str:
    """Your connected accounts' private metrics: shown, never compared."""
    private = you.get("private") or {}
    items = []
    for p, v in (private.get("value") or {}).items() if known(private) else []:
        metrics = ", ".join(f"{words(k)} {m['median']:g}" for k, m in (v.get("metrics") or {})
                            .items())  # fmt: skip
        audience = "; ".join(f"{k} {_pairs(a[:3])}" for k, a in (v.get("audience") or {})
                             .items() if a)  # fmt: skip
        items.append(f"<li><b>{esc(p)}</b>: {esc(metrics or 'no private metric given')}"
                     f" (median per post, {v.get('posts', 0)} posts)"
                     + (f"; audience {esc(audience)}" if audience else "") + "</li>")
    items += [f"<li class=na>{esc(n)}</li>" for n in you.get("notes") or []]
    if not items:
        items = [f"<li class=na>{esc(private.get('note') or 'no account connected')}</li>"]
    return ("<div class=box style='margin-top:12px'><h4>Your accounts — private, only you see "
            "these, never compared</h4><ul>" + "".join(items) + "</ul></div>")  # fmt: skip


def social(rivals: list[dict[str, Any]], you: dict[str, Any] | None = None) -> str:
    """(F) Each competitor's social accounts, how often it posts where, what kind of
    posts, its public engagement and best posts, what changed, and what is private;
    with ``you`` (the view's ``you_social``), the company's own connected accounts as
    the first column and their private metrics apart."""
    read = [r for r in rivals if r.get("tier", "full") == "full"]
    if you:
        read = [{"name": "You", "tier": "full", "pack": {"social": you}}, *read]
    seen = [p for p in SOCIAL_PLATFORMS
            if any(p in (_social(r, "accounts") or {}) or p in (_social(r, "activity") or {})
                   for r in read)]  # fmt: skip
    if not seen:
        return ("<p class=na>No social account or post was found for the competitors read.</p>"
                + (_private_box(you) if you else ""))  # fmt: skip
    th = "<tr><th></th>" + "".join(f'<th class="col">{esc(r["name"])}</th>' for r in read) + \
        "</tr>"  # fmt: skip

    def account(r: dict[str, Any], p: str) -> str:
        a = (_social(r, "accounts") or {}).get(p)
        if not a:
            return "<td class=na>·</td>"
        n = a.get("followers")
        followers = f" · {n:,} followers" if isinstance(n, int) else ""
        label = ACCOUNT_SOURCE.get(a.get("source"), a.get("source"))
        return (f'<td><a href="{esc(a["url"])}">profile</a> '
                f"<span class=chip>{esc(label)}</span>{followers}</td>")  # fmt: skip

    def often(r: dict[str, Any], p: str) -> str:
        a = (_social(r, "activity") or {}).get(p)
        if not a:
            return "<td class=na>·</td>"
        if a.get("note") or not (a.get("posts_90d") or a.get("undated")):
            return '<td class=na title="profile linked; no post collected">linked</td>'
        last = f' title="last post {esc(a["last_post"])}"' if a.get("last_post") else ""
        undated = f" <span class=na>+{a['undated']} undated</span>" if a.get("undated") else ""
        return f"<td{last}>{a['posts_90d']} · {a['per_week']}/wk{undated}</td>"

    def table(fn: Any) -> str:
        return f"<table class=grid>{th}" + "".join(
            f"<tr><th>{p}</th>" + "".join(fn(r, p) for r in read) + "</tr>" for p in seen
        ) + "</table>"  # fmt: skip

    out = ("<h3 class=sub>Official accounts</h3>" + table(account)
           + "<h3 class=sub>Posts in the last 90 days (per week)</h3>" + table(often))
    boxes = []
    for r in read:
        items = []
        mix = _social(r, "categories") or []
        if mix:
            total = sum(n for _, n in mix)
            items.append(f"<li><i>Kinds of post</i>: {esc(_pairs(mix, total))}</li>")
        for p, a in (_social(r, "activity") or {}).items():
            bits = [f"{label} {_pairs(a.get(key))}" for key, label in
                    (("media", "media"), ("hashtags", "hashtags"), ("ctas", "calls to action"))
                    if a.get(key)]  # fmt: skip
            if bits:
                items.append(f"<li><b>{esc(p)}</b>: {esc('; '.join(bits))}</li>")
        for p, e in (_social(r, "engagement") or {}).items():
            median = f"median {e['median']:g}" if e.get("median") is not None else "no median"
            items.append(f"<li><b>{esc(p)}</b> engagement: {esc(median)} ({e['posts']} posts; "
                         f"{esc(', '.join(e['metrics']))})</li>")  # fmt: skip
        for p, posts in (_social(r, "top_posts") or {}).items():
            for post in posts[:1]:
                metrics = ", ".join(f"{post[m]:,} {m}" for m in ("likes", "comments", "shares",
                                                                 "views")
                                    if isinstance(post.get(m), int))  # fmt: skip
                items.append(f'<li><b>{esc(p)}</b> best: <a href="{esc(post["url"])}">'
                             f"{esc(short(post.get('text') or post['url'], 70))}</a> "
                             f"({esc(post.get('media') or 'post')}; {esc(metrics)})</li>")
        if ch := fact(r.get("pack") or {}, ("social", "changes")):
            items.append(f"<li><i>Since last run</i>: "
                         f"{esc(short(social_changed(ch['value']), LINE))}</li>")
        if items:
            boxes.append(f"<div class=box><h4>{esc(r['name'])}</h4><ul>{''.join(items)}</ul>"
                         "</div>")  # fmt: skip
    if boxes:
        out += ("<h3 class=sub>What they post and how it lands</h3>"
                f"<div class=boxes>{''.join(boxes)}</div>")
    if you:
        out += _private_box(you)
    gone = list(dict.fromkeys(g for r in read if r["name"] != "You"
                              for g in _social(r, "unavailable") or []))  # fmt: skip
    if gone:
        out += ("<div class=box style='margin-top:12px'><h4>Not available</h4><ul>"
                + "".join(f"<li>{esc(g)}</li>" for g in gone) + "</ul></div>")  # fmt: skip
    return out


def _voice_card(name: str, p: dict[str, Any]) -> str:
    a = p.get("aspects") or {}
    thin = ' <span class="chip amber">Thin</span>' if p.get("thin") else ""
    span = f"{p['from']} – {p['to']}" if p.get("from") else "undated"
    meta = (f"{p.get('opinions', 0)} opinions in {p.get('items', 0)} reviews · "
            f"{', '.join(p.get('sources') or []) or 'no source'} · {span}")  # fmt: skip
    head = f"<div class=card><header><h3>{esc(name)}</h3>{thin}</header>"
    if not known(a):  # its note already says why, notes included
        return f"{head}<p class=na>{esc(a.get('note') or 'no customer opinions')}</p></div>"
    rows = ""
    # The most talked about first: a stored (JSONB) object does not keep its key order.
    ranked = sorted(a["value"].items(), key=lambda kv: -(kv[1]["pain"] + kv[1]["praise"]))
    for aspect, s in ranked[:VOICE_ASPECTS]:
        q = (s.get("quotes") or [{}])[0]
        said = (f"“{esc(short(q['quote'], CELL))}”<sup><a href=\"{esc(q['url'])}\">1</a></sup>"
                if q.get("quote") else "")  # fmt: skip
        rows += (f"<tr><th>{esc(aspect)}</th><td>{s['pain']} pain · {s['praise']} praise"
                 f"</td><td>{said}</td></tr>")  # fmt: skip
    notes = p.get("notes") or []
    unread = ("<h4>Not read</h4><ul>" + "".join(f"<li>{esc(n)}</li>" for n in notes)
              + "</ul>" if notes else "")  # fmt: skip
    return (f"{head}<p class=domain>{esc(meta)}</p><table class=facts>{rows}</table>"
            f"{unread}</div>")  # fmt: skip


def voice(v: dict[str, Any] | None) -> str:
    """(G) What each party's customers say: its most talked-about aspects with pains,
    praise and a quote, sources and dates, thin when few; then openings and risks."""
    if not v or not v.get("parties"):
        return ("<p class=na>Voice of customer not collected "
                "(POST /v1/companies/{id}/voice).</p>")  # fmt: skip
    names = v.get("names") or {}
    cards = "".join(_voice_card("You" if k == "you" else names.get(k) or k, p)
                    for k, p in v["parties"].items())  # fmt: skip

    def listed(title: str, items: list[dict[str, Any]]) -> str:
        lis = "".join(f"<li><b>{esc(i['aspect'])}</b>: {esc(i['why'])}</li>" for i in items)
        lis = lis or "<li class=na>None found.</li>"
        return f"<div class=box><h4>{title}</h4><ul>{lis}</ul></div>"

    return (f"<div class=cards>{cards}</div><div class=boxes>"
            f"{listed('Openings', v.get('openings') or [])}"
            f"{listed('Risks', v.get('risks') or [])}"
            f"</div><p class=foot>{VOICE_SOURCES}</p>")  # fmt: skip


def render(view: dict[str, Any], rivals: list[dict[str, Any]],
           voice_view: dict[str, Any] | None = None) -> str:  # fmt: skip
    name = company(view)
    if not view.get("grid"):
        body = "<p class=na>No completed analysis yet.</p>"
        meta = ""
    else:
        light = [r for r in view.get("rivals") or [] if r.get("tier") == "light"]
        also = ("<p class=foot><b>Also competing</b> (from discovery only, sites not read): "
                + ", ".join(esc(r["name"]) for r in light) + ".</p>" if light else "")  # fmt: skip
        offers = "".join(offer(r) for r in rivals)
        cards = "".join(profile(r) for r in rivals)
        body = (
            f"<h2>At a glance</h2>{grid(view)}"
            f"<h2>A · Business profiles</h2><div class=cards>{cards}</div>"
            f"<h2>B · Products &amp; pricing</h2>{compare(view, 'pricing_table', PRICING_ROWS)}"
            + (f"<h3 class=sub>What each product does</h3><div class=boxes>{offers}</div>"
               if offers else "")
            + f"<h2>C · Positioning &amp; messaging</h2>"
            f"{compare(view, 'messaging_table', MESSAGING_ROWS)}{themes(view)}"
            f"<h2>D · Website &amp; funnel</h2>{compare(view, 'funnel_table', FUNNEL_ROWS)}"
            f"<h2>E · Marketing &amp; channels</h2>{marketing(view, rivals)}"
            f"<h2>F · Social media</h2>{social(rivals, view.get('you_social'))}"
            f"<h2>G · Voice of customer</h2>{voice(voice_view)}"
            f"{also}<p class=foot><b>Not public</b>, so never estimated: {NOT_PUBLIC}. "
            "A dash: not found on the pages read (hover for why). Numbers link to sources.</p>"
        )  # fmt: skip
        meta = f"{len(rivals)} competitors analysed · {date.today():%d %b %Y}"
    return f"""<!doctype html><html><head><meta charset=utf-8>
<title>Competitor analysis — {esc(name)}</title><style>
:root{{--ink:#1c1f24;--soft:#5b6270;--line:#e6e8ec;--bg:#f6f7f9;--acc:#3b4cca}}
*{{box-sizing:border-box}}body{{font:12px/1.45 Inter,system-ui,sans-serif;color:var(--ink);
max-width:1100px;margin:28px auto;padding:0 20px}}
h1{{font-size:24px;margin:0}}h2{{font-size:15px;text-transform:uppercase;letter-spacing:.06em;
color:var(--acc);margin:30px 0 10px;break-after:avoid}}h3{{margin:0;font-size:15px}}
h3.sub{{font-size:13px;margin:18px 0 8px}}
h4{{margin:8px 0 2px;font-size:10.5px;text-transform:uppercase;letter-spacing:.05em;
color:var(--soft)}}.meta{{color:var(--soft);margin:2px 0 0}}
table{{border-collapse:collapse;width:100%}}th,td{{text-align:left;vertical-align:top;
padding:5px 8px}}.grid{{border:1px solid var(--line);border-radius:8px;overflow:hidden;
table-layout:fixed}}.grid th:first-child{{width:150px}}
.grid th.col{{background:var(--bg);font-weight:600}}.grid tr+tr td,.grid tr+tr th{{border-top:
1px solid var(--line)}}.grid th{{color:var(--soft);font-weight:500}}.grid tr{{break-inside:avoid}}
.na{{color:#a0a6b1}}.tick{{color:#067647;
font-weight:600;text-align:center}}td.na{{text-align:left}}
.boxes{{display:flex;gap:12px;flex-wrap:wrap;margin-top:10px}}.box{{flex:1 1 230px;
background:var(--bg);border-radius:8px;padding:8px 12px;break-inside:avoid}}
ul{{margin:2px 0;padding-left:16px}}li{{margin:2px 0}}
.cards{{display:grid;grid-template-columns:1fr 1fr;gap:12px}}
.card{{border:1px solid var(--line);border-radius:10px;padding:10px 14px;break-inside:avoid}}
.card header{{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap;margin-bottom:4px}}
.domain{{color:var(--soft)}}.facts th{{color:var(--soft);font-weight:500;width:104px;
padding-left:0}}.chip{{font-size:10px;border-radius:10px;padding:1px 7px;
background:var(--bg);color:var(--soft);white-space:nowrap}}
.chip.red{{background:#fde8e8;color:#b42318}}.chip.amber{{background:#fef3e2;color:#b54708}}
.chip.blue{{background:#e8effd;color:#1d4ed8}}.chip.green{{background:#e7f6ec;color:#067647}}
.chip.inf{{background:#eef0fd;color:var(--acc)}}sup a{{color:var(--acc);text-decoration:none;
font-size:9px;margin-left:1px}}.foot{{color:var(--soft);margin-top:12px}}
@media (max-width:700px){{.cards{{grid-template-columns:1fr}}}}
@media print{{body{{margin:0}}}}</style></head><body>
<h1>Competitor analysis — {esc(name)}</h1><p class=meta>{meta}</p>{body}</body></html>"""


def main() -> None:
    data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    view = data.get("view", data)
    out = Path(sys.argv[2])
    out.write_text(render(view, data.get("rivals", []), data.get("voice")), encoding="utf-8")
    if len(sys.argv) > 3:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(out.resolve().as_uri())
            page.pdf(path=sys.argv[3], format="A4", print_background=True,
                     margin={"top": "12mm", "bottom": "12mm", "left": "10mm",
                             "right": "10mm"})  # fmt: skip
            browser.close()


if __name__ == "__main__":
    main()
