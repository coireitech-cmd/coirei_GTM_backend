# Meta autopilot: from analysis to running ads (design)

Approved 2026-12-03. First client: Skill Across (pilot, client funds the ad account).

## Why

The client gives us partner access to their Meta ad account and the money. The product
must take the analysis we did, make ads with the posters we supply, create the campaign
and run it with no manual step, then show how our ads do against the ads the client
ran without us.

## Goals

1. After each reasoning job, for a company with `autopilot` on: check the campaign
   brief's copy, accept it, take posters from a folder, publish, turn on. No route calls.
2. A comparison of our ads vs theirs (everything else in the account), same dates,
   including their history before we started.
3. The optimizer and 6-hourly sync keep running the live campaign (already built).

## Non-goals

Making images (posters come from the folder); interests targeting; more than one
running campaign per ad account; scheduled lead pulls.

## Anti-goals

- A new paid campaign every day: while ours runs on an account, new briefs do not
  publish (the optimizer adds rewrites as new ads instead).
- Spending without limits: autopilot refuses without `monthly_budget` and `daily_cap`.
- Ads promising outcomes (job placement rates, visas, jobs): dropped even when the
  client's site says it (Meta and ASCI rules; the brief of 2026-12-02 had them).

## Approaches

1. **Hook in `after_reasoning` (picked).** The worker already calls it after each
   reasoning job for the optimizer; autopilot runs first, then the optimizer.
2. A scheduler polling for new briefs: a second trigger for the same moment.
3. A new job kind: retries and a stage view, but more code for a once-a-day step.

## How

- Settings (migration 0038, `meta_ads_settings`): `autopilot` (false), `poster_dir`
  (a folder path on the server), `monthly_budget` (minor unit, paise).
- Copy check: `adcopy.check_variant` gains an OUTCOME rule (placement rate, % placed,
  job placement, secure a job or visa, get hired, guarantee). Autopilot re-checks the
  brief's variants with the same Meta limits, CTAs and placeholder rule `edit_brief`
  uses plus OUTCOME; a failing variant is dropped, an ad set with none is dropped,
  nothing left = stop with the reason. The model's brief is kept as `brief_original`.
- Accept: `experiments.decide(..., "accepted", "autopilot")`.
- Posters: every JPEG/PNG in `poster_dir` not yet stored (by digest) is added with
  `creatives.add`; each ad set gets the poster whose file name shares the most words
  with its name, else the rest in turn; a variant-specific file `<set words>-2.jpg`
  is not needed (one poster per ad set). No usable poster = stop with the reason.
- Budget: `min(monthly_budget // 30, daily_cap)`.
- Publish + activate: the existing `meta_publish.publish` and `meta_run.activate`
  (kill switch, cap, audit unchanged). A brief we published but left paused (activate
  failed) is activated on the next run.
- What happened is kept on the recommendation (`payload.autopilot`: at, steps, note)
  and logged; it never fails the worker.
- Comparison: `GET /v1/companies/{org}/integrations/{cid}/compare?days=`: from synced
  `campaign_metric` rows, ours = campaigns we published, theirs = the rest; spend,
  impressions, clicks, link clicks, CTR, CPC, conversions (leads when the account's
  conversion event is set), cost per conversion; in the account currency's major unit.

## Left to the builder

Names, file layout, test shapes.
