"""The GTM strategy as a short, readable report (HTML, and PDF through Chromium): positioning,
who to sell to, where to reach them and a 30-60-90 day plan, each recommendation marked
inferred, tied to the facts it rests on (footnotes to the closing Facts list) and marked
unconfirmed when a fact it cites is an unconfirmed assumption.

    python scripts/strategy_report.py strategy.json out.html [out.pdf]

``strategy.json``: the body of ``GET /v1/companies/{id}/strategy``. Report only.
"""

import html
import json
import sys
from pathlib import Path
from typing import Any

PARTS: dict[str, tuple[str, dict[str, str]]] = {
    "positioning": ("Positioning", {"statement": "Statement", "versus": "Against rivals",
                                    "messages": "Messages", "proof": "Proof points"}),
    "icp": ("Ideal customer", {"segments": "Segments", "personas": "Personas",
                               "lead_pains": "Pains to lead with"}),
    "channels": ("Channels", {"channels": "Where to be", "content": "Content",
                              "rivals_there": "Rivals there"}),
    "plan": ("Offer", {"offer": "Offer"}),
}  # fmt: skip
# Shown first, before the parts: "Your plays" then the offer.
ORDER = ("plan", "positioning", "icp", "channels")
STEPS = (("days_30", "30 days"), ("days_60", "60 days"), ("days_90", "90 days"))
FIELDS = ("rival", "segment", "role", "aspect", "channel", "theme")
OWN_ANSWER = "profile://"
# The profile fields a strategy rests on, as the profile names them.
LABELS = {
    "target_segments": "Stated target market",
    "buyer_roles": "Target audience (roles and teams)",
    "product_positioning": "Main value proposition",
    "market_domain": "Industry",
    "products_services": "Products and services",
    "customer_type": "Customer type",
}


def esc(value: Any) -> str:
    return html.escape(str(value))


def num(fact_id: str) -> str:
    return fact_id.lstrip("f")


def kpi(it: dict[str, Any]) -> str:
    baseline = it.get("baseline") or "no baseline known"
    serves = f" · serves {esc(it['serves'])}" if it.get("serves") else ""
    return f"<br><b>{esc(it['kpi'])}</b>: {esc(it['measure'])} · baseline {esc(baseline)}{serves}"


def chips(it: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> str:
    out = ' <span class="chip inf">inferred</span>'
    if any((by_id.get(f) or {}).get("confirmed") is False for f in it.get("facts") or []):
        out += ' <span class="chip amber">unconfirmed</span>'
    return out


def foot(it: dict[str, Any]) -> str:
    return "".join(f'<sup><a href="#{esc(f)}">[{esc(num(f))}]</a></sup>'
                   for f in it.get("facts") or [])  # fmt: skip


def play(p: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> str:
    who = f"customers of {', '.join(p['whose'])}" if p.get("whose") else ""
    pain = f"{esc(p['pain'])} <span class=meta>({esc(who)})</span>" if p.get("pain") else (
        "<span class=meta>no customer voice yet</span>")  # fmt: skip
    out = (f"<li><b>{esc(p['rank'])}. {esc(p['segment'])}</b>{chips(p, by_id)}{foot(p)}"
           f"<br>Pain: {pain}<br>Message: {esc(p['message'])} · via {esc(p['channel'])}"
           f"<br><b>This week:</b> {esc(p['first_step'])}")  # fmt: skip
    out += "".join(f"<br>{label}: {esc(p[k])}" for k, label in STEPS if p.get(k))
    out += kpi(p)
    d = p.get("draft")
    if d:
        top = d.get("subject") or d.get("headline")
        text = "\n\n".join(esc(x) for x in (top, d.get("subhead"), d.get("body")) if x)
        out += f"<pre class=draft>{text}</pre>"
    if p.get("note"):
        out += f"<br><span class=na>{esc(p['note'])}</span>"
    return out + "</li>"


def plays(plan: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> str:
    out = "<h2>Your plays</h2>"
    note = plan.get("note") or ("" if plan.get("plays") else "no play yet")
    out += f"<p class=na>{esc(note)}</p>" if note else ""
    if plan.get("plays"):
        out += f"<ol>{''.join(play(p, by_id) for p in plan['plays'])}</ol>"
    return out


def row(it: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> str:
    notes = ", ".join(
        [
            *(f"{k} {it[k]}" for k in FIELDS if it.get(k)),
            *([f"customers of {', '.join(it['whose'])}"] if it.get("whose") else []),
        ]
    )
    notes = f" <span class=meta>({esc(notes)})</span>" if notes else ""
    return f"<li>{esc(it['text'])}{notes}{chips(it, by_id)}{foot(it)}</li>"


def section(key: str, p: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> str:
    title, lists = PARTS[key]
    out = f"<h2>{title}</h2>"
    if key != "plan" and (p.get("status") == "unavailable" or p.get("note")):
        out += f"<p class=na>{esc(p.get('note') or 'not available')}</p>"
    for k, label in lists.items():
        if p.get(k):
            out += f"<h3>{label}</h3><ul>{''.join(row(i, by_id) for i in p[k])}</ul>"
    if p.get("dropped"):
        out += f"<p class=na>{p['dropped']} suggestions dropped: not backed by a fact</p>"
    return out


def cited(c: dict[str, Any]) -> str:
    """A web source as a link, the user's own answer as such, anything else (an upload,
    a script URL) as text."""
    url, quote = c.get("url") or "", esc(c.get("quote") or "")
    if url.startswith(OWN_ANSWER):
        return f"your answer: {quote}"
    if url.startswith(("http://", "https://")):
        return f'<a href="{esc(url)}">{esc(url)}</a>: {quote}'
    return f"{esc(url)}: {quote}"


def said(f: dict[str, Any]) -> str:
    """The fact's text, its party's name in bold where it starts it ("Acme · Tagline: …");
    a signal's text says who it is about."""
    name, text = f.get("name") or "", f["text"]
    if name and text.startswith(name + " "):  # not the "you" of "your entry price"
        return f"<b>{esc(name)}</b>{esc(text[len(name) :])}"
    return esc(text)


def facts(body: dict[str, Any]) -> str:
    lis = "".join(
        f'<li id="{esc(f["id"])}">[{esc(num(f["id"]))}] {said(f)}'
        + "".join(f"<br>{cited(c)}" for c in f.get("citations") or []) + "</li>"
        for f in body.get("facts") or [])  # fmt: skip
    return f"<h2>Facts</h2><ol class=facts>{lis}</ol>" if lis else ""


def render(body: dict[str, Any], name: str | None = None) -> str:
    fl = body.get("facts") or []
    by_id = {f["id"]: f for f in fl}
    name = name or next((f["name"] for f in fl if f.get("party") == "you" and f.get("name")),
                        f"Company {body.get('company_id')}")  # fmt: skip
    if body.get("strategy_by_job") is None or not body.get("parts"):
        main = "<p class=na>No strategy yet: run the analysis, then the strategy.</p>"
    else:
        a = body.get("assumed") or {}
        un = body.get("unconfirmed") or []
        inp = body.get("inputs") or {}
        main = (
            (f"<p><b>Assumed: {esc(a['customer_type'])} "
             f"({'confirmed' if a.get('confirmed') else 'unconfirmed'})</b></p>"
             if a.get("customer_type") else "")
            + (f"<p>Not yet confirmed by you: "
               f"{esc(', '.join(LABELS.get(k, k.replace('_', ' ')) for k in un))}</p>"
               if un else "")
            + (f"<p class=na>{esc(inp['voice_note'])}</p>" if inp.get("voice_note") else "")
            + (plays(body["parts"]["plan"], by_id) if "plan" in body["parts"] else "")
            + "".join(section(k, body["parts"][k], by_id) for k in ORDER if k in body["parts"])
            + facts(body)
        )  # fmt: skip
    return f"""<!doctype html><html><head><meta charset=utf-8>
<title>Strategy — {esc(name)}</title><style>
:root{{--ink:#1c1f24;--soft:#5b6270;--line:#e6e8ec;--bg:#f6f7f9;--acc:#3b4cca}}
body{{font:13px/1.5 Inter,system-ui,sans-serif;color:var(--ink);max-width:860px;
margin:28px auto;padding:0 20px}}h1{{font-size:24px;margin:0}}
h2{{font-size:15px;text-transform:uppercase;letter-spacing:.06em;color:var(--acc);
margin:28px 0 8px;break-after:avoid}}h3{{font-size:12px;color:var(--soft);margin:12px 0 2px}}
.meta,.na{{color:var(--soft)}}ul,ol{{margin:2px 0;padding-left:20px}}li{{margin:4px 0;
break-inside:avoid}}.chip{{font-size:10px;border-radius:10px;padding:1px 7px;
background:var(--bg);color:var(--soft)}}.chip.inf{{background:#eef0fd;color:var(--acc)}}
.chip.amber{{background:#fef3e2;color:#b54708}}sup a{{color:var(--acc);text-decoration:none;
font-size:9px;margin-left:2px}}.facts{{font-size:11px;color:var(--soft)}}pre.draft{{white-space:pre-wrap;
background:var(--bg);
border:1px solid var(--line);border-radius:6px;padding:8px;margin:6px 0;
font:12px/1.5 ui-monospace,Consolas,monospace}}
@media print{{body{{margin:0}}}}</style></head><body>
<h1>Strategy — {esc(name)}</h1>{main}</body></html>"""


def main() -> None:
    out = Path(sys.argv[2])
    out.write_text(
        render(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))), encoding="utf-8"
    )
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
