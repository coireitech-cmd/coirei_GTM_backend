# Connecting a company's social accounts (backend)

A company's users connect their own Instagram professional account, Facebook
Page, YouTube channel and LinkedIn company page. The backend keeps the tokens
(encrypted), reads the accounts on demand and fills the "you" column of the
competitor analysis. The scopes are read-only, and the backend never posts
anything. Code: `gtm_crawler/connect.py` (OAuth, storage, routes) and
`gtm_crawler/own_social.py` (reading the accounts).

## Flow (what the frontend does)

```
frontend                         gtm-api                              provider
   |  POST /v1/companies/{id}/integrations/{provider}/start  (Bearer API token)
   |------------------------------->|
   |   {"authorize_url": "..."}     |
   |<-------------------------------|
   |  window.location = authorize_url  ------------------------------->  consent screen
   |                                |  GET /v1/integrations/{provider}/callback?code&state
   |                                |<-------------------------------------|
   |                                |  exchange code, store tokens (encrypted)
   |  302 -> frontend_return_url?connected=instagram,facebook_page&provider=meta
   |<-------------------------------|
   |  GET /v1/companies/{id}/integrations   (show what is connected)
   |  GET /v1/companies/{id}/social         (show the data)
```

`provider` is `meta` (Instagram + Facebook Pages: one consent covers both),
`google` (YouTube) or `linkedin` (company pages).

## Endpoints

| Method | Path | Answer |
|---|---|---|
| POST | `/v1/companies/{id}/integrations/{provider}/start` | `{"authorize_url"}`. 404: unknown company or provider. 503: provider not configured |
| GET | `/v1/integrations/{provider}/callback` | Called by the provider, not the frontend. Redirects to `frontend_return_url` with `?connected=<kinds>&provider=` or `?error=<code>&provider=` |
| GET | `/v1/companies/{id}/integrations` | `{"connections": [{id, provider, account_kind, account_id, account_name, scopes, status, expires_at, created_at, updated_at}], "providers": {"meta": true, ...}}` |
| DELETE | `/v1/companies/{id}/integrations/{connection_id}` | 204. Revokes at the provider where it can, then forgets the connection. 404 if it does not exist |
| GET | `/v1/companies/{id}/social` | The connected accounts read now (see below) |

The guarded routes need `Authorization: Bearer <api.token>` when `api.token` is
set. The callback is unguarded (the browser arrives from the provider without
the API token): its signed, 10-minute `state` names the company.

**Error codes** (`?error=`):
- `denied`: the user cancelled.
- `bad_state`: forged, expired or for another provider.
- `exchange_failed`: the provider refused the code.
- `no_accounts`: no Page, Instagram professional account, channel or administered company page was shared.
- `account_lookup_failed`.
- `not_configured`.

**`account_kind`:** `instagram`, `facebook_page`, `youtube`, `linkedin_page`.

**`status`:**
- `connected`.
- `expired`: the token was refused or could not be refreshed. Show "Reconnect", which runs start again. A reconnect replaces the token of the same account.

**`GET .../social`** returns the same shape as a competitor's social facet. Each
fact has the form `{value, citations, status, note}`:
- `accounts`: platform → url, name, followers.
- `activity`: per platform, posts in 90 days, posts per week, media mix, hashtags, calls to action.
- `engagement`: median likes + comments + shares per post, per platform.
- `top_posts`.
- `private`: per platform, the median per post of reach, saves, shares, impressions, clicks, watch time and subscribers gained, plus followers and audience (age, gender, country). Only this company sees it. It is never compared with a competitor's.
- `posts`: every post of the last 90 days.
- `notes`: accounts that could not be read, and metrics a provider no longer gives.

Kinds of post (educational, product promotion, ...) are read by the competitor
analysis (`POST .../competitors/analyse`, then `you_social` in its view), not by
this endpoint.

## Configuration

`[integrations]` in `config.toml`, or the environment (prefix `GTM__INTEGRATIONS__`):

| Key | |
|---|---|
| `encryption_key` | Fernet key. Generate it once with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` and keep it: if it changes, stored tokens cannot be decrypted and users must reconnect. It also signs `state` |
| `public_base_url` | This API's public address, e.g. `https://api.coirei.com` (https; `http://localhost` only for development) |
| `frontend_return_url` | Where the browser lands afterwards, e.g. `https://app.coirei.com/settings/social`. Empty: the callback answers JSON |
| `meta_client_id`, `meta_client_secret` | Meta app |
| `google_client_id`, `google_client_secret` | Google OAuth client |
| `linkedin_client_id`, `linkedin_client_secret` | LinkedIn app |
| `graph_version`, `linkedin_version`, `timeout` | API versions (`v21.0`, `202411`), seconds |

A provider is on when `encryption_key`, `public_base_url` and its own id and
secret are set. Register `<public_base_url>/v1/integrations/<provider>/callback`
as each app's redirect URI. Set `api.cors_origins` to the frontend's origin; it
allows `DELETE`.

## Provider apps

**Meta:**
- Create a Business app with Facebook Login for Business.
- Permissions: `instagram_basic`, `instagram_manage_insights`, `pages_show_list`, `pages_read_engagement`, `read_insights`, `business_management`.
- In development mode, only the app's admins, developers and testers can connect.
- Before anyone else can, Meta needs App Review for those permissions and Business Verification.
- The user's Instagram account must be a Business or Creator account linked to their Facebook Page.

**Google:**
- Create a Cloud project with the YouTube Data API v3 and YouTube Analytics API enabled.
- Create an OAuth client (Web application) and an OAuth consent screen.
- `yt-analytics.readonly` is a sensitive scope: until Google verifies the app, only the consent screen's test users can connect (at most 100).

**LinkedIn:**
- Create an app linked to a company page.
- Request the Community Management API. Without that approval, connecting works but reading page posts and statistics answers 403, which shows in `notes`.

## Security

- Tokens are Fernet-encrypted at rest (`social_connection.token_enc`).
- They travel only in `Authorization` headers or POST bodies, are never logged, and are never returned.
- The client secret never reaches the browser.
- Google uses PKCE, with the verifier derived from the signed state, so nothing is stored between start and callback.
- The callback only redirects to the configured `frontend_return_url`, so it is not an open redirect.
- Disconnecting revokes the token at Google and LinkedIn. For Meta, the stored Page token is forgotten; the user can also remove the app in Facebook settings.
