"""Launch a Meta campaign from the console (``gtm-ads``).

It asks only what it needs and fills in what it already knows (the saved ads settings,
the latest brief, the only ad account or Page), then goes through the same API routes
as the frontend, in process, so every check they make still holds. Steps: company ->
ad account (connected with a System User token when there is none) -> ads settings ->
account-wide detailed targeting (optional) -> the brief's interests -> posters ->
accept -> publish PAUSED -> activate, only when the person types YES.

Enter keeps the value in [brackets]. Money is asked in whole rupees (the ad account's
currency) and sent in its minor unit (paise). The token is read hidden and never shown.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine, select

from .db.models import Organization, Recommendation

IMAGES = (".jpg", ".jpeg", ".png")
LEAD_MODES = ("instant_form", "traffic", "pixel")


class Stop(Exception):
    """The person ended the wizard; nothing more is changed."""


class ApiError(Exception):
    pass


class Console:
    def __init__(self, inp: Callable[[str], str] = input, out: Callable[[str], None] = print,
                 secret: Callable[[str], str] = getpass.getpass) -> None:  # fmt: skip
        self.inp, self.out, self.secret = inp, out, secret

    def ask(self, question: str, default: Any = None) -> str:
        shown = f" [{default}]" if default not in (None, "") else ""
        answer = self.inp(f"{question}{shown}: ").strip()
        if answer.lower() in ("q", "quit", "exit"):
            raise Stop
        return answer or ("" if default is None else str(default))

    def number(self, question: str, default: Any = None, lo: float | None = None,
               hi: float | None = None, kind: type = int) -> Any:  # fmt: skip
        while True:
            try:
                value = kind(self.ask(question, default))
            except ValueError:
                self.out("  a number, please")
                continue
            if (lo is None or value >= lo) and (hi is None or value <= hi):
                return value
            self.out(f"  between {lo} and {hi}, please")

    def yes(self, question: str, default: bool = False) -> bool:
        return self.ask(f"{question} (y/n)", "y" if default else "n").lower().startswith("y")

    def pick(self, question: str, items: list[Any], label: Callable[[Any], str],
             default: int = 0) -> Any:  # fmt: skip
        """One of ``items``; the only one without asking."""
        if len(items) == 1:
            self.out(f"{question}: {label(items[0])}")
            return items[0]
        for n, item in enumerate(items, 1):
            self.out(f"  {n}. {label(item)}")
        return items[self.number(question, default + 1, 1, len(items)) - 1]


class Api:
    def __init__(self, client: Any) -> None:
        self.client = client

    def __call__(self, method: str, path: str, **kw: Any) -> Any:
        got = self.client.request(method, path, **kw)
        if got.status_code >= 400:
            try:
                detail = got.json().get("detail")
            except ValueError:
                detail = got.text
            raise ApiError(f"{got.status_code}: {detail}")
        return got.json()


def briefs(engine: Engine, organization_id: int | None = None) -> list[Any]:
    """Campaign briefs not yet published, newest first, with their company."""
    r, o = Recommendation, Organization
    q = (select(r.id, r.organization_id, r.status, r.payload, r.created_at,
                o.name, o.registrable_domain)
         .join(o, o.id == r.organization_id)
         .where(r.workflow == "campaign", r.status.in_(("proposed", "accepted")))
         .order_by(r.id.desc()))  # fmt: skip
    if organization_id is not None:
        q = q.where(r.organization_id == organization_id)
    with engine.connect() as c:
        rows = c.execute(q).all()
    return [x for x in rows if (x.payload or {}).get("brief")
            and not x.payload.get("published")]  # fmt: skip


def _numbers(answer: str, items: list[Any]) -> list[Any]:
    """The items whose numbers (from 1) the answer names, in list order; all when it
    names none."""
    picked = {int(t) for t in answer.replace(" ", ",").split(",")
              if t.isdigit() and 0 < int(t) <= len(items)}  # fmt: skip
    return [x for n, x in enumerate(items, 1) if n in picked] or list(items)


def _rupees(minor: Any) -> int | None:
    return int(minor) // 100 if minor else None


def _ad_account(api: Api, con: Console, org: int) -> int:
    rows = [c for c in api("GET", f"/v1/companies/{org}/integrations")["connections"]
            if c["account_kind"] == "meta_ad_account" and c["status"] == "connected"]
    if rows:
        row = con.pick("Ad account", rows, lambda c: f"{c['account_name']} ({c['account_id']})")
        return int(row["id"])
    con.out("No Meta ad account is connected for this company yet.")
    while True:
        act = con.ask("Meta ad account id (act_... or the digits)")
        token = con.secret("System User token (hidden, from Business Settings > System "
                           "users > Generate token): ")  # fmt: skip
        try:
            got = api("POST", f"/v1/companies/{org}/integrations/meta/token",
                      json={"token": token.strip(), "ad_account_id": act})  # fmt: skip
        except ApiError as exc:
            con.out(f"  Meta refused: {exc}")
            continue
        if got.get("missing_for_instant_forms"):
            con.out(f"  Note: Instant Forms also need {got['missing_for_instant_forms']}")
        con.out(f"Connected {got['name']} ({got['ad_account']}, {got['currency']}).")
        return int(got["connection_id"])


def _settings(api: Api, con: Console, base: str) -> dict[str, Any]:
    cur = api("GET", f"{base}/ads-settings")["settings"] or {}
    usable = api("GET", f"{base}/meta-assets")
    if not usable["pages"]:
        raise ApiError("the token can use no Facebook Page on this ad account: assign one "
                       "to the system user")  # fmt: skip
    while True:
        pages = usable["pages"]
        at = next((i for i, p in enumerate(pages) if p["id"] == cur.get("page_id")), 0)
        body: dict[str, Any] = {"page_id": con.pick("Facebook Page", pages,
                                                    lambda p: f"{p['name']} ({p['id']})",
                                                    at)["id"]}  # fmt: skip
        mode = cur.get("lead_mode") or "instant_form"
        body["lead_mode"] = con.pick("How leads come in", list(LEAD_MODES), lambda m: {
            "instant_form": "Instant Form inside Facebook/Instagram (name + phone)",
            "traffic": "Clicks to the landing page",
            "pixel": "Conversions the website Pixel records"}[m], LEAD_MODES.index(mode))
        if body["lead_mode"] == "pixel":
            if not usable["pixels"]:
                con.out("  no Pixel on this ad account: pick another way")
                continue
            body["pixel_id"] = con.pick("Pixel", usable["pixels"],
                                        lambda p: f"{p['name']} ({p['id']})")["id"]
            body["custom_event_type"] = con.ask("Pixel event (LEAD, PURCHASE, "
                                                "COMPLETE_REGISTRATION, ...)",
                                                cur.get("custom_event_type") or "LEAD").upper()
        if body["lead_mode"] == "instant_form":
            form = cur.get("lead_form") or {}
            body["lead_form"] = {**form, "privacy_url": con.ask(
                "Privacy policy URL for the form", form.get("privacy_url"))}
        spot = (cur.get("custom_locations") or [None])[0]
        if con.yes("Target a radius around one place (else whole countries)?",
                   bool(spot) or not cur.get("countries")):
            con.out("  (lat, lng: right-click the place in Google Maps)")
            body["custom_locations"] = [{
                "lat": con.number("  latitude", spot and spot["lat"], -90, 90, float),
                "lng": con.number("  longitude", spot and spot["lng"], -180, 180, float),
                "radius_km": con.number("  radius in km", spot and spot["radius_km"] or 10,
                                        1, 80, float)}]  # fmt: skip
            body["countries"] = []
        else:
            body["countries"] = [c.strip().upper() for c in con.ask(
                "Countries (2-letter codes, comma-separated)",
                ",".join(cur.get("countries") or ["IN"])).split(",") if c.strip()]
            body["custom_locations"] = []
        body["age_min"] = con.number("Youngest age", cur.get("age_min") or 18, 13, 65)
        body["age_max"] = con.number("Oldest age", cur.get("age_max") or 65, body["age_min"], 65)
        body["daily_cap"] = 100 * con.number("Most it may spend a day, in rupees",
                                             _rupees(cur.get("daily_cap")), 1)
        try:
            return dict(api("PUT", f"{base}/ads-settings", json=body)["settings"])
        except ApiError as exc:
            con.out(f"  not saved, {exc}; again:")


def _targeting(api: Api, con: Console, base: str, cur: dict[str, Any]) -> None:
    picked = cur.get("detailed_targeting") or {}
    include, exclude = list(picked.get("include") or []), list(picked.get("exclude") or [])

    def names(items: list[dict[str, Any]]) -> str:
        return ", ".join(f"{i.get('name') or i['id']} ({i['type']})" for i in items) or "none"

    con.out(f"Every ad set must match one of: {names(include)}; never: {names(exclude)}")
    if not con.yes("Change this account-wide targeting (job titles, education, interests)?"):
        return
    include, exclude = [], []
    while query := con.ask("Search Meta targeting (Enter when done)", ""):
        kind = con.ask("  kind: interests, behaviors, work_positions, education_statuses, "
                       "life_events, or Enter for all", "")  # fmt: skip
        try:
            found = api("GET", f"{base}/targeting-search",
                        params={"q": query, **({"type": kind} if kind else {})})["items"]
        except ApiError as exc:
            con.out(f"  {exc}")
            continue
        found = [f for f in found if f.get("type")][:15]
        for n, f in enumerate(found, 1):
            size = f.get("audience_size_lower_bound")
            con.out(f"  {n}. {f['name']} ({f['type']})" + (f", {size:,}+ people" if size else ""))
        for token in con.ask("  numbers to add (e.g. 1,3), -n to exclude", "").split(","):
            token = token.strip()
            if token.lstrip("-").isdigit() and 0 < int(token.lstrip("-")) <= len(found):
                f = found[int(token.lstrip("-")) - 1]
                item = {"id": f["id"], "name": f["name"], "type": f["type"]}
                (exclude if token.startswith("-") else include).append(item)
        con.out(f"  must match one of: {names(include)}; never: {names(exclude)}")
    try:
        api("PUT", f"{base}/ads-settings",
            json={"detailed_targeting": {"include": include, "exclude": exclude}})
    except ApiError as exc:
        con.out(f"  targeting not saved, {exc}")


def _brief(api: Api, con: Console, engine: Engine, org: int, who: str) -> Any:
    rows = briefs(engine, org)
    row = con.pick("Campaign brief", rows, lambda x: (
        f"#{x.id} {x.created_at:%d %b %H:%M} ({x.status}): "
        + ", ".join(s["name"] for s in x.payload["brief"]["ad_sets"])))
    brief = row.payload["brief"]
    con.out(f"Landing page: {brief['landing_page']}")
    for n, s in enumerate(brief["ad_sets"], 1):
        con.out(f"\n{n}. Ad set '{s['name']}':")
        for m, v in enumerate(s["variants"], 1):
            con.out(f"   {m}) {v['headline']} | {v['primary_text']}")
    kept = _numbers(con.ask("\nAd sets to run (numbers, e.g. 2; Enter = all)", ""),
                    brief["ad_sets"])  # fmt: skip
    sets, changed = [], len(kept) < len(brief["ad_sets"])
    for s in kept:
        variants = s["variants"]
        if len(variants) > 1:
            variants = _numbers(con.ask(f"Ads to run in '{s['name']}' (numbers; Enter = all)",
                                        ""), variants)  # fmt: skip
            changed |= len(variants) < len(s["variants"])
        now = s.get("interests") or []
        answer = con.ask(f"Meta interests for '{s['name']}' (comma-separated, up to 5)",
                         ", ".join(now))  # fmt: skip
        words = [w.strip() for w in answer.split(",") if w.strip()][:5]
        changed |= words != now
        sets.append({"name": s["name"], "interests": words, "variants": [
            {"headline": v["headline"], "primary_text": v["primary_text"],
             "description": v.get("description") or "", "cta": v["cta"]}
            for v in variants]})  # fmt: skip
    if changed:
        api("PUT", f"/v1/companies/{org}/recommendations/{row.id}/brief",
            json={"edited_by": who, "ad_sets": sets})
    return row, sets


def _posters(api: Api, con: Console, org: int, sets: list[dict[str, Any]],
             folder: str | None) -> dict[str, int]:  # fmt: skip
    while True:
        where = Path(con.ask("Folder with the posters (JPEG/PNG)", folder)).expanduser()
        files = sorted(p for p in where.glob("*") if p.suffix.lower() in IMAGES) \
            if where.is_dir() else []  # fmt: skip
        if files:
            break
        con.out(f"  no JPEG or PNG in {where}")
    for n, p in enumerate(files, 1):
        con.out(f"  {n}. {p.name}")
    ids: dict[Path, int] = {}
    chosen = {}
    slots = [(s["name"], f"{s['name']}/{n}", v["headline"])
             for s in sets for n, v in enumerate(s["variants"], 1)]  # fmt: skip
    for i, (_, key, headline) in enumerate(slots):
        path = files[con.number(f"Poster for ad '{headline}'", i % len(files) + 1,
                                1, len(files)) - 1]  # fmt: skip
        if path not in ids:
            got = api("POST", f"/v1/companies/{org}/creatives", params={"filename": path.name},
                      content=path.read_bytes(),
                      headers={"Content-Type": "image/png" if path.suffix.lower() == ".png"
                               else "image/jpeg"})  # fmt: skip
            if got.get("warning"):
                con.out(f"  {path.name}: {got['warning']}")
            ids[path] = int(got["id"])
        chosen[key] = ids[path]
    return chosen


def run(api: Api, engine: Engine, con: Console, who: str,
        organization_id: int | None = None) -> dict[str, Any] | None:
    """The whole launch; the published campaign (paused or turned on), or None."""
    rows = briefs(engine, organization_id)
    if not rows:
        con.out("No campaign brief waiting: run the pipeline (crawl -> reasoning) first.")
        return None
    orgs = list({r.organization_id: r for r in rows}.values())
    org = con.pick("Company", orgs, lambda r: f"{r.name or r.registrable_domain} "
                   f"(id {r.organization_id})").organization_id  # fmt: skip
    cid = _ad_account(api, con, org)
    base = f"/v1/companies/{org}/integrations/{cid}"
    cfg = _settings(api, con, base)
    _targeting(api, con, base, cfg)
    row, sets = _brief(api, con, engine, org, who)
    posters = _posters(api, con, org, sets, cfg.get("poster_dir"))
    budget = 100 * con.number("Daily budget for this campaign, in rupees",
                              _rupees(cfg["daily_cap"]), 1, _rupees(cfg["daily_cap"]))
    con.out(f"\nReady: {len(sets)} ad sets, Rs {budget // 100}/day, created PAUSED "
            f"(nothing spends until it is turned on).")  # fmt: skip
    if not con.yes("Publish to Meta now?", True):
        raise Stop
    if row.status == "proposed":
        api("POST", f"/v1/companies/{org}/recommendations/{row.id}/decision",
            json={"status": "accepted", "decided_by": who})
    pub = api("POST", f"/v1/companies/{org}/recommendations/{row.id}/publish",
              json={"connection_id": cid, "daily_budget": budget, "posters": posters})
    for s in pub["ad_sets"]:
        own = [i["name"] for g in s["targeting"].get("flexible_spec", [])[:1]
               for i in g.get("interests", [])]
        con.out(f"  {s['name']}: interests {', '.join(own) or 'none'}"
                + (f"; not found: {', '.join(s['dropped'])}" if s.get("dropped") else "")
                + (f"; ~{s['estimate']:,}+ people" if s.get("estimate") else "")
                + (f"; {s['narrowed']}" if s.get("narrowed") else ""))
    act = pub["ad_account"].removeprefix("act_")
    con.out(f"Published, paused. Check it: https://adsmanager.facebook.com/adsmanager/"
            f"manage/campaigns?act={act}")  # fmt: skip
    if con.ask(f"Type YES to turn it on now (spends up to Rs {budget // 100} a day), or "
               "Enter to leave it paused", "") == "YES":  # fmt: skip
        api("POST", f"/v1/companies/{org}/recommendations/{row.id}/activate")
        con.out("It is on. Leads: GET " + f"{base}/leads; stop everything: POST {base}/kill")
    return dict(pub)


def load_env(path: Path) -> None:
    """``GTM__`` lines of a .env into the environment (what is already set wins)."""
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip().startswith("GTM__") and value.strip():
            os.environ.setdefault(key.strip(), value.strip())


def main(argv: list[str] | None = None) -> int:
    from .api import create_app
    from .config import load_settings
    from .db import make_engine

    parser = argparse.ArgumentParser(prog="gtm-ads", description=__doc__.split("\n\n")[0])
    parser.add_argument("--env", type=Path, help="a .env whose GTM__ values to use")
    parser.add_argument("--database-url", help="the database (else GTM__DATABASE__URL)")
    parser.add_argument("--company", type=int, help="the company id (else asked)")
    args = parser.parse_args(argv)
    if args.database_url:
        os.environ["GTM__DATABASE__URL"] = args.database_url
    if args.env:
        load_env(args.env)
    settings = load_settings()
    token = str(settings.api.token)
    engine = make_engine(settings.database)
    client = TestClient(create_app(settings, engine),
                        headers={"Authorization": f"Bearer {token}"} if token else {})
    con = Console()
    con.out("Meta campaign launcher. Enter keeps [the value shown]; q quits.\n")
    try:
        who = con.ask("Your name (kept on the decisions)", getpass.getuser())
        run(Api(client), engine, con, who, args.company)
    except (Stop, KeyboardInterrupt, EOFError):
        con.out("\nStopped. Nothing more was changed.")
    except ApiError as exc:
        con.out(f"\nStopped: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
