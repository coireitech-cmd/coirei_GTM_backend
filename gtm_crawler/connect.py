"""Users connecting their own social accounts (spec F, approved 2026-11-19): OAuth 2.0
authorization code with Meta (Instagram professional accounts and Facebook Pages),
Google (YouTube channels) and LinkedIn (company pages), read-only scopes. Meta also
gives the user's ad accounts (``ads_read``), read by meta_ads.py.

The frontend asks ``POST /v1/companies/{id}/integrations/{provider}/start`` (guarded)
for the provider's consent URL and sends the browser there; the provider sends it back
to ``GET /v1/integrations/{provider}/callback`` (unguarded: the browser carries no API
token), whose signed ``state`` names the company. Tokens are stored encrypted (Fernet,
``integrations.encryption_key``), travel only in Authorization headers or POST
bodies, and are never logged or returned. A connected account's private metrics fill
the "you" column (own_social.py); its Instagram token also asks Business Discovery
about competitors (social.instagram_posts)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import FastAPI, HTTPException, status
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import Engine, delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from starlette.concurrency import run_in_threadpool

from .config import IntegrationsSettings
from .db.models import SocialConnection

log = logging.getLogger(__name__)

STATE_SECONDS = 600
# Meta ad account statuses not worth reading (closed).
CLOSED_AD_ACCOUNT = 101
# Refresh a token this close to its expiry.
REFRESH_MARGIN = timedelta(minutes=5)


@dataclass(frozen=True)
class Provider:
    name: str
    authorize_url: str
    token_url: str
    scopes: tuple[str, ...]
    scope_sep: str = " "
    pkce: bool = False
    extra: dict[str, str] = field(default_factory=dict)
    revoke_url: str | None = None


def providers(s: IntegrationsSettings) -> dict[str, Provider]:
    v = s.graph_version
    return {
        "meta": Provider(
            "meta", f"https://www.facebook.com/{v}/dialog/oauth",
            f"https://graph.facebook.com/{v}/oauth/access_token",
            ("instagram_basic", "instagram_manage_insights", "pages_show_list",
             "pages_read_engagement", "read_insights", "business_management", "ads_read"),
            scope_sep=","),
        "google": Provider(
            "google", "https://accounts.google.com/o/oauth2/v2/auth",
            "https://oauth2.googleapis.com/token",
            ("https://www.googleapis.com/auth/youtube.readonly",
             "https://www.googleapis.com/auth/yt-analytics.readonly"),
            pkce=True, extra={"access_type": "offline", "prompt": "consent",
                              "include_granted_scopes": "true"},
            revoke_url="https://oauth2.googleapis.com/revoke"),
        "linkedin": Provider(
            "linkedin", "https://www.linkedin.com/oauth/v2/authorization",
            "https://www.linkedin.com/oauth/v2/accessToken",
            ("r_organization_social", "r_organization_followers", "r_organization_admin"),
            revoke_url="https://www.linkedin.com/oauth/v2/revoke"),
    }  # fmt: skip


class IntegrationError(Exception):
    """A connection that cannot be made; ``code`` is what the frontend is told."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code


def _client(s: IntegrationsSettings, provider: str) -> tuple[str, str]:
    return (getattr(s, f"{provider}_client_id"), str(getattr(s, f"{provider}_client_secret")))


def enabled(s: IntegrationsSettings, provider: str) -> bool:
    cid, secret = _client(s, provider)
    return bool(s.encryption_key and s.public_base_url and cid and secret)


# -- tokens at rest ------------------------------------------------------------------


def seal(s: IntegrationsSettings, text: str) -> bytes:
    return Fernet(str(s.encryption_key).encode()).encrypt(text.encode())


def unseal(s: IntegrationsSettings, blob: bytes) -> str:
    try:
        return Fernet(str(s.encryption_key).encode()).decrypt(blob).decode()
    except InvalidToken as exc:  # another key, or tampered
        raise IntegrationError("undecryptable", "a stored token cannot be decrypted") from exc


# -- state and PKCE ------------------------------------------------------------------


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _key(s: IntegrationsSettings, purpose: bytes) -> bytes:
    return hmac.new(str(s.encryption_key).encode(), purpose, hashlib.sha256).digest()


def make_state(s: IntegrationsSettings, organization_id: int, provider: str,
               now: float | None = None) -> str:  # fmt: skip
    """``payload.signature``: the company, provider, a nonce and an expiry, signed."""
    payload = json.dumps({"o": organization_id, "p": provider, "n": secrets.token_urlsafe(16),
                          "e": int((now or time.time()) + STATE_SECONDS)},
                         separators=(",", ":")).encode()  # fmt: skip
    sig = hmac.new(_key(s, b"oauth-state"), payload, hashlib.sha256).digest()
    return f"{_b64(payload)}.{_b64(sig)}"


def read_state(s: IntegrationsSettings, state: str, provider: str,
               now: float | None = None) -> dict[str, Any]:  # fmt: skip
    """The state's payload; IntegrationError ``bad_state`` when forged, for another
    provider or expired."""
    try:
        raw, sig = state.split(".", 1)
        payload = _unb64(raw)
        good = hmac.new(_key(s, b"oauth-state"), payload, hashlib.sha256).digest()
        if not hmac.compare_digest(good, _unb64(sig)):
            raise IntegrationError("bad_state", "state signature does not match")
        data: dict[str, Any] = json.loads(payload)
    except (ValueError, TypeError) as exc:
        raise IntegrationError("bad_state", "state is not ours") from exc
    if data.get("p") != provider:
        raise IntegrationError("bad_state", "state is for another provider")
    if int(data.get("e") or 0) < (now or time.time()):
        raise IntegrationError("bad_state", "state expired")
    return data


def _verifier(s: IntegrationsSettings, nonce: str) -> str:
    """The PKCE verifier for a state's nonce: derived, so nothing is stored between
    the start and the callback."""
    return _b64(hmac.new(_key(s, b"pkce"), nonce.encode(), hashlib.sha256).digest())


def callback_url(s: IntegrationsSettings, provider: str) -> str:
    return f"{s.public_base_url.rstrip('/')}/v1/integrations/{provider}/callback"


def authorize_url(s: IntegrationsSettings, organization_id: int, provider: str) -> str:
    p = providers(s)[provider]
    state = make_state(s, organization_id, provider)
    params = {"client_id": _client(s, provider)[0], "redirect_uri": callback_url(s, provider),
              "response_type": "code", "scope": p.scope_sep.join(p.scopes), "state": state,
              **p.extra}  # fmt: skip
    if provider == "meta" and s.meta_config_id:  # Facebook Login for Business
        del params["scope"]
        params.update(config_id=s.meta_config_id, override_default_response_type="true")
    if p.pkce:
        nonce = read_state(s, state, provider)["n"]
        params["code_challenge"] = _b64(hashlib.sha256(_verifier(s, nonce).encode()).digest())
        params["code_challenge_method"] = "S256"
    return f"{p.authorize_url}?{urlencode(params)}"


# -- the exchange --------------------------------------------------------------------


def _expiry(seconds: Any) -> datetime | None:
    return datetime.now(UTC) + timedelta(seconds=int(seconds)) if \
        isinstance(seconds, int | float) and seconds > 0 else None  # fmt: skip


async def _post_token(client: httpx.AsyncClient, url: str, data: dict[str, str]) -> dict[str, Any]:
    """A token endpoint's answer; IntegrationError ``exchange_failed`` otherwise. The
    client secret and code go in the POST body, never a URL."""
    try:
        got = await client.post(url, data=data, headers={"Accept": "application/json"})
        body = got.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise IntegrationError("exchange_failed", f"token endpoint unreachable: {exc}") from exc
    if got.status_code != 200 or not isinstance(body, dict) or not body.get("access_token"):
        raise IntegrationError("exchange_failed", f"token endpoint answered {got.status_code}")
    return body


async def _get(client: httpx.AsyncClient, url: str, token: str,
               params: dict[str, Any] | None = None,
               headers: dict[str, str] | None = None) -> Any:  # fmt: skip
    got = await client.get(url, params=params,
                           headers={"Authorization": f"Bearer {token}", **(headers or {})})
    if got.status_code != 200:
        raise IntegrationError("account_lookup_failed", f"{url} answered {got.status_code}")
    return got.json()


async def _ad_accounts(s: IntegrationsSettings, client: httpx.AsyncClient,
                       long: dict[str, Any], scopes: list[str]
                       ) -> list[dict[str, Any]]:  # fmt: skip
    """The user's Meta ad accounts (not closed), each read with the long-lived user
    token; none when the user declined ``ads_read``."""
    try:
        got = await _get(client, f"https://graph.facebook.com/{s.graph_version}/me/adaccounts",
                         long["access_token"], {"fields": "account_id,name,account_status",
                                                "limit": "100"})  # fmt: skip
    except (IntegrationError, httpx.HTTPError, ValueError):
        return []
    expires = _expiry(long.get("expires_in"))
    return [{"account_kind": "meta_ad_account", "account_id": str(a["id"]),
             "account_name": a.get("name") or str(a["id"]), "token": long["access_token"],
             "refresh": None, "expires_at": expires, "scopes": scopes}
            for a in (got or {}).get("data") or []
            if isinstance(a, dict) and str(a.get("id", "")).startswith("act_")
            and a.get("account_status") != CLOSED_AD_ACCOUNT]  # fmt: skip


def linkedin_headers(s: IntegrationsSettings) -> dict[str, str]:
    return {"LinkedIn-Version": s.linkedin_version, "X-Restli-Protocol-Version": "2.0.0"}


async def exchange(s: IntegrationsSettings, provider: str, code: str, nonce: str,
                   client: httpx.AsyncClient) -> list[dict[str, Any]]:  # fmt: skip
    """The accounts a consent gave: kind, id, name, token, refresh token, expiry and
    the scopes granted."""
    p = providers(s)[provider]
    cid, secret = _client(s, provider)
    data = {"client_id": cid, "client_secret": secret, "code": code,
            "redirect_uri": callback_url(s, provider), "grant_type": "authorization_code"}
    if p.pkce:
        data["code_verifier"] = _verifier(s, nonce)
    got = await _post_token(client, p.token_url, data)
    scopes = [x for x in str(got.get("scope") or "").replace(",", " ").split() if x] or \
        list(p.scopes)  # fmt: skip
    if provider == "meta":
        long = await _post_token(client, p.token_url, {
            "grant_type": "fb_exchange_token", "client_id": cid, "client_secret": secret,
            "fb_exchange_token": got["access_token"]})  # fmt: skip
        pages = await _get(client, f"https://graph.facebook.com/{s.graph_version}/me/accounts",
                           long["access_token"], {"fields": "id,name,access_token,"
                                                  "instagram_business_account{id,username}"})
        out = []
        for page in (pages or {}).get("data") or []:
            if not (isinstance(page, dict) and page.get("id") and page.get("access_token")):
                continue
            # A Page token from a long-lived user token does not expire.
            out.append({"account_kind": "facebook_page", "account_id": str(page["id"]),
                        "account_name": page.get("name") or str(page["id"]),
                        "token": page["access_token"], "refresh": None, "expires_at": None,
                        "scopes": scopes})  # fmt: skip
            ig = page.get("instagram_business_account") or {}
            if ig.get("id"):
                out.append({"account_kind": "instagram", "account_id": str(ig["id"]),
                            "account_name": f"@{ig.get('username') or ig['id']}",
                            "token": page["access_token"], "refresh": None,
                            "expires_at": None, "scopes": scopes})  # fmt: skip
        out += await _ad_accounts(s, client, long, scopes)
        if not out:
            raise IntegrationError("no_accounts", "no Facebook Page, Instagram professional "
                                                  "account or ad account was shared")  # fmt: skip
        return out
    token = got["access_token"]
    common = {"token": token, "refresh": got.get("refresh_token"),
              "expires_at": _expiry(got.get("expires_in")), "scopes": scopes}
    if provider == "google":
        channels = await _get(client, "https://www.googleapis.com/youtube/v3/channels", token,
                              {"part": "snippet", "mine": "true"})  # fmt: skip
        items = (channels or {}).get("items") or []
        if not items:
            raise IntegrationError("no_accounts", "the Google account has no YouTube channel")
        return [{"account_kind": "youtube", "account_id": str(c["id"]),
                 "account_name": (c.get("snippet") or {}).get("title") or str(c["id"]), **common}
                for c in items if c.get("id")]  # fmt: skip
    acls = await _get(client, "https://api.linkedin.com/rest/organizationAcls", token,
                      {"q": "roleAssignee", "role": "ADMINISTRATOR", "state": "APPROVED"},
                      linkedin_headers(s))  # fmt: skip
    orgs = [str(e["organization"]).rsplit(":", 1)[-1] for e in (acls or {}).get("elements") or []
            if isinstance(e, dict) and str(e.get("organization", "")).startswith(
                "urn:li:organization:")]  # fmt: skip
    if not orgs:
        raise IntegrationError("no_accounts", "the LinkedIn member administers no company page")
    out = []
    for org in dict.fromkeys(orgs):
        try:
            name = (await _get(client, f"https://api.linkedin.com/rest/organizations/{org}",
                               token, headers=linkedin_headers(s))).get("localizedName")
        except (IntegrationError, httpx.HTTPError, ValueError, AttributeError):
            name = None
        out.append({"account_kind": "linkedin_page", "account_id": org,
                    "account_name": name or f"organization {org}", **common})
    return out


# -- stored connections --------------------------------------------------------------


def store(engine: Engine, s: IntegrationsSettings, organization_id: int, provider: str,
          accounts: list[dict[str, Any]]) -> list[int]:  # fmt: skip
    """Keep each account's connection (a reconnect replaces its token, keeps the chosen
    conversion event and asks for a fresh ad sync)."""
    ids = []
    now = datetime.now(UTC)
    with engine.begin() as conn:
        for a in accounts:
            values = {"organization_id": organization_id, "provider": provider,
                      "account_kind": a["account_kind"], "account_id": a["account_id"],
                      "account_name": a["account_name"][:200], "scopes": a["scopes"],
                      "token_enc": seal(s, a["token"]),
                      "refresh_enc": seal(s, a["refresh"]) if a.get("refresh") else None,
                      "expires_at": a["expires_at"], "status": "connected", "updated_at": now,
                      "last_synced_at": None}
            stmt = pg_insert(SocialConnection).values(**values)
            ids.append(conn.execute(stmt.on_conflict_do_update(
                index_elements=["organization_id", "account_kind", "account_id"],
                set_={k: stmt.excluded[k] for k in values if k not in (
                    "organization_id", "account_kind", "account_id")},
            ).returning(SocialConnection.id)).scalar_one())  # fmt: skip
    return ids


PUBLIC_COLUMNS = ("id", "provider", "account_kind", "account_id", "account_name", "scopes",
                  "status", "expires_at", "conversion_event", "last_synced_at", "created_at",
                  "updated_at")  # fmt: skip


def connections(engine: Engine, organization_id: int) -> list[dict[str, Any]]:
    """The company's connected accounts, as the API shows them: never a token."""
    c = SocialConnection
    with engine.connect() as conn:
        rows = conn.execute(select(*(getattr(c, k) for k in PUBLIC_COLUMNS))
                            .where(c.organization_id == organization_id)
                            .order_by(c.id)).mappings().all()  # fmt: skip
    return [dict(r) for r in rows]


def mark(engine: Engine, connection_id: int, state: str) -> None:
    with engine.begin() as conn:
        conn.execute(update(SocialConnection).where(SocialConnection.id == connection_id)
                     .values(status=state, updated_at=datetime.now(UTC)))  # fmt: skip


async def token_for(engine: Engine, s: IntegrationsSettings, row: Any,
                    client: httpx.AsyncClient) -> str | None:  # fmt: skip
    """A usable token for a stored connection, refreshed when it is about to expire;
    None (and the connection marked ``expired``) when it cannot be."""
    if row.status != "connected":
        return None
    try:
        token = unseal(s, row.token_enc)
        if row.expires_at is None or row.expires_at - datetime.now(UTC) > REFRESH_MARGIN:
            return token
        if row.refresh_enc is None:
            raise IntegrationError("expired", "token expired and cannot be refreshed")
        cid, secret = _client(s, row.provider)
        got = await _post_token(client, providers(s)[row.provider].token_url, {
            "grant_type": "refresh_token", "refresh_token": unseal(s, row.refresh_enc),
            "client_id": cid, "client_secret": secret})  # fmt: skip
    except IntegrationError as exc:
        log.warning("integrations.token_unusable", extra={"connection_id": row.id,
                                                          "reason": exc.code})  # fmt: skip
        await run_in_threadpool(mark, engine, row.id, "expired")
        return None
    values: dict[str, Any] = {"token_enc": seal(s, got["access_token"]),
                              "expires_at": _expiry(got.get("expires_in")),
                              "updated_at": datetime.now(UTC)}  # fmt: skip
    if got.get("refresh_token"):
        values["refresh_enc"] = seal(s, got["refresh_token"])
    with engine.begin() as conn:
        conn.execute(update(SocialConnection).where(SocialConnection.id == row.id)
                     .values(**values))  # fmt: skip
    return str(got["access_token"])


def stored(engine: Engine, organization_id: int) -> list[Any]:
    """The company's connection rows (tokens still sealed)."""
    t = SocialConnection.__table__
    with engine.connect() as conn:
        return list(conn.execute(select(t).where(t.c.organization_id == organization_id)
                                 .order_by(t.c.id)).all())  # fmt: skip


async def disconnect(engine: Engine, s: IntegrationsSettings, organization_id: int,
                     connection_id: int, client: httpx.AsyncClient) -> bool:  # fmt: skip
    """Revoke the token at the provider where it can be (best effort), then forget the
    connection. False when the company has no such connection."""
    rows = [r for r in await run_in_threadpool(stored, engine, organization_id)
            if r.id == connection_id]  # fmt: skip
    if not rows:
        return False
    row = rows[0]
    url = providers(s)[row.provider].revoke_url
    if url:
        try:
            cid, secret = _client(s, row.provider)
            await client.post(url, data={"token": unseal(s, row.token_enc), "client_id": cid,
                                         "client_secret": secret})  # fmt: skip
        except (IntegrationError, httpx.HTTPError):
            log.warning("integrations.revoke_failed", extra={"connection_id": row.id})
    with engine.begin() as conn:
        conn.execute(delete(SocialConnection).where(SocialConnection.id == row.id))
    return True


# -- routes --------------------------------------------------------------------------


def add_integration_routes(app: FastAPI, settings: IntegrationsSettings, engine: Engine,
                           guarded: list[Any], company: Any,
                           transport: httpx.AsyncBaseTransport | None = None
                           ) -> None:  # fmt: skip
    def known(provider: str) -> None:
        if provider not in providers(settings):
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no provider {provider}")

    def http() -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=settings.timeout, transport=transport, trust_env=False)

    @app.post("/v1/companies/{company_id}/integrations/{provider}/start", dependencies=guarded,
              tags=["Integrations"], summary="Start connecting a social account",
              responses={404: {"description": "No such company or provider."},
                         503: {"description": "This provider is not configured."}})
    def start(company_id: int, provider: str) -> dict[str, str]:
        """The provider's consent URL (`meta`: Instagram and Facebook Pages, `google`:
        YouTube, `linkedin`: company pages) to send the user's browser to; the provider
        sends it back to the callback, then to `integrations.frontend_return_url`."""
        company(company_id)
        known(provider)
        if not enabled(settings, provider):
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                                f"{provider} is not configured (integrations.*)")  # fmt: skip
        return {"authorize_url": authorize_url(settings, company_id, provider)}

    @app.get("/v1/integrations/{provider}/callback", tags=["Integrations"],
             summary="Where the provider sends the browser back", response_model=None)
    async def callback(provider: str, state: str = "", code: str = "",
                       error: str = "") -> RedirectResponse | JSONResponse:  # fmt: skip
        """Not for API clients: the provider's redirect. Stores the accounts the user
        shared and sends the browser to the frontend with `?connected=` (account kinds)
        or `?error=`."""
        known(provider)

        def back(**params: str) -> RedirectResponse | JSONResponse:
            if not settings.frontend_return_url:
                return JSONResponse(params, status.HTTP_200_OK if "connected" in params
                                    else status.HTTP_400_BAD_REQUEST)  # fmt: skip
            sep = "&" if "?" in settings.frontend_return_url else "?"
            return RedirectResponse(f"{settings.frontend_return_url}{sep}{urlencode(params)}",
                                    status.HTTP_302_FOUND)  # fmt: skip

        if not enabled(settings, provider):
            return back(error="not_configured", provider=provider)
        try:
            data = read_state(settings, state, provider)
            if error or not code:
                raise IntegrationError("denied", error or "no code")
            async with http() as client:
                accounts = await exchange(settings, provider, code, data["n"], client)
            await run_in_threadpool(store, engine, settings, int(data["o"]), provider, accounts)
        except IntegrationError as exc:
            log.warning("integrations.connect_failed", extra={"provider": provider,
                                                              "reason": exc.code})  # fmt: skip
            return back(error=exc.code, provider=provider)
        kinds = ",".join(dict.fromkeys(a["account_kind"] for a in accounts))
        return back(connected=kinds, provider=provider)

    @app.get("/v1/companies/{company_id}/integrations", dependencies=guarded,
             tags=["Integrations"], summary="List the company's connected social accounts")
    def list_integrations(company_id: int) -> dict[str, Any]:
        """Each connection's provider, account (kind, id, name), scopes, `status`
        (`connected`, `expired`: reconnect it) and expiry. Tokens are never returned."""
        company(company_id)
        return {"connections": connections(engine, company_id),
                "providers": {p: enabled(settings, p) for p in providers(settings)}}

    @app.delete("/v1/companies/{company_id}/integrations/{connection_id}",
                dependencies=guarded, tags=["Integrations"],
                summary="Disconnect a social account", status_code=status.HTTP_204_NO_CONTENT,
                responses={404: {"description": "No such company or connection."}})
    async def remove(company_id: int, connection_id: int) -> None:
        """Revokes the token at the provider where possible and forgets it."""
        await run_in_threadpool(company, company_id)
        async with http() as client:
            gone = await disconnect(engine, settings, company_id, connection_id, client)
        if not gone:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no connection {connection_id}")
