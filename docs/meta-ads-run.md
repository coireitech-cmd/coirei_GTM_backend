# Running a client's Meta ads (pilot runbook)

In a console, `gtm-ads` (`gtm_crawler/ads_wizard.py`) asks for everything below in turn,
fills in what is already saved and publishes PAUSED; it turns the campaign on only when
you type YES. The steps below are the same routes it calls.

Code: `gtm_crawler/meta_run.py` (routes), `meta_publish.py` (publish), `meta_api.py`
(audited Graph caller), `creatives.py` (posters). Money is always in the ad account's
minor unit: **paise** for an INR account (₹500 = `50000`).

## 0. Before: Coirei side

1. Meta Business Verification done, app Live, App Secret rotated.
2. Business Settings → Users → System users → Coirei Admin system user. Generate a
   token for the app with `ads_management`, `ads_read`, `leads_retrieval`,
   `pages_manage_ads`, `pages_read_engagement`, `pages_manage_metadata`,
   `pages_show_list`. Never paste it in chat or git; it goes in step 2 only.
3. `integrations.encryption_key` set in `.env` (tokens and leads are encrypted with it).
4. `integrations.graph_version` (default `v26.0`; Marketing API v21 retired Sept 2025): set it to the newest version in Meta's
   changelog before the first live call (`GTM__INTEGRATIONS__GRAPH_VERSION`).

## 1. Before: client side (no passwords)

1. Client's Business Settings → Partners → add Coirei's Business ID; share the
   **ad account** (manage campaigns), the **Page** (create ads, leads access) and the
   Pixel if any.
2. Coirei assigns those assets to the System User (Business Settings → System users →
   Assign assets).
3. Client accepts Lead Ads terms on the Page (facebook.com/ads/leadgen/tos).
4. Client has a payment method on the ad account; agreed monthly cap and target cost per
   lead; a privacy policy URL; who calls leads and how fast.

## 2. Connect

```
POST /v1/companies/{org}/integrations/meta/token
{"token": "<system user token>", "ad_account_id": "act_<id>"}
```
→ `connection_id`, currency. `missing_for_instant_forms` must be empty for step 6.

## 3. Settings

```
GET /v1/companies/{org}/integrations/{cid}/meta-assets      # Pages and Pixels usable
PUT /v1/companies/{org}/integrations/{cid}/ads-settings
{"page_id": "<page>", "lead_mode": "instant_form",
 "custom_locations": [{"lat": 12.9249, "lng": 80.1000, "radius_km": 12}],
 "age_min": 18, "age_max": 45, "special_ad_categories": [],
 "daily_cap": 100000, "auto_apply": false,
 "lead_form": {"privacy_url": "https://<client>/privacy",
               "questions": [{"type": "FULL_NAME"}, {"type": "PHONE"},
                             {"type": "CUSTOM", "key": "course", "label": "Which course?",
                              "options": [{"key": "a", "value": "Course A"},
                                          {"key": "b", "value": "Course B"}]}]}}
```
An Instant Form's last screen always has a button to the landing page (or
`follow_up_url`), so whoever signs up can go on to the site. Its words default to
"You're on the list!" / "Next step: see the full details and reserve your place." /
"See the details"; `lead_form.thank_you` (`title` ≤ 60, `body` ≤ 160, `button_text` ≤ 30)
changes them. A form cannot be edited once made: new words take effect on the next publish.

Only the fields sent change. `lead_mode`: `instant_form` | `pixel` (`pixel_id` +
`custom_event_type`) | `traffic`. Countries instead of a radius: `"countries": ["IN"]`.

Detailed targeting (optional): find Meta's ids, then pick what every ad set must match
(`include`) and must not (`exclude`). `type` narrows the search (`interests`,
`behaviors`, `work_positions`, `education_statuses`, `life_events`, ...):
```
GET /v1/companies/{org}/integrations/{cid}/targeting-search?q=engineering&type=interests
PUT /v1/companies/{org}/integrations/{cid}/ads-settings
{"detailed_targeting": {"include": [{"id": "3", "type": "education_statuses", "name": "Alum"}],
                        "exclude": [{"id": "<id>", "type": "interests", "name": "..."}]}}
```
`detailed_targeting` is replaced whole. No `exclude` with a special ad category (Meta's
rule; refused).

## 4. Posters

```
POST /v1/companies/{org}/creatives?filename=poster1.jpg   (raw image bytes as the body)
GET  /v1/companies/{org}/creatives
```
JPEG/PNG, ≥ 600 px a side; 1:1, 4:5, 9:16 or 1.91:1 avoid cropping (else `warning`).

## 5. Brief

The reasoning job's `campaign` recommendation holds the brief. Read it
(`GET /v1/companies/{org}/reasoning`), check the copy by hand (no placement
guarantees, nothing the client cannot back). Fix it if needed (Meta's limits and CTAs
are checked, the model's version kept as `brief_original`):
```
PUT /v1/companies/{org}/recommendations/{rec}/brief
{"edited_by": "<you>", "landing_page": "https://...",
 "ad_sets": [{"name": "Weekend batch", "interests": ["AutoCAD", "Revit"], "variants": [
   {"headline": "...", "primary_text": "...", "description": "", "cta": "SIGN_UP"}]}]}
```
Each ad set carries up to 5 `interests` keywords (the model's; edit them here, or leave
them out to keep the brief's for a set of that name). Then accept it:
`POST /v1/companies/{org}/recommendations/{rec}/decision` `{"status": "accepted", "decided_by": "<you>"}`.

## 6. Publish (paused)

```
POST /v1/companies/{org}/recommendations/{rec}/publish
{"connection_id": cid, "daily_budget": 50000,
 "posters": {"<ad set name>": <poster id>, "<ad set name>/2": <poster id>}}
```
A poster per ad set, or per variant (`/<n>`, wins). Everything is created PAUSED.
Check it in Ads Manager with the client.

Targeting per ad set = location + ages AND the set's interests (each keyword is matched
to Meta's top interest of that name, else listed in `dropped`) AND the settings'
`include`, minus `exclude`. Interests Meta has retired are left out
(`invalid_interests`). If Meta estimates under 1,000 people with the set's interests,
they are dropped (`narrowed`). `expanded: true` means Meta widens detailed targeting
for this goal (pixel conversions, link clicks); Instant Form leads stay strict. All of it
is in the publish answer under `ad_sets`.

## 7. Activate (spends money)

`POST /v1/companies/{org}/recommendations/{rec}/activate`. Refused when the kill switch
is on or the budget is over `daily_cap`.

## 8. Daily check

`GET /v1/companies/{org}/recommendations/{rec}/meta-status?date_preset=today` (or
`last_7d`, `maximum`): `problems` lists rejected or held ads with Meta's feedback; ad
set `learning`; spend, link clicks, leads and cost per lead (rupees, not paise).

## 9. Leads

`GET /v1/companies/{org}/integrations/{cid}/leads` reads new leads from Meta, then
lists all (newest first); `?format=csv` downloads them. Kept encrypted; deleted after 90 days by `gtm-crawler prune`.

## 10. Optimizer

After every reasoning job (daily, or when new results arrive; accounts with a running
campaign sync hourly, today's partial results included, and pull new Instant Form leads
each time) the optimizer applies the proposed actions to campaigns **we
published and activated**, if `auto_apply` is on:

* spend without results → pause that ad or ad set (only after `min_spend_to_pause` spent
  in 7 days; never the last running ad or ad set);
* a rate rose → campaign budget +`budget_step_pct` %, clipped to `daily_cap`, once a day;
* a weak ad's rewrite → a new ad with variant 1 beside it (same ad set, poster, form),
  once a week per ad.

Nothing in Meta's learning phase is touched; at most `max_writes_per_day` writes.
Applied items are marked done by `executor`; skipped ones stay in the plan with `skipped.why`.

Pilot: keep `auto_apply` false and look first:
```
POST /v1/companies/{org}/integrations/{cid}/optimize                 # dry run: what it would do
POST /v1/companies/{org}/integrations/{cid}/optimize?dry_run=false   # do it now
```
Turn `auto_apply` on once a few dry runs look right.

## Autopilot (steps 5–7 with no person)

```
PUT /v1/companies/{org}/integrations/{cid}/ads-settings
{"autopilot": true, "poster_dir": "C:/posters/skillacross", "monthly_budget": 1500000,
 "daily_cap": 60000}
```
After every reasoning job (or now: `POST /v1/companies/{org}/autopilot`), for the
latest brief not yet published: variants over Meta's limits, with a placeholder, an
unknown CTA or a promised outcome (placement rate, jobs, visas) are dropped; the brief
is accepted by `autopilot`; every JPEG/PNG in `poster_dir` is stored once and each ad
set gets the file whose name shares most words with it (`it-courses.jpg` → "IT courses
Tambaram"), the rest in turn; published with `min(monthly_budget / 30, daily_cap)` and
turned on. Refused without `monthly_budget` and `daily_cap`, or with the kill switch.
While a campaign of ours runs on the account, new briefs are not published (the
optimizer changes it). What happened: the brief's `payload.autopilot` (steps, dropped,
posters, note).

Ours vs theirs: `GET /v1/companies/{org}/integrations/{cid}/compare?days=90` (synced
results; set the account's conversion event to `lead` to count leads).

## Two-stage experiment (poster, then location)

One campaign that finds the best poster on day 1, then the best location on days 2–3
(`gtm_crawler/meta_experiment.py`; design `docs/superpowers/specs/2026-12-06-meta-two-stage-experiment-design.md`).

**Settings** (`PUT .../integrations/{cid}/ads-settings`):

- `lead_mode` `instant_form`. `lead_form.questions`: `FULL_NAME`, `PHONE`, then a custom
  multiple-choice question, e.g. `{"type": "CUSTOM", "key": "area", "label": "Which area
  of Chennai do you live in?", "options": [{"value": "South Chennai", "key": "south"}, …,
  {"value": "Outside Chennai", "key": "outside"}]}`.
- `daily_cap` ≥ the most any day may get (55000 for ₹1,200 base, ₹1,500 cap).
- `target_cpa`: cost per real sign-up under which spend may rise toward the cap (unset:
  never above the base).
- `max_writes_per_day` ≥ 60.

**Brief** (`PUT .../recommendations/{id}/brief`):

- `experiment`: `{"spend_cap": 150000, "locales": [<Tamil id>, <English id>],
  "area_field": "area", "outside": "Outside Chennai"}`.
- Stage 1: one ad set per poster, each with `stage` 1, `daily_budget`, `end_time`, and
  `geo`, e.g. `{"cities": [{"key": "<Chennai key>"}], "location_types": ["home"]}`.
- Stage 2: one ad set per location, each with `stage` 2, `daily_budget`, `start_time`
  (1 hour after stage 1 ends, so the switch lands first) and `end_time`. Each holds one
  variant per poster, with posters given as `"S2-A/1"`, `"S2-A/2"`, …
- Look up ids at Meta: `GET search?type=adgeolocation&location_types=["city"]&q=Chennai`
  for the city key, and `GET search?type=adlocale&q=Tamil` (and `English`) for locales.

**Publish** with `daily_budget` = the most one stage spends a day. The campaign gets the
`spend_cap` and no budget; each set its own. **Activate** once: stage 2 is then
scheduled, and Meta reviews its ads during day 1.

**Then the monitor** (`start-ads-monitor.bat`) runs `step` every sweep (about hourly).

- After stage 1 ends, it keeps the poster with the cheapest real sign-ups, or the top 2
  if no poster has an 80% chance of being best. "Outside Chennai" answers don't count.
- With no sign-ups at all, it decides on link clicks, and says so.
- It pauses the other posters' stage-2 ads.
- Then, hourly, it splits the day's budget between the locations, keeping 25% (or Meta's
  minimum) on the weaker one.
- The scoreboard shows the stage and the decision.
- A failed lead pull means no decision that hour.
- If the monitor never runs, all posters run in stage 2, still under the spend cap.

## Stop

`POST /v1/companies/{org}/integrations/{cid}/kill` pauses every campaign we published
on that account and blocks publish/activate until `{"kill": false}` in the settings.
`failed` in the answer: pause those in Ads Manager by hand.

Every write to Meta is in table `meta_write` (who, what, before, Meta's answer).

## Not built yet

Stored ad review history, a rule for disapproved ads, scheduled lead pulls (leads are read when the route is called; Meta's Leads
Center on the Page also has them).
