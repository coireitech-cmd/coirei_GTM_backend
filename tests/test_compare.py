"""Theme matrix and comparison tables (compare.py)."""

import json
from typing import Any

import httpx

from gtm_crawler.compare import (
    YOU,
    funnel_table,
    marketing_table,
    messaging_table,
    party_evidence,
    pricing_table,
    social_consistency,
    theme_matrix,
    themes,
    tidy,
)
from gtm_crawler.config import LlmSettings, Settings
from gtm_crawler.extract.llm import PageReader
from gtm_crawler.pack import fact, unavailable


def cited(value: Any, url: str) -> dict[str, Any]:
    return fact(value, [{"url": url, "quote": str(value)}])


ACME = "https://acme.example/"
ME = {"positioning": {"tagline": cited("Set up your CRM in a day", ACME),
                      "claims": cited(["No-code automations"], ACME)},
      "ads": {"ads": fact([{"headline": "CRM in a day"}],
                          [{"url": "https://ads.example/1",
                            "quote": "CRM in a day"}])}}  # fmt: skip
GLOBEX = {"positioning": {"tagline": cited("CRM live in one day", "https://globex.example/"),
                          "differentiators": cited(["Built-in dialer"],
                                                   "https://globex.example/f")},
          "business": {"name": cited("Globex", "https://globex.example/")}}  # fmt: skip
INITECH = {"positioning": {"tagline": unavailable("not found")}}
RIVALS = [{"name": "Globex", "pack": GLOBEX}, {"name": "Initech", "pack": INITECH}]


def ids(refs: dict[str, dict[str, Any]], word: str) -> list[str]:
    return [k for k, r in refs.items() if word in r["text"]]


def test_party_evidence_numbers_one_partys_positioning_only() -> None:
    text, refs = party_evidence("Globex", GLOBEX)
    assert len(text.splitlines()) == len(refs) == 2  # tagline, differentiators; not name
    assert {r["competitor"] for r in refs.values()} == {"Globex"}
    assert ids(party_evidence(YOU, ME)[1], "CRM in a day")  # an ad line, for consistency


def tagging(tags: dict[str, list[tuple[str, str, str]]]) -> PageReader:
    """A model tagging each party's lines: party -> [(theme, claim, word in its line)]."""

    def handler(request: httpx.Request) -> httpx.Response:
        user = json.loads(request.content)["messages"][1]["content"]
        lines = [x for x in user.splitlines() if x.startswith("[e")]
        who = next((p for p, ts in tags.items() for _, _, w in ts
                    if any(w in x for x in lines)), None)  # fmt: skip
        answer = {"tags": [{"theme": theme, "claim": claim,
                            "evidence": [x[1:].split("]")[0] for x in lines if w in x]}
                           for theme, claim, w in tags.get(who, [])]}  # fmt: skip
        content = json.dumps(answer)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return PageReader(LlmSettings(base_url="http://localhost:11434/v1", model="m"),
                      httpx.MockTransport(handler))  # fmt: skip


SETTINGS = Settings(llm=LlmSettings(base_url="http://localhost:11434/v1", model="m"))


def test_each_party_tagged_alone_then_overlap_and_differentiators_follow() -> None:
    reader = tagging({
        YOU: [("Ease of use", "CRM in a day", "Set up"), ("ease of use", "ad: a day", "ads:"),
              ("integrations", "no-code automations", "No-code")],
        "Globex": [("ease of use", "live in one day", "one day"),
                   ("speed", "built-in dialer", "dialer"),
                   ("vibes", "not a listed theme", "dialer")],
    })  # fmt: skip
    got = themes(reader, SETTINGS, ME, RIVALS)
    assert got["status"] == "ready"
    kinds = {t["theme"]: t["kind"] for t in got["themes"]}
    assert kinds == {"ease of use": "shared", "speed": "rival_only", "integrations": "yours_only"}
    assert got["overlaps"] == ["ease of use"]
    assert got["your_differentiators"] == ["integrations"]
    assert got["rival_differentiators"] == {"Globex": ["speed"]}
    # Its ads and site share "ease of use"; "integrations" is on its site only.
    mine = got["consistency"][YOU]["ads"]["value"]
    assert mine == {"on_both": ["ease of use"], "ads_only": [], "site_only": ["integrations"]}
    assert got["consistency"]["Globex"]["ads"]["status"] == "unavailable"
    assert got["consistency"][YOU]["social"]["status"] == "unavailable"


def test_tidy_matches_listed_themes_and_wraps_bare_claims() -> None:
    data = tidy({"tags": [{"theme": " AI Automation ", "claim": "agents", "evidence": ["e1"]}]})
    assert data["tags"][0] == {"theme": "AI automation",
                               "claim": {"value": "agents", "evidence": ["e1"]},
                               "evidence": ["e1"]}  # fmt: skip


def claim(who: str) -> list[dict[str, Any]]:
    return [{"value": "x", "citations": [{"url": f"u-{who}", "quote": "q", "competitor": who}]}]


def test_theme_matrix_merges_same_name_and_ignores_unknown_parties() -> None:
    built = {"themes": [{"name": {"value": "Price"}, "claims": claim("Globex")},
                        {"name": {"value": "price "}, "claims": claim(YOU)},
                        {"name": {"value": "Ghost"}, "claims": claim("Nobody")}]}  # fmt: skip
    got = theme_matrix(built, [YOU, "Globex"])
    assert [(t["theme"], t["kind"]) for t in got["themes"]] == [("Price", "shared")]


def test_no_competitor_positioning_means_no_matrix() -> None:
    got = themes(tagging({}), SETTINGS, ME, [{"name": "Initech", "pack": INITECH}])
    assert got["status"] == "unavailable"
    nothing = themes(tagging({}), SETTINGS, ME, RIVALS)
    assert nothing == {"status": "unavailable", "note": "the model tagged no claim with a theme"}


def test_pricing_table_side_by_side_with_reasons_for_unknowns() -> None:
    you = {"pricing": {"price_range": cited("$29-$99 a month", ACME),
                       "private_pricing": unavailable("not public")},
           "funnel": {"free_trial": cited(True, ACME)}}  # fmt: skip
    rival = {"pricing": {"price_range": unavailable("not found on its public pages"),
                         "pricing_summary": cited("From $20 per seat", "https://g.example/p"),
                         "offers": cited(["annual or volume discount"], "https://g.example/p")},
             "product": {"recent_releases": cited(["AI dialer", "Inbox", "Sync", "API", "X"],
                                                  "https://g.example/changelog")}}  # fmt: skip
    got = pricing_table(you, [{"domain": "g.example", "pack": rival},
                              {"domain": "light.example", "pack": {}}])  # fmt: skip
    assert got["columns"] == ["you", "g.example", "light.example"]
    rows = got["rows"]
    assert rows["price"]["you"]["value"] == "$29-$99 a month"
    assert rows["price"]["g.example"]["value"] == "From $20 per seat"  # next known fact
    assert rows["free_trial"]["you"]["value"] == "yes"
    assert rows["offers"]["g.example"]["sources"] == 1
    assert rows["recent_releases"]["g.example"]["value"] == "AI dialer, Inbox, Sync, API"
    assert rows["private_pricing"]["you"] == {"value": None, "status": "unavailable",
                                              "note": "not public", "sources": 0}  # fmt: skip
    assert rows["plans"]["light.example"]["note"].startswith("not read")


def test_messaging_table_shows_trust_counts_and_home_ctas() -> None:
    rival = {"positioning": {"tagline": cited("CRM live in one day", "https://g.example/")},
             "funnel": {"primary_ctas": cited({"home": ["Start free"], "pricing": ["Buy"]},
                                              "https://g.example/")},
             "trust": {"certifications": cited(["SOC 2", "GDPR"], "https://g.example/"),
                       "testimonials": cited(["a", "b"], "https://g.example/"),
                       "logos": unavailable("no customer logos or counts named")}}  # fmt: skip
    got = messaging_table({}, [{"domain": "g.example", "pack": rival}])["rows"]
    assert got["tagline"]["g.example"]["value"] == "CRM live in one day"
    assert got["calls_to_action"]["g.example"]["value"] == "Start free"
    assert got["trust"]["g.example"]["value"] == "SOC 2, GDPR; 2 testimonials"
    assert got["trust"]["you"]["status"] == "unavailable"


def test_funnel_table_reads_sections_forms_and_speed() -> None:
    url = "https://g.example/"
    rival = {"funnel": {
        "homepage": cited([{"kind": "hero", "heading": "H"}, {"kind": "features", "heading": "a"},
                           {"kind": "features", "heading": "b"}, {"kind": "cta", "heading": "c"}],
                          url),
        "forms": cited([{"purpose": "demo"}, {"purpose": "demo"}, {"purpose": "newsletter"}], url),
        "speed": fact({"median_ms": 850, "median_kb": 120}, [], note="observed"),
        "mobile_ready": cited(False, url)},
        "trust": {"testimonials": cited(["a"], url)}}  # fmt: skip
    got = funnel_table({}, [{"domain": "g.example", "pack": rival}])["rows"]
    assert got["homepage"]["g.example"]["value"] == "hero → features → cta"
    assert got["forms"]["g.example"]["value"] == "demo, newsletter"
    assert got["speed"]["g.example"]["value"] == "median 850 ms, 120 KB"
    assert got["mobile_ready"]["g.example"]["value"] == "no"
    assert got["trust"]["g.example"]["value"] == "1 testimonials"


def test_social_consistency_compares_social_post_themes_with_site_themes() -> None:
    matrix = [{"theme": "ease of use", "claimed_by": {"Globex": [{"url": "https://g.example/"}]}},
              {"theme": "speed", "claimed_by": {"Globex": [{"url": "https://g.example/f"}]}}]
    posted = {"ease of use": [{"url": "https://www.linkedin.com/posts/g_1", "quote": "q"}],
              "price": [{"url": "https://x.com/g/status/1", "quote": "q"}]}
    got = social_consistency(matrix, "Globex", posted)
    assert got["value"] == {"on_both": ["ease of use"], "social_only": ["price"],
                            "site_only": ["speed"]}  # fmt: skip
    assert got["citations"][0]["url"] == "https://www.linkedin.com/posts/g_1"
    assert social_consistency(matrix, "Globex", {})["status"] == "unavailable"


def test_marketing_table_shows_channels_activity_campaigns_and_changes() -> None:
    rival = {"channels": {"platforms": cited(["LinkedIn", "YouTube"], "https://g.example/")},
             "marketing": {
                 "channels": cited({"Blog": {"items_90d": 2}, "LinkedIn": {"items_90d": 9}},
                                   "https://g.example/b"),
                 "campaigns": cited([{"name": "Agents", "channels": ["Blog", "LinkedIn"]}],
                                    "https://g.example/b"),
                 "changes": cited({"channels_added": ["YouTube"], "cadence": [
                     {"channel": "LinkedIn", "before": 2, "now": 9}]}, "https://g.example/")}}
    got = marketing_table({}, [{"domain": "globex.example", "pack": rival}])
    cells = {row: got["rows"][row]["globex.example"]["value"] for row in got["rows"]}
    assert cells["channels"] == "LinkedIn, YouTube"
    assert cells["activity"] == "LinkedIn 9, Blog 2 (posts, 90 days)"
    assert cells["campaigns"] == "Agents (Blog, LinkedIn)"
    assert cells["changes"] == "channels added: YouTube; cadence: LinkedIn 2→9"
    assert got["rows"]["promoted"]["you"]["status"] == "unavailable"


def test_a_company_selling_to_people_is_tagged_with_consumer_themes() -> None:
    from gtm_crawler.compare import CONSUMER_THEMES, theme_list, themes_system

    shop = {**ME, "business": {"customer_type": cited("direct_to_consumer", ACME)}}
    assert theme_list(shop) is CONSUMER_THEMES
    assert theme_list(ME) is not CONSUMER_THEMES  # customer type unknown: business list
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        asked.append(body["messages"][0]["content"])
        lines = [x for x in body["messages"][1]["content"].splitlines() if x.startswith("[e")]
        tag = {"tags": [{"theme": "Sustainability", "claim": "recycled",
                         "evidence": [lines[0][1:].split("]")[0]]},
                        {"theme": "data coverage", "claim": "not a consumer theme",
                         "evidence": [lines[0][1:].split("]")[0]]}]}  # fmt: skip
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(tag)}}]})

    reader = PageReader(LlmSettings(base_url="http://localhost:11434/v1", model="m"),
                        httpx.MockTransport(handler))  # fmt: skip
    got = themes(reader, SETTINGS, shop, RIVALS)
    assert asked[0] == themes_system(CONSUMER_THEMES)
    assert {t["theme"] for t in got["themes"]} == {"sustainability"}


def test_only_a_partys_own_pages_say_how_it_positions_itself() -> None:
    pack = {"positioning": {"tagline": cited("CRM live in one day", "https://www.globex.com/"),
                            "claims": cited(["Revenue boost"], "https://getlatka.com/globex"),
                            "pains": cited(["Slow tools"], "https://docs.globex.com/pains")},
            "ads": {"ads": fact([{"headline": "Live in a day"}],
                                [{"url": "https://ads.example/1", "quote": "Live in a day"}])}}
    for domain in ("globex.com", None):  # given, or the one most of its pages are on
        text, refs = party_evidence("Globex", pack, domain)
        assert [r["text"].split(":")[0] for r in refs.values()] == ["tagline", "pains", "ads"]
        assert "getlatka" not in text and "Revenue" not in text
