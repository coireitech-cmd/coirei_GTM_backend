"""The competitor analysis report (scripts/competitor_analysis_report.py)."""

import importlib.util
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).parents[1] / "scripts" / "competitor_analysis_report.py"
spec = importlib.util.spec_from_file_location("competitor_analysis_report", SCRIPT)
assert spec is not None and spec.loader is not None
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)

URL = "https://globex.example/pricing"


def found(value: Any, status: str = "found") -> dict[str, Any]:
    return {"value": value, "status": status, "note": None,
            "citations": [{"url": URL, "quote": str(value)}]}  # fmt: skip


def cell(value: str | None, note: str | None = None) -> dict[str, Any]:
    return {"value": value, "status": "found" if value else "unavailable", "note": note,
            "sources": 1 if value else 0}  # fmt: skip


def missing(note: str) -> dict[str, Any]:
    return {"value": None, "status": "unavailable", "note": note, "citations": []}


VIEW: dict[str, Any] = {
    "company_id": 7, "analysed_by_job": 12,
    "grid": {"columns": ["you", "globex.example", "initech.example"],
             "rows": {"identity": {"you": "Acme · San Francisco", "globex.example": "Globex"},
                      "pricing": {"you": "$29 a month", "globex.example": "$20 a seat"},
                      "funnel": {"you": None, "globex.example": "free trial"},
                      "positioning": {"you": "x" * 300, "globex.example": "CRM"}}},
    "positioning_map": {"status": "ready",
                        "open_angles": [found("Setup speed", "inferred")]},
    "themes": {"status": "ready", "parties": ["you", "Globex"],
               "themes": [{"theme": "Fast setup", "kind": "shared",
                           "claimed_by": {"you": [{"url": URL, "quote": "q", "claim": "a day"}],
                                          "Globex": [{"url": URL, "quote": "q",
                                                      "claim": "one day"}]}},
                          {"theme": "Dialer", "kind": "rival_only",
                           "claimed_by": {"Globex": [{"url": URL, "quote": "q",
                                                      "claim": "dialer"}]}}],
               "overlaps": ["Fast setup"], "your_differentiators": [],
               "rival_differentiators": {"Globex": ["Dialer"]}, "consistency": {}},
    "pricing_table": {"columns": ["you", "globex.example", "initech.example"], "rows": {
        "price": {"you": cell("$29 a month"), "globex.example": cell("$20 a seat")},
        "pricing_model": {"you": cell("usage_based"), "globex.example": cell("subscription")},
        "offers": {"you": cell(None, "no discount published"),
                   "globex.example": cell("annual or volume discount")},
        "terms": {"you": cell(None, "x"), "globex.example": cell(None, "y")},
        "private_pricing": {"you": cell(None, "not public"),
                            "globex.example": cell(None, "not public")}}},
    "messaging_table": {"columns": ["you", "globex.example"], "rows": {
        "tagline": {"you": cell("CRM in a day"), "globex.example": cell("CRM live in one day")}}},
    "funnel_table": {"columns": ["you", "globex.example"], "rows": {
        "homepage": {"globex.example": cell("hero → features → cta")}}},
    "rivals": [{"domain": "globex.example", "name": "Globex", "class": "direct",
                "tier": "full"},
               {"domain": "initech.example", "name": "Initech", "class": "indirect",
                "tier": "light"}],
}  # fmt: skip
GLOBEX: dict[str, Any] = {
    "domain": "globex.example", "name": "Globex", "class": "direct", "tier": "full",
    "pack": {
        "pricing": {"pricing_summary": found("$20 a month per seat"),
                    "private_pricing": missing("negotiated prices are not public")},
        "content": {"seo_summary": found("Targets competitor searches with 3 comparison "
                                         "pages (vs Acme).", "inferred"),
                    "seo_pages": found(["https://globex.example/acme-vs-globex"])},
        "business": {"customer_type": found("b2b"), "revenue_model": found("subscription"),
                     "partnerships": found(["HubSpot", "Salesforce"])},
        "product": {"features": found(["Power dialer", "Email sync"])},
    },
}  # fmt: skip


def test_render_leads_with_the_grid_and_keeps_text_short() -> None:
    out = report.render(VIEW, [GLOBEX])
    assert "Acme" in out and "<table" in out and "$20 a seat" in out
    assert "—" in out  # an empty cell
    assert "x" * 300 not in out  # long cells are cut
    assert "initech.example</th>" not in out  # discovery-only rivals are not grid columns
    assert "Initech" in out  # but are listed


def test_render_rival_profile_shows_model_partners_and_seo_reading() -> None:
    out = report.render(VIEW, [GLOBEX])
    assert "Targets competitor searches with 3 comparison pages" in out
    assert "acme-vs-globex" not in out
    assert "b2b · subscription" in out and "HubSpot, Salesforce" in out
    assert "Power dialer" in out  # what the product does
    assert f'href="{URL}"' in out and "Inferred" in out


def test_render_has_a_section_per_spec_output_and_no_battlecards() -> None:
    out = report.render(VIEW, [GLOBEX])
    for title in ("A · Business profiles", "B · Products &amp; pricing",
                  "C · Positioning &amp; messaging", "D · Website &amp; funnel"):  # fmt: skip
        assert title in out
    assert out.index("A · ") < out.index("B · ") < out.index("C · ") < out.index("D · ")
    assert "annual or volume discount" in out and "CRM live in one day" in out
    assert "hero → features → cta" in out
    assert "usage based" in out and "usage_based" not in out
    assert "Guarantees &amp; terms" not in out  # nobody's pages answer it: row left out
    assert "Negotiated pricing" in out and "not public" in out
    assert 'title="no discount published"' in out  # why, on hover
    assert "Positioning themes" in out and "overlap" in out and "only them" in out
    assert "Crowded ground" in out and "Fast setup" in out
    for word in ("battlecard", "Talk track", "Where you win", "Raise in the deal"):
        assert word.lower() not in out.lower()


def test_render_says_once_what_is_not_public_instead_of_per_field() -> None:
    out = report.render(VIEW, [GLOBEX])
    assert "negotiated prices are not public" not in out  # no per-field unavailable notes
    assert out.count("Not public") == 1


def test_render_without_a_completed_analysis() -> None:
    out = report.render({"company_id": 7, "grid": None, "positioning_map": None,
                         "rivals": []}, [])  # fmt: skip
    assert "No completed analysis" in out


def test_render_section_e_channels_share_of_search_campaigns_and_sources() -> None:
    posts = {"value": [], "status": "found", "citations": [],
             "note": "blog: from its feed; YouTube: no YouTube API key"}
    rival = {**GLOBEX, "pack": {**GLOBEX["pack"], "channels": {
        "platforms": found(["LinkedIn", "TikTok"]), "posts": posts}, "marketing": {
        "channels": found({"LinkedIn": {"items": 3, "items_90d": 3, "last_post": "2026-11-05"},
                           "Blog": {"items": 2, "items_90d": 1}}),
        "campaigns": found([{"kind": "product", "name": "Agents", "channels": ["Blog", "LinkedIn"],
                             "from": "2026-11-01", "to": "2026-11-05", "items": 3}], "inferred"),
        "changes": found({"channels_added": ["TikTok"]}, "inferred")}}}
    share = found({"queries": [{"query": "best crm", "found": {"globex.example": 2,
                                                              "acme.com": 5}}],
                   "share": {"globex.example": 1, "acme.com": 1},
                   "parties": {"acme.com": "you", "globex.example": "Globex"}}, "inferred")
    view = {**VIEW, "share_of_search": share, "marketing_table": {
        "columns": ["you", "globex.example"],
        "rows": {"promoted": {"you": cell(None, "not collected"),
                              "globex.example": cell("Agents")}}}}  # fmt: skip
    out = report.render(view, [rival])
    assert out.index("D · ") < out.index("E · Marketing &amp; channels") < out.index("Not public")
    assert 'title="last post 2026-11-05">3</td>' in out  # LinkedIn posts in 90 days
    assert "linked</td>" in out  # TikTok: profile linked, no post collected
    assert "Products promoted" in out and "Agents" in out
    assert "best crm" in out and "#2" in out and "#5" in out
    assert "Agents</b> — Blog, LinkedIn, 2026-11-01 to 2026-11-05 (3 posts)" in out
    assert "Since last run" in out and "TikTok" in out
    assert "no YouTube API key" in out
    assert "campaign performance" in out


def test_render_section_f_social_accounts_activity_engagement_and_what_is_private() -> None:
    ig = "https://www.instagram.com/globex/"
    reel = "https://www.instagram.com/reel/AAA/"
    social = {
        "accounts": found({"Instagram": {"url": ig, "source": "user", "followers": 5400},
                           "LinkedIn": {"url": "https://linkedin.com/company/g",
                                        "source": "site"}}),
        "activity": found({"Instagram": {"posts_90d": 4, "per_week": 0.3,
                                         "last_post": "2026-11-10", "undated": 0,
                                         "media": [["reel", 2], ["image", 1]],
                                         "categories": [["Product promotion", 2]],
                                         "themes": [], "hashtags": [["#launch", 2]],
                                         "ctas": [["Book a demo", 1]]},
                           "LinkedIn": {"posts_90d": 0, "note": "linked; no post collected"}}),
        "categories": found([["Product promotion", 3], ["Educational", 1]], "inferred"),
        "engagement": found({"Instagram": {"median": 85, "posts": 4,
                                           "metrics": ["comments", "likes"],
                                           "source": ["Instagram Business Discovery"]}}),
        "top_posts": found({"Instagram": [{"url": reel, "text": "New AI agents <b>",
                                           "media": "reel", "likes": 120, "comments": 8,
                                           "shares": None, "views": None,
                                           "engagement": 128, "category": "Product promotion",
                                           "published": "2026-11-10"}]}),
        "unavailable": found(["reach: private to the account owner",
                              "LinkedIn: no public engagement metric"]),
        "changes": found({"accounts_added": ["Instagram"]}, "inferred"),
    }  # fmt: skip
    rival = {**GLOBEX, "pack": {**GLOBEX["pack"], "social": social}}
    out = report.render(VIEW, [rival])
    assert out.index("E · ") < out.index("F · Social media") < out.index("Not public")
    assert f'href="{ig}"' in out and "5,400 followers" in out and "given by you" in out
    assert "0.3/wk" in out and "linked</td>" in out
    assert "Product promotion 75%" in out and "reel 2" in out
    assert "#launch" in out and "Book a demo" in out
    assert "median 85 (4 posts; comments, likes)" in out
    assert f'href="{reel}"' in out and "120 likes, 8 comments" in out
    assert "&lt;b&gt;" in out  # post text is escaped
    assert "reach: private to the account owner" in out
    assert "accounts added: Instagram" in out


def test_render_section_f_puts_your_connected_accounts_first_and_private_apart() -> None:
    you = {
        "accounts": found({"Instagram": {"url": "https://www.instagram.com/acme/",
                                         "source": "connected", "followers": 9000}}),
        "activity": found({"Instagram": {"posts_90d": 6, "per_week": 0.5, "undated": 0,
                                         "last_post": "2026-11-10"}}),
        "engagement": found({"Instagram": {"median": 212, "posts": 2,
                                           "metrics": ["comments", "likes"], "source": []}}),
        "private": found({"Instagram": {"metrics": {"reach": {"median": 3100, "posts": 2}},
                                        "followers": 9000, "posts": 2,
                                        "audience": {"age": [["25-34", 4000]]}}}),
        "notes": ["Facebook Acme: reconnect the account"],
    }  # fmt: skip
    out = report.render({**VIEW, "you_social": you}, [GLOBEX])
    f = out[out.index("F · Social media"):]
    assert f.index("You</th>") < f.index("Globex</th>")
    assert "0.5/wk" in f and "median 212" in f
    assert "never compared" in f and "reach 3100" in f and "age 25-34 4000" in f
    assert "reconnect the account" in f


def test_render_section_f_without_social_says_so() -> None:
    out = report.render(VIEW, [GLOBEX])
    assert "F · Social media" in out and "No social account or post" in out


def said(pain: int, praise: int, quote: str) -> dict[str, Any]:
    return {"pain": pain, "praise": praise, "pain_share": 0.5, "praise_share": 0.0,
            "quotes": [{"quote": quote, "polarity": "pain",
                        "url": "https://www.g2.com/r"}]}  # fmt: skip


VOICE: dict[str, Any] = {
    "company_id": 7, "voiced_by_job": 14, "aspects": ["support", "price and value"],
    "names": {"you": "Acme", "globex.example": "Globex", "initech.example": "Initech"},
    "parties": {
        "you": {"items": 0, "opinions": 0, "thin": True, "sources": [], "from": None,
                "to": None, "notes": ["no search API key"],
                "aspects": missing("no customer reviews found: no search API key")},
        "globex.example": {
            "items": 4, "opinions": 3, "thin": True, "sources": ["g2.com"],
            "from": "2026-09-01", "to": "2026-11-01",
            "notes": ["www.g2.com: robots.txt forbids reading it; snippet only"],
            "aspects": {**found(None), "value": {"support": said(2, 0, "never <answers>"),
                                                 "price and value": said(1, 0, "too dear")},
                        "note": "thin: 3 customer opinions only"}},
        "initech.example": {"items": 0, "opinions": 0, "thin": True, "sources": [],
                            "from": None, "to": None, "notes": [],
                            "aspects": missing("no customer reviews found")}},
    "openings": [{"aspect": "support", "rivals": ["globex.example"],
                  "why": "globex.example: 67% of its customer opinions complain about "
                         "support; no reviews of yours"}],
    "risks": [],
}  # fmt: skip


def test_render_section_g_voice_of_customer() -> None:
    out = report.render(VIEW, [GLOBEX], VOICE)
    assert "G · Voice of customer" in out
    g = out[out.index("G · Voice of customer"):]
    assert "Globex" in g and "support" in g and "never &lt;answers&gt;" in g  # escaped
    assert "2 pain" in g and "g2.com" in g and "2026-09-01" in g and "Thin" in g
    assert "snippet only" in g and "no search API key" in g
    assert "Openings" in g and "67% of its customer opinions" in g
    assert "robots-blocked sites contribute search snippets only" in g


def test_render_section_g_ranks_aspects_by_mentions_not_key_order() -> None:
    # Stored as JSONB, an object comes back with its shortest keys first.
    value = {"quality": said(0, 1, "fine"), "returns and refunds": said(4, 0, "no refund")}
    party = {**VOICE["parties"]["globex.example"],
             "aspects": {**found(None), "value": value, "note": None}}  # fmt: skip
    g = report.voice({**VOICE, "parties": {"globex.example": party}})
    assert g.index("returns and refunds") < g.index("quality")


def test_render_section_g_without_voice_says_not_collected() -> None:
    out = report.render(VIEW, [GLOBEX])
    g = out[out.index("G · Voice of customer"):]
    assert "not collected" in g
