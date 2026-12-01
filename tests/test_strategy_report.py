"""The strategy report (scripts/strategy_report.py)."""

import importlib.util
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).parents[1] / "scripts" / "strategy_report.py"
spec = importlib.util.spec_from_file_location("strategy_report", SCRIPT)
assert spec is not None and spec.loader is not None
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)

URL = "https://globex.example/pricing"


def item(text: str, facts: list[str], **extra: Any) -> dict[str, Any]:
    return {"text": text, "facts": facts, "status": "inferred", **extra}


def part(**lists: list[dict[str, Any]]) -> dict[str, Any]:
    return {"status": "inferred", "note": None, "dropped": 0, **lists}


PLAY: dict[str, Any] = {
    "rank": 1, "segment": "agencies", "pain": "Slow <b>support</b>", "whose": ["Globex", "Initech"],
    "message": "Setup in a day", "channel": "LinkedIn", "kpi": "Signups",
    "measure": "count of trials per week", "baseline": "12 a week",
    "first_step": "Post the pricing page", "days_30": "Run webinar", "days_60": None,
    "days_90": "Review <i>results</i>",
    "draft": {"format": "email", "subject": "Faster <setup>", "body": "Hi & welcome"},
    "facts": ["f7"], "status": "inferred", "note": "one fact only",
}  # fmt: skip

BODY: dict[str, Any] = {
    "company_id": 7, "job": {"job_id": 3, "status": "done", "stage": "done"},
    "strategy_by_job": 3,
    "assumed": {"customer_type": "b2b", "confirmed": False, "fact": "f3"},
    "unconfirmed": ["target_segments", "customer_type"],
    "inputs": {"analysed_by_job": 2, "voiced_by_job": None,
               "voice_note": "no customer reviews were collected"},
    "facts": [
        {"id": "f3", "party": "you", "name": "Acme", "parts": ["icp"], "label": "Customer type",
         "text": "Acme · Customer type: b2b",
         "citations": [{"url": "profile://answers/customer_type", "quote": "b2b"}],
         "status": "inferred", "confirmed": False, "from": []},
        {"id": "f7", "party": "globex.example", "name": "Globex", "parts": ["positioning"],
         "label": "pricing", "text": "Globex · pricing: $20 a seat",
         "citations": [{"url": URL, "quote": "$20 <b>a seat</b>"}],
         "status": "found", "confirmed": None, "from": []},
        {"id": "f8", "party": "you", "name": "you", "parts": ["plan"], "label": "price position",
         "key": "signal.price", "text": "your entry price $25 vs Globex $20 a seat (higher)",
         "citations": [{"url": URL, "quote": "$20"}], "status": "derived", "confirmed": False,
         "from": ["f3", "f7"]},
    ],
    "parts": {
        "positioning": part(statement=[item("Fast setup <i>for SMBs</i>", ["f7"])],
                            versus=[item("Undercut on price", ["f7"], rival="Globex")],
                            messages=[], proof=[]),
        "icp": part(segments=[item("Small agencies", ["f3"], segment="agencies")]),
        "channels": {"status": "unavailable", "note": "no channel was found", "dropped": 2},
        "plan": part(offer=[item("Free trial", ["f7"])], plays=[PLAY]),
    },
}  # fmt: skip


def test_render_has_the_parts_and_facts_footnotes() -> None:
    out = report.render(BODY)
    for title in ("Your plays", "Offer", "Positioning", "Ideal customer", "Channels"):
        assert title in out
    assert out.index("Positioning") < out.index("Ideal customer") < out.index("Channels")
    assert out.index("Channels") < out.index(">Facts<")
    assert '<a href="#f7">[7]</a>' in out and '<li id="f7">' in out
    assert f'href="{URL}"' in out
    assert "your answer" in out and "profile://" not in out
    assert "Signups" in out and "12 a week" in out
    assert "<title>Strategy — Acme</title>" in out  # name from the you fact
    assert "Strategy — Zed" in report.render(BODY, "Zed")
    assert "&lt;i&gt;for SMBs" in out and "<i>for SMBs" not in out  # escaped
    assert "battlecard" not in out.lower()


def test_render_leads_with_plays_and_their_drafts() -> None:
    out = report.render(BODY)
    assert out.index("Your plays") < out.index("Positioning")
    assert out.index("Your plays") < out.index(">Offer<") < out.index("Positioning")
    play = out[out.index("Your plays") : out.index(">Offer<")]
    assert "customers of Globex, Initech" in play and "Slow &lt;b&gt;support" in play
    assert "<pre class=draft>Faster &lt;setup&gt;\n\nHi &amp; welcome</pre>" in play
    assert "This week:</b> Post the pricing page" in play
    assert "Run webinar" in play and "Review &lt;i&gt;results" in play
    assert "Days 31-60" not in play and "days_60" not in play and "None" not in play
    assert "one fact only" in play and "chip inf" in play and '<a href="#f7">' in play
    assert "Signups" in play and "12 a week" in play


def test_the_plan_note_shows_once_beside_plays_and_drafts_are_monospace() -> None:
    plan = part(plays=[PLAY], note="the model was unavailable")
    out = report.render({**BODY, "parts": {**BODY["parts"], "plan": plan}})
    assert out.count("the model was unavailable") == 1
    css = out[out.index("pre.draft") :].split("}")[0]
    assert "monospace" in css and "font:inherit" not in css


def test_a_play_without_voice_says_so() -> None:
    plays = [{**PLAY, "pain": None, "whose": [], "draft": None}]
    out = report.render({**BODY, "parts": {**BODY["parts"], "plan": part(plays=plays)}})
    assert "no customer voice yet" in out and "<pre" not in out
    none = {**BODY, "parts": {**BODY["parts"], "plan": part(plays=[], note="no play was backed")}}
    assert "no play was backed" in report.render(none)


def test_render_labels_unconfirmed_and_inferred() -> None:
    out = report.render(BODY)
    assert "Assumed: b2b (unconfirmed)" in out and "Stated target market" in out
    assert "no customer reviews were collected" in out
    seg = out[out.index("Small agencies") :]
    assert "chip inf" in seg.split("</li>")[0] and "unconfirmed" in seg.split("</li>")[0]
    fast = out[out.index("Fast setup") :].split("</li>")[0]
    assert "inferred" in fast and "unconfirmed" not in fast


def test_render_unavailable_part_shows_reason_and_dropped_count() -> None:
    out = report.render(BODY)
    assert "no channel was found" in out
    assert "2 suggestions dropped: not backed by a fact" in out


def test_render_shows_whose_pains_and_a_written_part_note() -> None:
    body = {
        **BODY,
        "parts": {
            **BODY["parts"],
            "icp": part(
                lead_pains=[
                    item("Slow support", ["f7"], aspect="support", whose=["Globex", "Initech"])
                ]
            ),
            "plan": {**part(offer=[item("Free trial", ["f7"])]), "note": "no step was backed"},
        },
    }
    out = report.render(body)
    assert "aspect support, customers of Globex, Initech" in out
    assert "no step was backed" in out


def test_only_web_citations_are_links() -> None:
    def link(url: str) -> str:
        return report.cited({"url": url, "quote": "q"})

    assert link(URL).startswith(f'<a href="{URL}">') and link("http://a.example").startswith("<a")
    assert link("profile://buyer_roles") == "your answer: q"
    assert link("upload://reviews.csv") == "upload://reviews.csv: q"
    assert link("javascript:alert(1)") == "javascript:alert(1): q"
    assert link('javascript:"<x>"') == "javascript:&quot;&lt;x&gt;&quot;: q"


def test_facts_name_once_and_unconfirmed_fields_by_label() -> None:
    out = report.render(BODY)
    facts = out[out.index(">Facts<") :]
    assert "<b>Acme</b> · Customer type: b2b" in facts and facts.count("Acme") == 1
    assert "<b>Globex</b> · pricing: $20 a seat" in facts
    assert "price position: your entry price" not in facts  # a signal: its text alone
    assert "your entry price $25 vs Globex $20 a seat (higher)" in facts
    assert "Not yet confirmed by you: Stated target market, Customer type" in out
    assert "target_segments" not in out


def test_render_without_a_strategy() -> None:
    assert "No strategy yet" in report.render({"job": None, "strategy_by_job": None})
    assert "Company 9" in report.render({"company_id": 9, "strategy_by_job": None})
