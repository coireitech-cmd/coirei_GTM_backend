"""Campaign import, conversion definitions, metrics and statistics (campaigns.py): reference
values for every formula, rows rejected and never corrected, definitions never mixed,
ratios never tested, and one company never sees another's rows."""

import math
from datetime import date, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, insert, select

from gtm_crawler import campaigns as c
from gtm_crawler.config import ReasoningSettings
from gtm_crawler.db.models import CampaignMetric, ConversionDefinition, Organization

HEADER = "platform,campaign_id,ad_group_id,ad_id,day,impressions,clicks,spend,conversions,revenue,currency\n"  # noqa: E501
CLICK_ONLY = {"platform": "google", "event_name": "signup", "counting": "one_per_click",
              "attribution_model": "last_click", "click_window_days": 30}  # fmt: skip
EVERY = {**CLICK_ONLY, "counting": "every"}
S = ReasoningSettings()


def org(engine: Engine, name: str) -> int:
    with engine.begin() as conn:
        return int(conn.execute(insert(Organization).values(name=name)
                                .returning(Organization.id)).scalar_one())  # fmt: skip


def csv(*lines: str) -> bytes:
    return (HEADER + "\n".join(lines) + "\n").encode()


# --- reference values --------------------------------------------------------------------


def test_metric_formulas() -> None:
    t = {"impressions": 10_000, "clicks": 250, "spend": 500.0, "conversions": 25,
         "revenue": 2000.0}  # fmt: skip
    assert c.value("ctr", t) == 0.025
    assert c.value("cvr", t) == 0.1
    assert c.value("cpc", t) == 2.0
    assert c.value("cpa", t) == 20.0
    assert c.value("roas", t) == 4.0
    assert c.value("cpa", {**t, "conversions": 0}) is None  # no base: no value
    assert c.value("roas", {**t, "revenue": None}) is None  # missing: not taken as zero


def test_wilson_interval() -> None:
    low, high = c.wilson(50, 100)  # type: ignore[misc]
    assert round(low, 4) == 0.4038 and round(high, 4) == 0.5962
    low, high = c.wilson(0, 20)  # type: ignore[misc]
    assert low == pytest.approx(0, abs=1e-12) and round(high, 4) == 0.1611
    assert c.wilson(0, 0) is None


def test_two_proportion_z_test() -> None:
    got = c.two_proportion(200, 1000, 250, 1000)
    assert got["status"] == "tested"
    assert round(got["z"], 3) == 2.677 and round(got["p_value"], 4) == 0.0074
    assert round(got["diff"], 3) == 0.05
    assert round(got["ci_low"], 4) == 0.0135 and round(got["ci_high"], 4) == 0.0865
    # n·p below 10 in a group: no test.
    assert c.two_proportion(5, 1000, 30, 1000)["status"] == "insufficient_data"
    assert c.two_proportion(995, 1000, 990, 1000)["status"] == "insufficient_data"


def test_benjamini_hochberg() -> None:
    assert [r for r, _ in c.benjamini_hochberg([0.01, 0.04, 0.03, 0.005])] == [True] * 4
    got = c.benjamini_hochberg([0.01, 0.02, 0.03, 0.2])
    assert [r for r, _ in got] == [True, True, True, False]
    assert [round(a, 4) for _, a in got] == [0.04, 0.04, 0.04, 0.2]


def test_sample_size_and_mde() -> None:
    assert c.sample_size(0.10, 0.20) == 3841  # 10% -> 12%, alpha 0.05 two-sided, power 0.8
    assert c.sample_size(0.05, 0.10) == 31234  # the standard tables' figure
    mde = c.mde_at(0.10, 3841)
    assert 0.199 < mde <= 0.2001
    assert c.mde_at(0.10, 10) > 5  # ten trials a variant: only a huge change shows
    assert c.mde_at(0.10, 1) == math.inf


# --- import ------------------------------------------------------------------------------


def test_rows_that_cannot_be_right_are_rejected_and_listed(engine: Engine) -> None:
    o = org(engine, "Import Co")
    got = c.import_campaigns(engine, csv(
        "google,c1,,,2026-11-01,1000,50,25.5,5,100,USD",
        "google,c1,,,2026-11-02,100,150,10,1,0,USD",   # clicks above impressions
        "google,c1,,,2026-11-03,1000,-5,10,1,0,USD",   # negative
        "google,c1,,,2026-11-04,1000,50,10,1,0,XYZ",   # unknown currency
        "google,c1,,,,1000,50,10,1,0,USD",             # no date
        "google,c1,,,2026-11-01,999,40,10,1,0,USD",    # same key twice
        "google,c2,,,2026-11-01,1000,10,5,12,0,USD",   # conversions > clicks, click-only
    ), "ops", o, CLICK_ONLY)  # fmt: skip
    assert got["stored"] == 1 and got["added"] == 1
    reasons = {r["line"]: r["reasons"] for r in got["rejected"]}
    assert reasons == {
        3: ["clicks above impressions"], 4: ["a negative value"],
        5: ["unknown currency 'XYZ'"], 6: ["missing or invalid date (YYYY-MM-DD)"],
        7: ["the same platform, campaign, ad group, ad and day twice"],
        8: ["conversions above clicks under one-per-click, click-only counting"]}  # fmt: skip
    with engine.connect() as conn:
        stored = conn.execute(select(CampaignMetric).where(
            CampaignMetric.organization_id == o)).one()  # fmt: skip
    assert stored.impressions == 1000 and float(stored.spend) == 25.5  # as given, not changed
    again = c.import_campaigns(engine, csv(
        "google,c1,,,2026-11-01,1000,50,25.5,5,100,USD",
        "google,c1,,,2026-11-02,100,150,10,1,0,USD",
        "google,c1,,,2026-11-03,1000,-5,10,1,0,USD",
        "google,c1,,,2026-11-04,1000,50,10,1,0,XYZ",
        "google,c1,,,,1000,50,10,1,0,USD",
        "google,c1,,,2026-11-01,999,40,10,1,0,USD",
        "google,c2,,,2026-11-01,1000,10,5,12,0,USD",
    ), "ops", o, CLICK_ONLY)  # fmt: skip
    assert again["import_id"] == got["import_id"] and again["added"] == 0  # idempotent


def test_conversions_above_clicks_are_kept_unless_click_only_and_once_per_click(
        engine: Engine) -> None:  # fmt: skip
    line = "meta,c9,,,2026-11-01,1000,10,5,12,0,USD"
    assert c.import_campaigns(engine, csv(line), "ops", org(engine, "Def Co"), EVERY
                              )["stored"] == 1  # fmt: skip
    view = {**CLICK_ONLY, "includes_view_through": True, "view_window_days": 1}
    assert c.import_campaigns(engine, csv(line), "ops", org(engine, "Def Co 2"), view
                              )["stored"] == 1  # fmt: skip
    assert c.import_campaigns(engine, csv(line), "ops", org(engine, "Def Co 3"), CLICK_ONLY
                              )["stored"] == 0  # fmt: skip


# --- overlapping imports: one canonical row per grain ------------------------------------


def totals(engine: Engine, o: int) -> tuple[int, int]:
    got = c.rows(engine, o)
    return sum(r["impressions"] for r in got), len(got)


def test_an_overlapping_import_is_never_summed(engine: Engine) -> None:
    o = org(engine, "Overlap Co")
    first = c.import_campaigns(engine, csv("google,c1,,,2026-11-01,1000,50,25,5,,USD",
                                           "google,c1,,,2026-11-02,1000,50,25,5,,USD"),
                               "ops", o, CLICK_ONLY)  # fmt: skip
    # A second file covering one of the same days with the same numbers, plus a new day.
    second = c.import_campaigns(engine, csv("google,c1,,,2026-11-02,1000,50,25,5,,USD",
                                            "google,c1,,,2026-11-03,1000,50,25,5,,USD"),
                                "ops", o, CLICK_ONLY)  # fmt: skip
    assert second["import_id"] != first["import_id"]
    assert second["duplicates"] == 1 and second["added"] == 1 and second["rejected"] == []
    assert totals(engine, o) == (3000, 3)


def test_a_conflicting_row_is_rejected_unless_replaced(engine: Engine) -> None:
    o = org(engine, "Conflict Co")
    first = c.import_campaigns(engine, csv("google,c1,,,2026-11-01,1000,50,25,5,,USD"),
                               "ops", o, CLICK_ONLY)  # fmt: skip
    changed = csv("google,c1,,,2026-11-01,1200,60,30,6,,USD")
    got = c.import_campaigns(engine, changed, "ops", o, CLICK_ONLY)
    assert got["added"] == 0 and got["conflicts"] == 1
    assert got["rejected"] == [{"line": 2, "reasons": [
        f"conflicts with import {first['import_id']}: re-import with replace to supersede it"]}]
    assert totals(engine, o) == (1000, 1)  # the stored row still stands
    got = c.import_campaigns(engine, changed, "ops", o, CLICK_ONLY, replace=True)
    assert got["added"] == 1 and got["superseded"] == 1 and got["rejected"] == []
    assert totals(engine, o) == (1200, 1)
    with engine.connect() as conn:
        old = conn.execute(select(CampaignMetric).where(
            CampaignMetric.organization_id == o,
            CampaignMetric.import_id == first["import_id"])).one()  # fmt: skip
    assert old.superseded_by == got["import_id"] and old.impressions == 1000  # kept


def test_a_different_conversion_definition_is_a_conflict(engine: Engine) -> None:
    o = org(engine, "Definition Conflict Co")
    line = "google,c1,,,2026-11-01,1000,50,25,5,,USD"
    c.import_campaigns(engine, csv(line), "ops", o, CLICK_ONLY)
    got = c.import_campaigns(engine, csv(line), "ops", o, EVERY)
    assert got["conflicts"] == 1 and got["added"] == 0


def test_levels_are_never_mixed_for_one_campaign_and_day(engine: Engine) -> None:
    o = org(engine, "Level Co")
    inside = c.import_campaigns(engine, csv("google,c1,,,2026-11-01,1000,50,25,,,USD",
                                            "google,c1,g1,a1,2026-11-01,600,30,15,,,USD"),
                                "ops", o, None)  # fmt: skip
    assert inside["added"] == 1
    assert inside["rejected"] == [{"line": 3, "reasons": [
        "campaign c1 on 2026-11-01 at two levels (campaign and ad) in one file"]}]
    across = c.import_campaigns(engine, csv("google,c1,g1,a1,2026-11-01,600,30,15,,,USD"),
                                "ops", o, None)  # fmt: skip
    assert across["conflicts"] == 1 and totals(engine, o) == (1000, 1)
    replaced = c.import_campaigns(engine, csv("google,c1,g1,a1,2026-11-01,600,30,15,,,USD",
                                              "google,c1,g1,a2,2026-11-01,400,20,10,,,USD"),
                                  "ops", o, None, replace=True)  # fmt: skip
    assert replaced["added"] == 2 and replaced["superseded"] == 1
    assert totals(engine, o) == (1000, 2)  # ad rows replace the campaign row, not add to it


def test_conversions_need_a_definition(engine: Engine) -> None:
    o = org(engine, "No Def Co")
    with pytest.raises(c.CampaignImportError, match="conversion definition"):
        c.import_campaigns(engine, csv("google,c1,,,2026-11-01,1000,50,25,5,,USD"), "ops", o,
                           None)  # fmt: skip
    # Without conversions, no definition is needed.
    got = c.import_campaigns(engine, csv("google,c1,,,2026-11-01,1000,50,25,,,USD"), "ops", o,
                             None)  # fmt: skip
    assert got["stored"] == 1 and got["conversion_definition_id"] is None
    with pytest.raises(c.CampaignImportError, match="attribution_label"):
        c.import_campaigns(engine, csv("google,c1,,,2026-11-01,1000,50,25,5,,USD"), "ops", o,
                           {**CLICK_ONLY, "attribution_model": "other"})  # fmt: skip
    with pytest.raises(c.CampaignImportError, match="operator"):
        c.import_campaigns(engine, csv("google,c1,,,2026-11-01,1000,50,25,,,USD"), " ", o, None)


def test_the_definition_is_stored_with_the_import(engine: Engine) -> None:
    o = org(engine, "Stored Def Co")
    got = c.import_campaigns(engine, csv("google,c1,,,2026-11-01,1000,50,25,5,,USD"), "ops", o,
                             {**CLICK_ONLY, "attribution_model": "data_driven"})  # fmt: skip
    with engine.connect() as conn:
        d = conn.execute(select(ConversionDefinition).where(
            ConversionDefinition.id == got["conversion_definition_id"])).one()  # fmt: skip
    assert (d.organization_id, d.import_id, d.counting, d.attribution_model,
            d.click_window_days) == (o, got["import_id"], "one_per_click", "data_driven", 30)


# --- platform exports ---------------------------------------------------------------------

# Header shapes of an Ads Manager daily export and a Google Ads report (title lines first).
META = ('Campaign name,Campaign ID,Ad set ID,Ad ID,Reporting starts,Reporting ends,'
        'Impressions,Reach,Frequency,Clicks (all),Link clicks,Amount spent (INR),'
        'Landing page views,Results,Headline,Body\n'
        'Spring,111,222,333,2026-11-01,2026-11-01,"10,000",8000,1.25,300,200,1500.50,150,9,'
        'Try it free,"Book a demo, today"\n'
        'Spring,111,222,333,2026-11-02,2026-11-08,5000,4000,1.25,100,80,700,60,3,,\n'
        'Total,,,,2026-11-01,2026-11-08,15000,12000,1.25,400,280,2200.50,210,12,,\n')
GOOGLE = ('Campaign performance report\n"November 1, 2026 - November 2, 2026"\n'
          'Campaign ID,Ad group ID,Day,Impr.,Clicks,Cost,Currency code,Conversions,'
          'Conv. value\n'
          '9001,77,2026-11-01,"1,200",60,30.5,USD,4,120\n'
          '9001,77,2026-11-02,1000,50,25,USD,--,--\n')


def test_a_meta_export_maps_its_own_columns(engine: Engine) -> None:
    o = org(engine, "Meta Export Co")
    got = c.import_campaigns(engine, META.encode(), "ops", o, None)
    assert got["detected_format"] == "meta"
    assert got["unmapped"] == ["campaign name", "results"]  # Results' meaning varies: not mapped
    assert got["added"] == 1
    assert {r["line"]: r["reasons"] for r in got["rejected"]} == {
        3: ["not a daily row (reporting starts 2026-11-02, ends 2026-11-08)"],
        4: ["no campaign_id", "not a daily row (reporting starts 2026-11-01, ends 2026-11-08)"]}
    (row,) = c.rows(engine, o)
    assert (row["platform"], row["campaign_id"], row["ad_group_id"], row["ad_id"]) == (
        "meta", "111", "222", "333")
    assert (row["impressions"], row["clicks"], float(row["spend"]), row["currency"]) == (
        10_000, 300, 1500.5, "INR")
    assert (row["reach"], row["frequency"], row["link_clicks"], row["landing_page_views"]) == (
        8000, 1.25, 200, 150)
    assert row["conversions"] is None  # Results was not taken as conversions


def test_an_operator_maps_a_column_explicitly(engine: Engine) -> None:
    o = org(engine, "Mapped Co")
    got = c.import_campaigns(engine, META.encode(), "ops", o, CLICK_ONLY | {"platform": "meta"},
                             columns={"Results": "conversions", "Ad ID": "creative_id"})
    assert got["unmapped"] == ["campaign name"]
    (row,) = c.rows(engine, o)
    assert row["conversions"] == 9 and row["creative_id"] == "333"
    with pytest.raises(c.CampaignImportError, match="not a known column: 'cost_per_result'"):
        c.import_campaigns(engine, META.encode(), "ops", o, None,
                           columns={"Results": "cost_per_result"})  # fmt: skip


def test_a_google_report_skips_its_title_lines(engine: Engine) -> None:
    o = org(engine, "Google Export Co")
    got = c.import_campaigns(engine, GOOGLE.encode(), "ops", o, CLICK_ONLY)
    assert got["detected_format"] == "google" and got["unmapped"] == []
    assert got["added"] == 2 and got["rejected"] == []
    one, two = sorted(c.rows(engine, o), key=lambda r: r["day"])
    assert (one["platform"], one["campaign_id"], one["ad_group_id"], one["impressions"]) == (
        "google", "9001", "77", 1200)
    assert float(one["revenue"]) == 120 and two["conversions"] is None  # "--": no value


def test_creative_text_is_kept_per_creative(engine: Engine) -> None:
    o = org(engine, "Creative Text Co")
    c.import_campaigns(engine, META.encode(), "ops", o, None, columns={"Ad ID": "creative_id"})
    (cr,) = c.creatives(engine, o)
    assert (cr["platform"], cr["creative_id"], cr["headline"], cr["primary_text"]) == (
        "meta", "333", "Try it free", "Book a demo, today")
    assert c.creatives(engine, org(engine, "Other Tenant")) == []


# --- metric kinds and signals -------------------------------------------------------------


def test_cvr_is_a_proportion_only_under_click_only_one_per_click() -> None:
    assert c.metric_kind("cvr", CLICK_ONLY) == "proportion"
    assert c.metric_kind("cvr", EVERY) == "ratio"
    assert c.metric_kind("cvr", {**CLICK_ONLY, "includes_view_through": True}) == "ratio"
    assert c.metric_kind("cvr", None) == "ratio"
    assert c.metric_kind("ctr", None) == "proportion"
    assert {c.metric_kind(m, CLICK_ONLY) for m in ("cpc", "cpa", "roas")} == {"ratio"}


def days(start: date, n: int, **row: Any) -> list[dict[str, Any]]:
    base = {"platform": "google", "campaign_id": "c1", "ad_group_id": "", "ad_id": "",
            "creative_id": None, "currency": "USD", "conversion_definition_id": 1,
            "import_id": "i", "definition": CLICK_ONLY, "revenue": None}  # fmt: skip
    return [{**base, **row, "day": start + timedelta(days=i)} for i in range(n)]


END = date(2026, 11, 28)


def test_a_real_change_is_a_signal_and_ratios_are_never_tested() -> None:
    before = days(END - timedelta(days=27), 14, impressions=10_000, clicks=200, spend=400.0,
                  conversions=20)  # fmt: skip
    now = days(END - timedelta(days=13), 14, impressions=10_000, clicks=300, spend=450.0,
               conversions=30)  # fmt: skip
    got = c.signals(before + now, S)
    by = {i["metric"]: i for i in got["items"]}
    ctr = by["ctr"]
    assert ctr["status"] == "signal" and ctr["significant"] and ctr["practical"]
    assert round(ctr["change"], 2) == 0.5 and ctr["p_adjusted"] < 0.05
    assert ctr["test"].startswith("two-proportion z-test")
    for m in ("cpc", "cpa"):
        assert by[m]["status"] == "not_tested" and "p_value" not in by[m]
        assert by[m]["currency"] == "USD"
    assert "roas" not in by  # no revenue: no value, nothing invented
    assert got["caveats"] == list(c.CAVEATS) and "two-proportion z-test" in got["assumptions"]


def test_small_counts_are_insufficient_and_small_changes_not_practical() -> None:
    few = (days(END - timedelta(days=27), 14, impressions=100, clicks=0, spend=1.0)
           + days(END - timedelta(days=13), 14, impressions=100, clicks=1, spend=1.0))
    by = {i["metric"]: i for i in c.signals(few, S)["items"]}
    assert by["ctr"]["status"] == "insufficient_data" and "p_value" not in by["ctr"]
    tiny = (days(END - timedelta(days=27), 14, impressions=100_000, clicks=5000, spend=1.0)
            + days(END - timedelta(days=13), 14, impressions=100_000, clicks=5250, spend=1.0))
    by = {i["metric"]: i for i in c.signals(tiny, S)["items"]}
    assert by["ctr"]["significant"] and not by["ctr"]["practical"]  # 5%: below 10%
    assert by["ctr"]["status"] == "no_signal"


def test_cpm_and_link_ctr() -> None:
    t = {"impressions": 20_000, "clicks": 400, "spend": 300.0, "link_clicks": 250}
    assert c.value("cpm", t) == 15.0  # per thousand impressions
    assert c.value("link_ctr", t) == 0.0125
    assert c.value("link_ctr", {**t, "link_clicks": None}) is None  # not exported: no value
    assert c.metric_kind("cpm", None) == "ratio" and c.metric_kind("link_ctr", None) == "proportion"


def test_signals_run_at_every_level_with_their_entity_and_rule() -> None:
    before = (days(END - timedelta(days=27), 14, impressions=10_000, clicks=200, spend=400.0,
                   conversions=20, ad_group_id="g1", ad_id="a1", creative_id="cr1")
              + days(END - timedelta(days=27), 14, impressions=10_000, clicks=200, spend=400.0,
                     conversions=20, ad_group_id="g1", ad_id="a2"))  # fmt: skip
    now = (days(END - timedelta(days=13), 14, impressions=10_000, clicks=300, spend=400.0,
                conversions=20, ad_group_id="g1", ad_id="a1", creative_id="cr1")
           + days(END - timedelta(days=13), 14, impressions=10_000, clicks=200, spend=400.0,
                  conversions=20, ad_group_id="g1", ad_id="a2"))  # fmt: skip
    got = c.signals(before + now, S)
    ctr = {(i["entity_level"], i["entity_id"]): i for i in got["items"] if i["metric"] == "ctr"}
    assert set(ctr) == {("campaign", "c1"), ("ad group", "g1"), ("ad", "a1"), ("ad", "a2"),
                        ("creative", "cr1")}
    assert ctr[("ad", "a1")]["status"] == "signal" and ctr[("ad", "a2")]["status"] == "no_signal"
    assert ctr[("ad", "a1")]["severity"] == "high"  # +50%: over twice the 10% threshold
    assert ctr[("ad", "a2")]["severity"] == "none"
    assert ctr[("ad", "a1")]["campaign_id"] == "c1"
    assert {i["rule_version"] for i in got["items"]} == {c.RULE_VERSION}
    assert "pacing" in got["unavailable_rules"] and "frequency" in got["unavailable_rules"]


def test_volume_changes_are_described_never_tested() -> None:
    before = days(END - timedelta(days=27), 14, impressions=10_000, clicks=200, spend=400.0,
                  conversions=20)  # fmt: skip
    now = days(END - timedelta(days=13), 14, impressions=5_000, clicks=200, spend=600.0,
               conversions=14)  # fmt: skip
    by = {i["metric"]: i for i in c.signals(before + now, S)["items"]}
    for m in ("impressions", "spend", "conversions", "spend_without_results"):
        assert by[m]["status"] == "change" and by[m]["test"] is None and "p_value" not in by[m]
    assert by["impressions"]["change"] == -0.5 and by["impressions"]["severity"] == "medium"
    assert by["spend_without_results"]["change"] == 0.5
    assert by["spend_without_results"]["conversions_change"] == pytest.approx(-0.3)
    steady = c.signals(before + days(END - timedelta(days=13), 14, impressions=10_000,
                                     clicks=200, spend=400.0, conversions=20), S)  # fmt: skip
    assert not {"impressions", "spend", "conversions", "spend_without_results"} & {
        i["metric"] for i in steady["items"]}  # nothing notable: not listed


def test_rows_under_different_definitions_are_never_compared() -> None:
    before = days(END - timedelta(days=27), 14, impressions=10_000, clicks=200, spend=400.0,
                  conversions=20)  # fmt: skip
    now = days(END - timedelta(days=13), 14, impressions=10_000, clicks=300, spend=450.0,
               conversions=30, conversion_definition_id=2, definition=EVERY)  # fmt: skip
    assert c.signals(before + now, S)["items"] == []  # each definition has one period only


def test_cvr_is_tested_only_under_its_definition() -> None:
    def run(definition: dict[str, Any]) -> dict[str, Any]:
        rows = (days(END - timedelta(days=27), 14, impressions=10_000, clicks=200, spend=1.0,
                     conversions=20, definition=definition)
                + days(END - timedelta(days=13), 14, impressions=10_000, clicks=200, spend=1.0,
                       conversions=30, definition=definition))  # fmt: skip
        got: dict[str, Any] = {i["metric"]: i for i in c.signals(rows, S)["items"]}["cvr"]
        return got

    assert run(CLICK_ONLY)["kind"] == "proportion" and "p_value" in run(CLICK_ONLY)
    assert run(EVERY)["status"] == "not_tested" and "p_value" not in run(EVERY)


def test_one_company_never_reads_anothers_rows(engine: Engine) -> None:
    a, b = org(engine, "Tenant A"), org(engine, "Tenant B")
    c.import_campaigns(engine, csv("google,secret,,,2026-11-01,1000,50,25,5,,USD"), "ops", a,
                       CLICK_ONLY)  # fmt: skip
    assert [r["campaign_id"] for r in c.rows(engine, a)] == ["secret"]
    assert c.rows(engine, b) == []
    assert c.signals(c.rows(engine, b), S)["status"] == "unavailable"
