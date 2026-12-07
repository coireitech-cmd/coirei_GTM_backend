"""The console launcher (ads_wizard.py): asked only what it needs, it goes from a brief
to a paused Meta campaign through the API's own routes."""

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select

from gtm_crawler import ads_wizard
from gtm_crawler.api import create_app
from gtm_crawler.db.models import MetaAdsSettings, Recommendation

from .test_meta_ads import SETTINGS
from .test_meta_publish import FOUND, Graph, png, setup


def console(answers: list[str], said: list[str]) -> ads_wizard.Console:
    it: Iterator[str] = iter(answers)

    def inp(prompt: str) -> str:
        said.append(prompt)
        try:
            return next(it)
        except StopIteration:
            raise AssertionError(f"no answer scripted for {prompt!r}") from None

    return ads_wizard.Console(inp, said.append, inp)


def wizard(engine: Engine, graph: Graph) -> ads_wizard.Api:
    app = create_app(SETTINGS, engine, httpx.MockTransport(graph))
    return ads_wizard.Api(TestClient(app))


def test_a_brief_becomes_a_paused_campaign_from_a_few_answers(engine: Engine,
                                                             tmp_path: Path) -> None:
    org, cid, rec, _ = setup(engine, status="proposed", cfg=None)
    (tmp_path / "a.png").write_bytes(png())
    (tmp_path / "b.png").write_bytes(png(1080, 1350))
    graph = Graph(interests=FOUND)
    said: list[str] = []
    answers = [
        "1",                                  # Instant Form
        "https://acme.example/privacy",       # its privacy policy
        "", "12.92", "80.12", "12",           # a radius (the default), lat, lng, km
        "18", "35", "1000",                   # ages, Rs 1000 a day at most
        "y", "autocad", "", "1", "",          # account-wide: search, all kinds, pick 1, done
        "", "",                               # all ad sets, all ads of the first
        "AutoCAD, Revit", "",                 # the two ad sets' interests
        str(tmp_path), "", "", "",            # posters: folder, then one per ad (defaults)
        "500", "",                            # Rs 500 a day, publish
        "",                                   # leave it paused
    ]  # fmt: skip
    got = ads_wizard.run(wizard(engine, graph), engine, console(answers, said), "raj", org)
    assert got is not None and got["status"] == "PAUSED"
    with engine.connect() as c:
        cfg = c.execute(select(MetaAdsSettings.__table__).where(
            MetaAdsSettings.connection_id == cid)).one()
        rec_row = c.execute(select(Recommendation.status, Recommendation.payload)
                            .where(Recommendation.id == rec)).one()  # fmt: skip
    assert (cfg.lead_mode, cfg.daily_cap, cfg.page_id) == ("instant_form", 100000, "p9")
    assert cfg.detailed_targeting["include"] == [
        {"id": "6003", "name": "AutoCAD", "type": "interests"}]
    assert rec_row.status == "accepted"
    assert rec_row.payload["brief"]["ad_sets"][0]["interests"] == ["AutoCAD", "Revit"]
    assert got["daily_budget"] == 50000 and len(got["ads"]) == 3
    assert got["ad_sets"][0]["dropped"] == ["Revit"]
    text = "\n".join(said)
    assert "not found: Revit" in text and "Published, paused" in text
    assert not any(p.endswith("/activate") for _, p, _, _ in graph.calls)


def test_quitting_changes_nothing_more(engine: Engine) -> None:
    org, _, _, _ = setup(engine, status="proposed", cfg=None)
    with pytest.raises(ads_wizard.Stop):
        ads_wizard.run(wizard(engine, Graph()), engine, console(["q"], []), "raj", org)


def test_no_brief_says_what_to_run_first(engine: Engine) -> None:
    said: list[str] = []
    org, _, rec, _ = setup(engine, status="proposed", cfg=None)
    with engine.begin() as c:
        c.execute(Recommendation.__table__.update().where(Recommendation.id == rec)
                  .values(status="rejected"))  # fmt: skip
    assert ads_wizard.run(wizard(engine, Graph()), engine, console([], said), "raj",
                          org) is None  # fmt: skip
    assert "run the pipeline" in said[-1]


def test_load_env_takes_only_gtm_values(tmp_path: Path, monkeypatch: Any) -> None:
    f = tmp_path / ".env"
    f.write_text("GTM__X__Y=1\nMETA_PILOT_TOKEN=secret\nGTM__EMPTY=\n", encoding="utf-8")
    env: dict[str, str] = {}
    monkeypatch.setattr(os, "environ", env)  # never the real one: other tests read it
    ads_wizard.load_env(f)
    assert env == {"GTM__X__Y": "1"}


def test_one_ad_of_one_ad_set_with_one_poster(engine: Engine, tmp_path: Path) -> None:
    org, cid, rec, _ = setup(engine, status="proposed", cfg=None)
    (tmp_path / "only.jpg").write_bytes(png())  # PNG bytes: the type is read, not named
    graph = Graph(interests=FOUND)
    answers = ["1", "https://acme.example/privacy", "", "12.92", "80.12", "12", "18", "35",
               "1000", "n",                   # settings; no account-wide targeting
               "1", "2",                      # ad set 1 only, its 2nd ad only
               "AutoCAD",                     # its interests
               str(tmp_path), "",             # the one poster
               "300", "", ""]  # fmt: skip
    got = ads_wizard.run(wizard(engine, graph), engine, console(answers, []), "raj", org)
    assert got is not None and [a["name"] for a in got["ad_sets"]] == ["No ping-pong"]
    assert len(got["ads"]) == 1
    with engine.connect() as c:
        brief = c.execute(select(Recommendation.payload).where(Recommendation.id == rec)
                          ).scalar_one()["brief"]  # fmt: skip
    (kept,) = brief["ad_sets"]
    assert [v["headline"] for v in kept["variants"]] == ["One link, booked"]
    assert kept["interests"] == ["AutoCAD"]


def test_numbers_pick_in_order_or_all() -> None:
    assert ads_wizard._numbers("3, 1 9 x", ["a", "b", "c"]) == ["a", "c"]
    assert ads_wizard._numbers("", ["a", "b"]) == ["a", "b"]
