"""Users connecting their own social accounts (connect.py, own_social.py, spec F)."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, update

from gtm_crawler.config import IntegrationsSettings, Secret, Settings
from gtm_crawler.connect import (
    IntegrationError,
    add_integration_routes,
    authorize_url,
    connections,
    exchange,
    make_state,
    read_state,
    seal,
    store,
    stored,
    token_for,
    unseal,
)
from gtm_crawler.db.models import SocialConnection
from gtm_crawler.db.store import ensure_organization

KEY = Fernet.generate_key().decode()
S = IntegrationsSettings(
    encryption_key=Secret(KEY), public_base_url="https://api.example.com",
    frontend_return_url="https://app.example.com/settings/social",
    meta_client_id="m-id", meta_client_secret=Secret("m-secret"),
    google_client_id="g-id", google_client_secret=Secret("g-secret"),
    linkedin_client_id="l-id", linkedin_client_secret=Secret("l-secret"),
)  # fmt: skip
NOW = datetime(2026, 11, 19, tzinfo=UTC)


def _org(engine: Engine) -> int:
    with engine.begin() as conn:
        return ensure_organization(conn, f"own{uuid.uuid4().hex[:8]}.com")


# -- state, PKCE, tokens at rest -----------------------------------------------------


def test_state_is_signed_bound_to_provider_and_expires() -> None:
    state = make_state(S, 42, "meta", now=1000)
    assert read_state(S, state, "meta", now=1100)["o"] == 42
    for bad, provider, now in ((state, "google", 1100), (state, "meta", 1000 + 601),
                               (state[:-2] + "xx", "meta", 1100), ("junk", "meta", 1100)):
        with pytest.raises(IntegrationError) as exc:
            read_state(S, bad, provider, now=now)
        assert exc.value.code == "bad_state"
    other = IntegrationsSettings(encryption_key=Secret(Fernet.generate_key().decode()))
    with pytest.raises(IntegrationError):
        read_state(other, state, "meta", now=1100)  # signed with another key


def test_tokens_are_sealed_and_another_key_cannot_open_them() -> None:
    blob = seal(S, "tok-123")
    assert b"tok-123" not in blob and unseal(S, blob) == "tok-123"
    other = IntegrationsSettings(encryption_key=Secret(Fernet.generate_key().decode()))
    with pytest.raises(IntegrationError):
        unseal(other, blob)


def test_authorize_urls_ask_read_only_scopes_and_google_uses_pkce() -> None:
    meta = urlsplit(authorize_url(S, 7, "meta"))
    q = {k: v[0] for k, v in parse_qs(meta.query).items()}
    assert meta.netloc == "www.facebook.com"
    assert q["redirect_uri"] == "https://api.example.com/v1/integrations/meta/callback"
    assert "instagram_manage_insights" in q["scope"] and "publish" not in q["scope"]
    assert "ads_read" in q["scope"] and "ads_management" not in q["scope"]
    assert read_state(S, q["state"], "meta")["o"] == 7
    assert "m-secret" not in authorize_url(S, 7, "meta")  # the secret never goes to the browser
    g = {k: v[0] for k, v in parse_qs(urlsplit(authorize_url(S, 7, "google")).query).items()}
    assert g["code_challenge_method"] == "S256" and g["access_type"] == "offline"
    assert "yt-analytics.readonly" in g["scope"]
    li = {k: v[0] for k, v in parse_qs(urlsplit(authorize_url(S, 7, "linkedin")).query).items()}
    assert all(s.startswith("r_") for s in li["scope"].split())


def test_meta_login_for_business_sends_the_configuration_not_scopes() -> None:
    from dataclasses import replace

    business = replace(S, meta_config_id="2413303642805491")
    q = {k: v[0] for k, v in parse_qs(urlsplit(authorize_url(business, 7, "meta")).query).items()}
    assert q["config_id"] == "2413303642805491" and "scope" not in q
    assert (q["response_type"], q["override_default_response_type"]) == ("code", "true")
    assert read_state(business, q["state"], "meta")["o"] == 7
    # Google and LinkedIn are unchanged.
    assert "scope" in parse_qs(urlsplit(authorize_url(business, 7, "google")).query)


def test_bad_integration_urls_are_refused() -> None:
    from gtm_crawler.config import ConfigError

    with pytest.raises(ConfigError):
        IntegrationsSettings(public_base_url="http://api.example.com")
    IntegrationsSettings(public_base_url="http://localhost:8000")


# -- exchanges -----------------------------------------------------------------------


def _run(provider: str, handler: Any, nonce: str = "n") -> list[dict[str, Any]]:
    async def go() -> list[dict[str, Any]]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await exchange(S, provider, "code-1", nonce, client)

    return asyncio.run(go())


def test_meta_exchange_gives_each_page_and_its_instagram_account() -> None:
    asked: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        if request.url.path.endswith("/oauth/access_token"):
            body = parse_qs(request.content.decode())
            token = "long" if body.get("grant_type") == ["fb_exchange_token"] else "short"
            return httpx.Response(200, json={"access_token": token, "expires_in": 3600})
        assert request.headers["authorization"] == "Bearer long"
        if request.url.path.endswith("/me/adaccounts"):  # ads_read declined
            return httpx.Response(403, json={"error": {"code": 200}})
        assert request.url.path.endswith("/me/accounts")
        return httpx.Response(200, json={"data": [
            {"id": "p1", "name": "Acme", "access_token": "page-tok",
             "instagram_business_account": {"id": "ig1", "username": "acme"}},
            {"id": "p2", "name": "Acme Jobs", "access_token": "page-tok-2"}]})  # fmt: skip

    got = _run("meta", handler)
    assert [(a["account_kind"], a["account_id"], a["account_name"], a["token"]) for a in got] == [
        ("facebook_page", "p1", "Acme", "page-tok"), ("instagram", "ig1", "@acme", "page-tok"),
        ("facebook_page", "p2", "Acme Jobs", "page-tok-2")]  # fmt: skip
    # The client secret and code travel in POST bodies, never in a URL.
    assert all("m-secret" not in str(r.url) and "code-1" not in str(r.url) for r in asked)
    assert b"m-secret" in asked[0].content


def test_meta_exchange_gives_each_ad_account_with_the_user_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/access_token"):
            body = parse_qs(request.content.decode())
            token = "long" if body.get("grant_type") == ["fb_exchange_token"] else "short"
            return httpx.Response(200, json={"access_token": token, "expires_in": 5184000})
        assert request.headers["authorization"] == "Bearer long"
        if request.url.path.endswith("/me/adaccounts"):
            return httpx.Response(200, json={"data": [
                {"id": "act_11", "account_id": "11", "name": "Acme Ads", "account_status": 1},
                {"id": "act_12", "account_id": "12", "name": "Old", "account_status": 101}]})
        return httpx.Response(200, json={"data": []})  # no Page shared: ad accounts suffice

    (ad,) = _run("meta", handler)  # the closed account (status 101) is left out
    assert (ad["account_kind"], ad["account_id"], ad["account_name"], ad["token"]) == (
        "meta_ad_account", "act_11", "Acme Ads", "long")
    # A long-lived user token cannot be refreshed: it expires and the user reconnects.
    assert ad["refresh"] is None and ad["expires_at"] is not None


def test_google_exchange_sends_the_pkce_verifier_and_finds_the_channel() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            assert "code_verifier" in parse_qs(request.content.decode())
            return httpx.Response(200, json={"access_token": "g-tok", "refresh_token": "g-ref",
                                             "expires_in": 3599, "scope": "a b"})
        assert request.url.params["mine"] == "true"
        return httpx.Response(200, json={"items": [{"id": "UC1", "snippet": {"title": "Acme"}}]})

    (yt,) = _run("google", handler)
    assert (yt["account_kind"], yt["account_id"], yt["refresh"]) == ("youtube", "UC1", "g-ref")
    assert yt["expires_at"] is not None and yt["scopes"] == ["a", "b"]


def test_linkedin_exchange_finds_the_pages_the_member_administers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/accessToken"):
            return httpx.Response(200, json={"access_token": "l-tok", "expires_in": 5184000})
        assert request.headers["linkedin-version"] == "202411"
        if request.url.path.endswith("/organizationAcls"):
            return httpx.Response(200, json={"elements": [
                {"organization": "urn:li:organization:123"},
                {"organization": "urn:li:organization:123"}]})
        return httpx.Response(200, json={"localizedName": "Acme Inc"})

    (page,) = _run("linkedin", handler)
    assert (page["account_kind"], page["account_id"], page["account_name"]) == (
        "linkedin_page", "123", "Acme Inc")


def test_a_refused_exchange_or_no_account_is_an_error() -> None:
    def refused(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    def no_pages(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/access_token"):
            return httpx.Response(200, json={"access_token": "t"})
        return httpx.Response(200, json={"data": []})

    for handler, code in ((refused, "exchange_failed"), (no_pages, "no_accounts")):
        with pytest.raises(IntegrationError) as exc:
            _run("meta", handler)
        assert exc.value.code == code


# -- stored connections --------------------------------------------------------------


def _account(kind: str = "youtube", expires: datetime | None = None,
             refresh: str | None = "ref") -> dict[str, Any]:  # fmt: skip
    return {"account_kind": kind, "account_id": "UC1", "account_name": "Acme", "token": "tok",
            "refresh": refresh, "expires_at": expires, "scopes": ["s"]}  # fmt: skip


def test_store_seals_tokens_and_a_reconnect_replaces_them(engine: Engine) -> None:
    org = _org(engine)
    (first,) = store(engine, S, org, "google", [_account()])
    (again,) = store(engine, S, org, "google", [{**_account(), "token": "tok-2"}])
    assert first == again
    (row,) = stored(engine, org)
    assert row.id == first and b"tok" not in row.token_enc and unseal(S, row.token_enc) == "tok-2"
    (shown,) = connections(engine, org)
    assert shown["account_name"] == "Acme" and shown["status"] == "connected"
    assert not any("token" in k or "refresh" in k for k in shown)


def test_a_reconnect_keeps_the_conversion_event_and_asks_for_a_resync(engine: Engine) -> None:
    org = _org(engine)
    ad = {**_account("meta_ad_account"), "account_id": "act_11", "refresh": None}
    (cid,) = store(engine, S, org, "meta", [ad])
    with engine.begin() as conn:
        conn.execute(update(SocialConnection).where(SocialConnection.id == cid).values(
            conversion_event="offsite_conversion.fb_pixel_purchase",
            last_synced_at=datetime.now(UTC)))  # fmt: skip
    store(engine, S, org, "meta", [{**ad, "token": "tok-2"}])
    (row,) = stored(engine, org)
    assert row.conversion_event == "offsite_conversion.fb_pixel_purchase"
    assert row.last_synced_at is None
    (shown,) = connections(engine, org)
    assert shown["conversion_event"] == "offsite_conversion.fb_pixel_purchase"


def test_token_for_refreshes_near_expiry_and_marks_what_cannot_be(engine: Engine) -> None:
    org = _org(engine)
    soon = datetime.now(UTC) + timedelta(minutes=1)
    store(engine, S, org, "google", [_account(expires=soon)])
    store(engine, S, org, "linkedin", [{**_account("linkedin_page", soon, None),
                                        "account_id": "9"}])  # fmt: skip
    google, linkedin = stored(engine, org)

    def handler(request: httpx.Request) -> httpx.Response:
        body = parse_qs(request.content.decode())
        assert body["grant_type"] == ["refresh_token"] and body["refresh_token"] == ["ref"]
        return httpx.Response(200, json={"access_token": "fresh", "expires_in": 3600})

    async def go() -> tuple[str | None, str | None]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return (await token_for(engine, S, google, client),
                    await token_for(engine, S, linkedin, client))

    assert asyncio.run(go()) == ("fresh", None)
    google, linkedin = stored(engine, org)
    assert unseal(S, google.token_enc) == "fresh" and google.expires_at > soon
    assert linkedin.status == "expired"


# -- routes --------------------------------------------------------------------------


def _app(engine: Engine, handler: Any, settings: IntegrationsSettings = S) -> TestClient:
    app = FastAPI()

    def company(company_id: int) -> None:
        if company_id < 0:
            from fastapi import HTTPException

            raise HTTPException(404, "no company")

    add_integration_routes(app, settings, engine, [], company,
                           transport=httpx.MockTransport(handler))  # fmt: skip
    return TestClient(app, follow_redirects=False)


def _youtube(request: httpx.Request) -> httpx.Response:
    if request.url.host == "oauth2.googleapis.com":
        if request.url.path == "/revoke":
            return httpx.Response(200)
        return httpx.Response(200, json={"access_token": "g-tok", "expires_in": 3599})
    return httpx.Response(200, json={"items": [{"id": "UC1", "snippet": {"title": "Acme"}}]})


def test_connect_round_trip_through_the_routes(engine: Engine) -> None:
    org = _org(engine)
    api = _app(engine, _youtube)
    started = api.post(f"/v1/companies/{org}/integrations/google/start")
    assert started.status_code == 200
    state = parse_qs(urlsplit(started.json()["authorize_url"]).query)["state"][0]
    back = api.get("/v1/integrations/google/callback", params={"state": state, "code": "c"})
    assert back.status_code == 302
    assert back.headers["location"] == ("https://app.example.com/settings/social?"
                                        "connected=youtube&provider=google")
    listed = api.get(f"/v1/companies/{org}/integrations").json()
    (c,) = listed["connections"]
    assert c["account_kind"] == "youtube" and "g-tok" not in str(listed)
    assert listed["providers"] == {"meta": True, "google": True, "linkedin": True}
    assert api.delete(f"/v1/companies/{org}/integrations/{c['id']}").status_code == 204
    assert api.get(f"/v1/companies/{org}/integrations").json()["connections"] == []
    assert api.delete(f"/v1/companies/{org}/integrations/{c['id']}").status_code == 404


def test_callback_refuses_forged_state_and_denied_consent(engine: Engine) -> None:
    api = _app(engine, _youtube)
    forged = api.get("/v1/integrations/google/callback", params={"state": "x.y", "code": "c"})
    assert "error=bad_state" in forged.headers["location"]
    state = make_state(S, _org(engine), "google")
    denied = api.get("/v1/integrations/google/callback",
                     params={"state": state, "error": "access_denied"})  # fmt: skip
    assert "error=denied" in denied.headers["location"]
    assert api.post("/v1/companies/1/integrations/myspace/start").status_code == 404


def test_unconfigured_provider_is_503(engine: Engine) -> None:
    api = _app(engine, _youtube, IntegrationsSettings())
    assert api.post("/v1/companies/1/integrations/meta/start").status_code == 503
    assert api.get("/v1/companies/1/integrations").json()["providers"]["meta"] is False


def test_the_api_serves_the_integration_routes(engine: Engine) -> None:
    from gtm_crawler.api import create_app

    app = create_app(Settings(), engine)
    paths = {getattr(r, "path", "") for r in app.routes}
    assert "/v1/integrations/{provider}/callback" in paths
    assert "/v1/companies/{company_id}/integrations/{connection_id}" in paths
