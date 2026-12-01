"""Strategy facts (strategy_facts.py): numbered facts from the profile, the packs, the
customer voice and own social, and the signals derived from them. Pure: no DB, no model."""

from typing import Any

from gtm_crawler.pack import cite, fact, unavailable
from gtm_crawler.strategy_facts import (
    MAX_FACTS,
    MAX_TEXT,
    channel_signal,
    for_part,
    gather,
    number,
    pack_facts,
    price_signal,
    profile_facts,
    segment_signal,
    social_facts,
    theme_signals,
    voice_facts,
    voice_signals,
)

URL = "https://www.g2.com/products/acme/reviews"


def _field(key: str, label: str, value: Any, status: str = "Extracted",
           verified_by: str | None = None, sources: list[dict[str, Any]] | None = None
           ) -> dict[str, Any]:  # fmt: skip
    return {"key": key, "label": label, "value": value, "status": status,
            "verified_by": verified_by, "sources": sources or []}  # fmt: skip


def _bip(fields: list[dict[str, Any]], items: list[dict[str, Any]] | None = None
         ) -> dict[str, Any]:  # fmt: skip
    return {"company_id": 1, "domain": "acme.com", "sections": [
        {"key": "company_profile", "fields": fields},
        {"key": "products_services", "items": items or []},
        {"key": "missing_information", "items": []},
    ]}  # fmt: skip


BIP = _bip([
    _field("company_name", "Company name", "Acme", "Verified", "user"),
    _field("legal_name", "Legal name", "Acme Pvt Ltd"),
    _field("tagline", "Tagline", ["Sell more, faster"], sources=[
        {"url": URL, "quote": "Sell more, faster", "source_type": "model_cited"}]),
    _field("primary_objective", "Primary business objective", "More demos", "Verified", "user"),
    _field("price", "Published prices", None, "Not found"),
    _field("target_segments", "Stated target market", [{"segment": "SMB sales teams"}],
           "Inferred"),
], [_field("product", "Product", "Acme CRM", sources=[{"url": "https://acme.com", "quote": "CRM"}]),
    _field("product", "Product", "Acme Dialer", "Not found")])  # fmt: skip


def test_profile_facts_cite_sources_and_answers() -> None:
    facts = profile_facts(BIP)
    f = {x["label"]: x for x in facts}
    assert f["Tagline"]["confirmed"] is False and f["Tagline"]["citations"][0]["url"] == URL
    assert f["Tagline"]["text"] == "Acme · Tagline: Sell more, faster"
    assert f["Tagline"]["parts"] == ["positioning"] and f["Tagline"]["party"] == "you"
    assert f["Primary business objective"]["citations"] == [
        cite("profile://primary_objective", "your answer")
    ]
    assert f["Primary business objective"]["confirmed"] is True
    assert "Legal name" not in f and "Published prices" not in f
    assert f["Stated target market"]["status"] == "inferred"
    assert f["Stated target market"]["text"].endswith(": SMB sales teams")
    assert f["Company name"]["parts"] == ["positioning", "icp", "channels", "plan"]
    off = f["Offerings"]
    assert off["text"] == "Acme · Offerings: Acme CRM" and off["confirmed"] is False
    assert off["citations"] == [cite("https://acme.com", "CRM")]


def test_profile_fact_text_is_cut() -> None:
    long = _bip([_field("tagline", "Tagline", "x" * 500)])
    assert len(profile_facts(long)[0]["text"]) == MAX_TEXT


PACK: dict[str, Any] = {
    "pricing": {"price_range": fact("Free", [cite("https://p.com/pricing", "Free")]),
                "plans": unavailable("no pricing page")},
    "positioning": {"key_messages": fact(["Easy CRM", "Mobile"], [cite("https://p.com", "Easy")],
                                         "inferred"),
                    "tagline": fact("Grow", [], "found")},
    "channels": {"platforms": fact(["LinkedIn", "X"], [cite("https://p.com", "linkedin")])},
    "marketing": {"channels": fact({"X": {"items_90d": 0, "last_post": None},
                                    "LinkedIn": {"items_90d": 7, "last_post": "2026-11-01"}},
                                   [])},
    "content": {"topics": fact([["sales", 293], ["crm", 95]], [])},
    "funnel": {"free_trial": fact(True, [cite("https://p.com", "Try it free")])},
    "business": {"customer_type": fact("b2b", [])},
}  # fmt: skip


def test_pack_facts_skip_unavailable_and_own_takes_site_facets_only() -> None:
    f = {x["label"]: x for x in pack_facts("p.com", "Pipedrive", PACK)}
    assert f["price range"]["text"] == "Pipedrive · price range: Free"
    assert f["price range"]["parts"] == ["plan"] and f["price range"]["party"] == "p.com"
    assert f["price range"]["confirmed"] is None
    assert "plans" not in f
    assert f["key messages"]["status"] == "inferred"
    assert f["key messages"]["text"] == "Pipedrive · key messages: Easy CRM; Mobile"
    # JSONB order is meaningless: channels ranked by posts
    assert f["channels"]["text"].endswith(": LinkedIn 7 posts/90 days; X 0 posts/90 days")
    assert f["topics"]["text"].endswith(": sales (293); crm (95)")
    assert f["free trial"]["text"].endswith(": yes")
    own = {x["label"] for x in pack_facts("you", "Acme", PACK, own=True)}
    assert own == {"platforms", "topics", "free trial"}


def _aspect(pain: int, praise: int, url: str) -> dict[str, Any]:
    return {"pain": pain, "praise": praise, "pain_share": 0.0, "praise_share": 0.0,
            "quotes": [{"quote": "q", "polarity": "pain", "url": url}]}  # fmt: skip


V: dict[str, Any] = {
    "names": {"you": "Acme", "p.com": "Pipedrive"},
    "parties": {
        "you": {"thin": True, "opinions": 12, "aspects": fact({
            "support": _aspect(1, 0, "https://a/1"), "price and value": _aspect(5, 2, "https://a/2"),
            "speed": _aspect(0, 3, "https://a/3"), "ease of use": _aspect(2, 2, "https://a/4"),
        }, [])},
        "p.com": {"thin": False, "opinions": 0, "aspects": unavailable("no reviews found")},
    },
    "openings": [], "risks": [],
}  # fmt: skip


def test_voice_facts_rank_by_mentions_not_key_order() -> None:
    facts = voice_facts(V)
    assert [x["label"] for x in facts] == ["price and value", "ease of use", "speed"]
    assert facts[0]["text"] == "Acme customers · price and value: 5 pains, 2 praise of 12 " \
        "opinions (thin)"  # fmt: skip
    assert facts[0]["citations"] == [cite("https://a/2", "q")]
    assert facts[0]["parts"] == ["icp", "positioning"] and facts[0]["party"] == "you"
    assert all(x["party"] == "you" for x in facts)  # unavailable party: nothing


def test_social_facts_give_kpi_baselines() -> None:
    s = social_facts({"private": fact({"Instagram": {
        "followers": 1200, "posts": 25, "metrics": {"reach": {"median": 340.0, "posts": 20}}}},
        [cite(URL, "post")])})  # fmt: skip
    assert "1200 followers" in s[0]["text"] and s[0]["parts"] == ["channels", "plan"]
    assert "25 posts read" in s[0]["text"] and "reach median 340.0 per post" in s[0]["text"]
    assert s[0]["citations"] == [cite(URL, "post")]
    assert social_facts({"private": unavailable("no social account connected")}) == []
    assert social_facts(None) == []


def _f(party: str, parts: list[str]) -> dict[str, Any]:
    return {"party": party, "name": party, "parts": parts, "label": "l", "text": "t",
            "citations": [], "status": "found", "confirmed": None, "from": []}  # fmt: skip


def test_number_and_for_part() -> None:
    facts = number([_f("p.com", ["plan"]), _f("you", ["plan", "icp"]),
                    {**_f("you", ["plan"]), "status": "derived"}])  # fmt: skip
    assert [x["id"] for x in facts] == ["f1", "f2", "f3"]
    assert [x["id"] for x in number(facts[:1], 7)] == ["f7"]
    assert [x["id"] for x in for_part(facts, "plan")] == ["f2", "f3", "f1"]
    assert for_part(facts, "plan")[0]["party"] == "you"
    many = number([_f("you", ["icp"]) for _ in range(MAX_FACTS + 5)])
    assert len(for_part(many, "icp")) == MAX_FACTS


BIP_B2B_MODEL = _bip([
    _field("company_name", "Company name", "Acme"),
    _field("market_domain", "Industry", "CRM software", "Verified", "user"),
    _field("customer_type", "Customer type (B2B, B2C, D2C...)", "b2b", "Inferred"),
])  # fmt: skip


def test_gather_assumed_customer_type_unconfirmed() -> None:
    out = gather(BIP_B2B_MODEL, {}, [], {}, None)
    assert out["assumed"] == {"customer_type": "b2b", "confirmed": False, "fact": "f3"}
    assert out["unconfirmed"] == ["products_services", "target_segments", "buyer_roles",
                                  "product_positioning", "customer_type"]  # fmt: skip
    assert [x["id"] for x in out["facts"]] == ["f1", "f2", "f3"]


def test_gather_orders_profile_own_social_voice_rivals() -> None:
    rivals = [{"domain": "p.com", "name": "Pipedrive", "tier": 1, "pack": PACK}]
    social = {"private": fact({"Instagram": {"followers": 9, "posts": 1, "metrics": {}}}, [])}
    out = gather(BIP, PACK, rivals, {"you_social": social}, V)
    kinds = [(x["party"], x["label"]) for x in out["facts"]]
    first_rival = kinds.index(("p.com", "price range"))
    assert kinds.index(("you", "Tagline")) < kinds.index(("you", "platforms")) \
        < kinds.index(("you", "Instagram")) < kinds.index(("you", "price and value")) \
        < first_rival  # fmt: skip
    assert {x["party"] for x in out["facts"][first_rival:] if x["status"] != "derived"} \
        == {"p.com"}  # fmt: skip
    assert out["assumed"] == {"customer_type": None, "confirmed": False, "fact": None}


def _c(who: str, theme: str) -> dict[str, Any]:
    return {"url": f"https://{who}.com/", "quote": f"{who} on {theme}", "claim": theme}


THEMES: dict[str, Any] = {
    "status": "ready",
    "themes": [
        {"theme": "integrations", "kind": "shared", "claimed_by": {
            "you": [_c("you", "integrations")], "Brevo": [_c("brevo", "integrations")],
            "Pipedrive": [_c("pipedrive", "integrations")]}},
        {"theme": "speed", "kind": "yours_only", "claimed_by": {"you": [_c("you", "speed")]}},
        {"theme": "price", "kind": "rival_only",
         "claimed_by": {"Pipedrive": [_c("pipedrive", "price")]}},
    ],
    "overlaps": ["integrations"], "your_differentiators": ["speed"],
    "rival_differentiators": {"Pipedrive": ["price"]},
}  # fmt: skip
MAP = {"status": "ready", "open_angles": [
    {"value": "AI for field sales", "status": "inferred", "citations": [cite(URL, "AI")]},
]}  # fmt: skip


def test_theme_signals_differentiators_crowded_open() -> None:
    s = theme_signals(THEMES, MAP, {})
    assert [x["text"] for x in s] == [
        "only you claim: speed",
        "crowded: integrations claimed by you and 2 rivals",
        "only Pipedrive claims: price",
        "open angle: AI for field sales",
    ]
    assert [x["status"] for x in s] == ["derived", "derived", "derived", "inferred"]
    assert all(x["party"] == "you" and x["parts"] == ["positioning"] for x in s)
    assert s[0]["citations"] == [cite("https://you.com/", "you on speed")]
    assert len(s[1]["citations"]) == 3 and s[3]["citations"] == [cite(URL, "AI")]
    assert theme_signals({"status": "unavailable"}, MAP, {}) == []
    assert theme_signals(None, None, {}) == []


def _price(party: str, name: str, text: str) -> list[dict[str, Any]]:
    pack = {"pricing": {"price_range": fact(text, [cite(f"https://{party}/pricing", text)])}}
    return pack_facts(party, name, pack)


def _my_price(text: str | list[str]) -> list[dict[str, Any]]:
    bip = _bip([_field("company_name", "Company name", "Acme"),
                _field("price", "Published prices", text, sources=[
                    {"url": "https://acme.com/pricing", "quote": str(text)}])])  # fmt: skip
    return profile_facts(bip)


def test_price_signal_free_item_in_a_list_is_a_free_entry() -> None:
    mine = _my_price(["Free tools", "Starter ₹1,600/mo/seat"])
    sig = price_signal(number([*mine, *_price("pipedrive.com", "Pipedrive", "Free")]))
    assert sig is not None and sig["text"] == "your entry price free vs Pipedrive free (same)"


def test_price_signal_free_trial_or_shipping_is_not_a_free_entry() -> None:
    trial = _price("monday.com", "Monday", "14-day free trial, then ₹900/mo/seat")
    sig = price_signal(number([*_my_price("₹585/mo/seat"), *trial]))
    assert sig is not None and sig["text"] == "your entry price ₹585/mo/seat vs Monday " \
        "₹900/mo/seat (lower)"  # fmt: skip
    for text in ("Free trial, then contact sales", "Free shipping on orders over $50",
                 "Risk-free returns"):  # fmt: skip
        sig = price_signal(number([*_my_price("₹585/mo/seat"), *_price("s.com", "Shop", text)]))
        assert sig is not None and "free (" not in sig["text"]
        assert "no subscription price found: Shop" in sig["text"]
        mine = price_signal(number([*_my_price(text), *_price("s.com", "Shop", "₹9/mo")]))
        assert mine is not None
        assert "no subscription price of yours in comparable terms" in mine["text"]
    for text in ("Free 14-day trial, then ₹900/mo/seat", "Try free for 30 days",
                 "Free for 14 days", "free-trial for teams"):  # fmt: skip
        sig = price_signal(number([*_my_price("₹585/mo/seat"), *_price("s.com", "Shop", text)]))
        assert sig is not None and "Shop free" not in sig["text"], text


def test_price_signal_keeps_the_caveat_when_cut() -> None:
    rivals = [_price(f"r{i}.com", f"Rival Company Number {i}", "₹900/mo/seat") for i in range(4)]
    facts = number([*_my_price("₹585/mo/seat"), *(f for r in rivals for f in r),
                    *_price("brevo.com", "Brevo Marketing", "€9/month"),
                    *_price("mailchimp.com", "Mailchimp Email", "$13/month")])  # fmt: skip
    sig = price_signal(facts)
    assert sig is not None and len(sig["text"]) <= MAX_TEXT
    assert "Brevo Marketing" in sig["text"] and "Mailchimp Email" in sig["text"]
    assert sig["text"].endswith("…")  # a cut says so


def test_price_signal_long_caveats_never_cut_away_the_comparison() -> None:
    other = [_price(f"o{i}.com", f"Other Currency Company {i}", "€9/month") for i in range(3)]
    asked = [_price(f"q{i}.com", f"OnRequest Company {i}", "Contact sales") for i in range(2)]
    near = [_price(f"n{i}.com", f"Near Rival {i}", "₹900/mo/seat") for i in range(2)]
    facts = number([*_my_price("₹585/mo/seat"), *(f for r in other + asked + near for f in r)])
    sig = price_signal(facts)
    assert sig is not None and len(sig["text"]) <= MAX_TEXT
    assert "your entry price ₹585/mo/seat vs Near Rival 0 ₹900/mo/seat (lower)" in sig["text"]
    assert "not comparable" in sig["text"] and "no subscription price found" in sig["text"]
    # Names that no longer fit are counted, never left as a partial list.
    many = [_price(f"m{i}.com", f"Very Long Rival Company Name {i}", "€9/month")
            for i in range(8)]  # fmt: skip
    sig = price_signal(number([*_my_price("₹585/mo/seat"), *(f for r in many + near for f in r)]))
    assert sig is not None and len(sig["text"]) <= MAX_TEXT
    assert "not comparable: 8 rivals (other currency, period or basis)" in sig["text"]
    assert "your entry price ₹585/mo/seat vs Near Rival 0" in sig["text"]


def test_price_signal_one_off_price_of_yours_is_not_no_price() -> None:
    for mine in ("$95 a pair", "Price on request"):
        sig = price_signal(number([*_my_price(mine), *_price("p.com", "Pipedrive", "€9/month")]))
        assert sig is not None and sig["text"] == ("price position unavailable: no "
                                                   "subscription price of yours in comparable "
                                                   "terms")  # fmt: skip


def test_signals_resting_on_an_unconfirmed_fact_are_unconfirmed() -> None:
    confirmed = _bip([_field("company_name", "Company name", "Acme"),
                      _field("price", "Published prices", "₹585/mo/seat", "Verified",
                             "user")])  # fmt: skip
    rival = _price("p.com", "Pipedrive", "₹900/mo/seat")
    sig = price_signal(number([*profile_facts(confirmed), *rival]))
    assert sig is not None and sig["confirmed"] is None
    sig = price_signal(number([*_my_price("₹585/mo/seat"), *rival]))  # not verified
    assert sig is not None and sig["confirmed"] is False


def test_price_signal_compares_only_same_terms() -> None:
    facts = number([*_my_price("₹585/mo/seat"), *_price("pipedrive.com", "Pipedrive", "Free"),
                    *_price("brevo.com", "Brevo", "€9/month"),
                    *_price("monday.com", "Monday", "₹900/mo/seat")])  # fmt: skip
    sig = price_signal(facts)
    assert sig is not None
    s = sig["text"]
    assert "Pipedrive" in s and "higher" in s and "Monday" in s and "lower" in s
    assert "not comparable: Brevo" in s
    assert s == ("not comparable: Brevo (other currency, period or basis); your entry "
                 "price ₹585/mo/seat vs Pipedrive free (higher), Monday ₹900/mo/seat "
                 "(lower)")  # fmt: skip
    assert sig["from"] == ["f2", "f3", "f4", "f5"] and sig["status"] == "derived"
    assert sig["parts"] == ["plan"] and len(sig["citations"]) == 4


def test_price_signal_unavailable_without_your_price() -> None:
    sig = price_signal(number(_price("pipedrive.com", "Pipedrive", "₹900/mo/seat")))
    assert sig is not None and sig["text"].startswith("price position unavailable: ")
    assert "no published price of yours" in sig["text"] and sig["from"] == ["f1"]
    alone = price_signal(number([*_my_price("₹585/mo/seat"),
                                 *_price("brevo.com", "Brevo", "€9/month")]))  # fmt: skip
    assert alone is not None and alone["text"].startswith("price position unavailable: ")
    assert "Brevo" in alone["text"]
    shop = price_signal(number([*_my_price("₹585/mo/seat"), *_price("b.com", "Baabuk", "25-200")]))
    assert shop is not None and "no subscription price found: Baabuk" in shop["text"]
    mine = price_signal(number(_my_price("₹585/mo/seat")))
    assert mine is not None and mine["text"].startswith("price position unavailable: no rival")
    assert price_signal([]) is None


def _ch(platforms: list[str], posts: dict[str, int]) -> dict[str, Any]:
    return {"channels": {"platforms": fact(platforms, [cite("https://x/p", "profile")])},
            "marketing": {"channels": fact({k: {"items_90d": n, "last_post": None}
                                            for k, n in posts.items()},
                                           [cite("https://x/m", "post")])}}  # fmt: skip


NOT_COLLECTED = {"note": "linked; no post collected", "items_90d": 0, "last_post": None}


def test_uncollected_channels_are_not_zero_posts() -> None:
    pack = {"marketing": {"channels": fact({"X": NOT_COLLECTED,
                                            "LinkedIn": {"items_90d": 3, "last_post": None}},
                                           [])}}  # fmt: skip
    [f] = pack_facts("p.com", "Pipedrive", pack)
    assert f["text"] == ("Pipedrive · channels: LinkedIn 3 posts/90 days; "
                         "X linked, posts not collected")  # fmt: skip


def test_channel_signal_counts_active_rivals() -> None:
    social = {"private": fact({"Instagram": {"followers": 9, "posts": 4, "metrics": {}}}, [])}
    profiles = _bip([_field("social_profiles", "Social profiles",
                            [{"platform": "x", "url": "https://x.com/acme"}])])  # fmt: skip
    gamma = {"channels": {"platforms": fact(["LinkedIn", "YouTube"], [])},
             "marketing": {"channels": fact({"LinkedIn": NOT_COLLECTED}, [])}}  # fmt: skip
    facts = number([
        *profile_facts(profiles),
        *pack_facts("you", "Acme", {"channels": {"platforms": fact(["LinkedIn"], [])}}, own=True),
        *social_facts(social),
        *pack_facts("a.com", "Alpha", _ch(["LinkedIn", "X"], {"LinkedIn": 7, "X": 0})),
        *pack_facts("b.com", "Beta", _ch(["Instagram"], {"LinkedIn": 2, "Instagram": 0})),
        *pack_facts("g.com", "Gamma", gamma),
    ])  # fmt: skip
    sos = {"status": "inferred", "citations": [cite("https://s/1", "crm #1")], "value": {
        "queries": [{"query": "crm"}, {"query": "best crm"}],
        "share": {"b.com": 1, "acme.com": 2, "a.com": 0},
        "parties": {"acme.com": "you", "a.com": "Alpha", "b.com": "Beta"}}}  # fmt: skip
    s = channel_signal(facts, sos)
    assert [x["text"] for x in s] == [
        # Gamma's LinkedIn posts were not collected: unknown, not an inactive rival
        "LinkedIn: 2 of 2 rivals active (Alpha 7 posts/90 days, Beta 2 posts/90 days); "
        "linked, posts not collected: Gamma; you: linked, no posts read",
        "Instagram: 0 of 1 rivals active; you: active",
        "X: 0 of 1 rivals active; you: linked, no posts read",  # the profile's social_profiles
        "YouTube: no rival's posts read; linked, posts not collected: Gamma; you: not linked",
        "share of search: you 2 of 2 buyer searches, Beta 1 of 2, Alpha 0 of 2",
    ]
    assert all(x["parts"] == ["channels"] and x["status"] == "derived" for x in s)
    assert s[0]["from"] == ["f2", "f4", "f5", "f7", "f8", "f9"]
    assert s[1]["from"] == ["f3", "f6", "f7"] and s[2]["from"] == ["f1", "f4", "f5"]
    assert s[4]["citations"] == [cite("https://s/1", "crm #1")]
    last = channel_signal(facts, unavailable("no search provider configured"))[-1]
    assert last["text"].startswith("YouTube: ")


def test_channel_signal_without_your_channel_data_says_unknown() -> None:
    facts = number(pack_facts("a.com", "Alpha", _ch(["LinkedIn"], {"LinkedIn": 3})))
    assert [x["text"] for x in channel_signal(facts, None)] == [
        "LinkedIn: 1 of 1 rivals active (Alpha 3 posts/90 days); you: unknown (no channel data)"
    ]


def test_voice_signals_from_openings_and_risks() -> None:
    why = "p.com: 30% of its customer opinions complain about price; yours: 5%"
    rival = {
        "thin": False,
        "opinions": 30,
        "aspects": fact({"price and value": _aspect(9, 0, "https://p/1")}, []),
    }
    risk = {"aspect": "speed", "rivals": ["p.com"], "why": "yours: 40% complain"}
    v = {**V, "parties": {**V["parties"], "p.com": rival},
         "openings": [{"aspect": "price and value", "rivals": ["p.com"], "why": why}],
         "risks": [risk]}  # fmt: skip
    facts = number(voice_facts(v))
    s = voice_signals(v, facts)
    assert [x["text"] for x in s] == [
        "opening: price and value — p.com: 30% of its customer opinions complain about price; "
        "yours: 5%",
        "risk: speed — yours: 40% complain",
    ]
    mine = next(f["id"] for f in facts if f["party"] == "you" and f["label"] == "price and value")
    theirs = next(f["id"] for f in facts if f["party"] == "p.com")
    assert s[0]["from"] == [mine, theirs] and s[0]["parts"] == ["positioning", "icp"]
    assert cite("https://p/1", "q") in s[0]["citations"]
    assert voice_signals(None, facts) == []


def test_segment_signal_groups_without_matching() -> None:
    bip = _bip([_field("company_name", "Company name", "Acme"),
                _field("target_segments", "Stated target market", ["SMB sales teams"])
                ])  # fmt: skip
    rivals = [
        *pack_facts("p.com", "Pipedrive", {"positioning": {"for_whom": fact("small firms", [])}}),
        *pack_facts("b.com", "Brevo", {"business": {"customer_type": fact("b2b", []),
                                                    "buyer_roles": fact(["marketers", "b2b"], [])
                                                    }}),
    ]  # fmt: skip
    sig = segment_signal(number([*profile_facts(bip), *rivals]))
    assert sig is not None and sig["text"] == (
        "you name: SMB sales teams; rivals name: Pipedrive: small firms; Brevo: b2b, marketers"
    )
    assert sig["from"] == ["f2", "f3", "f4", "f5"] and sig["parts"] == ["icp"]
    assert segment_signal(number(profile_facts(bip))) is None
    many = [f for i in range(12) for f in pack_facts(f"r{i}.com", f"Rival {i}", {
        "positioning": {"for_whom": fact(f"segment {i} buyers", [])}})]  # fmt: skip
    long = segment_signal(number([*profile_facts(bip), *many]))
    assert long is not None and len(long["text"]) <= MAX_TEXT
    assert long["text"].endswith(" buyers…") and "Rival 0: segment 0 buyers" in long["text"]


def test_text_cut_never_splits_a_number() -> None:
    prefix = "Acme · Tagline: "
    at_space = profile_facts(_bip([_field("tagline", "Tagline", "a" * 199 + " ₹1,600/mo/seat")]))
    assert at_space[0]["text"] == prefix + "a" * 199 + "…"  # "₹1,6" would end at char 220
    glued = profile_facts(_bip([_field("tagline", "Tagline", "a" * 199 + "₹1,600/mo")]))
    assert glued[0]["text"] == prefix + "a" * 199 + "…"
    items = profile_facts(_bip([_field("tagline", "Tagline", ["a" * 150, "b" * 100])]))
    assert items[0]["text"] == prefix + "a" * 150 + "…"  # at the last "; "


def test_gather_numbers_signals_after_facts() -> None:
    rivals = [{"domain": "p.com", "name": "Pipedrive", "tier": 1, "pack": PACK}]
    out = gather(BIP, {}, rivals, {"themes": THEMES, "positioning_map": MAP}, V)
    facts = out["facts"]
    assert [x["id"] for x in facts] == [f"f{i}" for i in range(1, len(facts) + 1)]
    signals = [x for x in facts if x["key"].startswith("signal.")]
    assert signals and facts[-len(signals) :] == signals
    ids = {x["id"] for x in facts}
    assert all(set(s["from"]) <= ids and len(s["citations"]) <= 6 for s in signals)
    assert any(s["text"] == "only you claim: speed" for s in signals)
