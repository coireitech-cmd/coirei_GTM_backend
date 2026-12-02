# Ad copy, campaign brief from competitor ads, and the action plan — design

Date: 2026-12-02. Branch: `feat/meta-ads-sync` (on top of the Meta ads sync, `meta_ads.py`).

## Intent

Once a company's ad results are synced (Meta, or an imported CSV), the system tells it
what to do to push its numbers up and run a successful campaign. Two parts, both text:

- **A. Ad copy**: for each weak ad, 2–3 ready-to-paste rewrites (headline, primary
  text, call to action), built from what already works for this company, each with the
  metric it should lift and how to test it against the current ad.
- **C. Campaign brief**: a whole campaign the company can launch, reasoned from its
  profile, its customers' words, its competitors' ads (what they say, the openings they
  leave) and its own best ads when it has any: objective, who it is for, the angle, 2–3
  ad sets with ready ad text, landing page, what to test first, what to watch. Works
  for a company that has never run ads.
- **B. Action plan**: one ranked, rolling list of what to do now (pause, shift budget,
  replace copy, the Performance agent's recommendations), refreshed after each sync;
  items stay until a person marks them done or dismisses them.

Bar (user, 2026-11-28): every item is something the company can act on Monday; it
drives revenue and outreach, not observations.

## Goals
- Copy the user can paste into Ads Manager unchanged: within the platform's length
  limits, an allowed CTA, no placeholders.
- Every line traceable to the company's own data (cited facts), like the rest of the
  reasoning engine.
- One list to work from: what to do, why (numbers from the data), how to tell it worked.

## Non-goals
- Images or video (later).
- Writing to Meta: no ad is created, paused or edited by us (`ads_read` only). The user
  does it in Ads Manager.
- Budget amounts or forecasts ("raise budget by 20%", "expect +15% CTR"): no number the
  data does not hold.

## Anti-goals (failure even if it runs)
- Copy that claims what the company never said (a price, a stat, "#1", "guaranteed") or
  names a competitor.
- Anything said about a competitor's spend, reach, targeting or results: public ads show
  only what they say (`market.ads.FORBIDDEN`). "Running since" is a date, not a sign it
  works.
- Generic advice ("test new creatives") with no ad, no text, no metric.
- The same dismissed action coming back every day.

## Approaches (user picked 1, refresh after each sync; campaign: 1, in the reasoning run)
Competitor ads come only from the existing manual import (`gtm-market --import-ads`;
no permitted automated source for ads shown in India). User chose manual only.
Campaign brief options: (1, chosen) a `campaign` model workflow in every reasoning run,
cached on inputs without daily numbers; (2) on demand only (goes stale silently when
competitors change ads); (3) rules + template (generic copy).

1. **Chosen.** A new model workflow `copy` (one call per reasoning run) writes the
   variants; a Python `rules` workflow turns signals into actions; the plan is assembled
   in Python from both plus the existing workflows' recommendations. Validation stays
   item by item; cost is one extra model call.
2. One "coach" call writing plan and copy together: fewer calls, but a large output
   schema is hard to validate and qwen3:8b degrades on it; the 16k context is tight.
3. Template copy from profile fields, no model: safe but bland, and blind to which ads
   perform.

## How it works

### Inputs (existing)
`reasoning.load_inputs`: campaign rows (90 days), `signals`, `creatives` (headline,
primary text, description, CTA, URL per creative), business profile (`bip`), own voice
of customer, strategy. Plus the analysis competitor list (for the competitor-name rule).

### 1. `rules` workflow (Python, no model)
Runs in every reasoning job, after `ads_sync`. It never keeps a model-down job alive:
the job still fails when every *model* workflow failed (`rules` is left out of that
check), so the plan keeps reading the last good job. From `signals` items, one recommendation
each (status `inferred`, `facts_used` = the signal facts it cites, so `experiments.rank`
orders them by significance and effect like any other):

| Signal | Action |
| --- | --- |
| `spend_without_results` on an ad or ad group | Pause it, or cut its budget, in Ads Manager |
| CTR or link CTR `signal`, falling, on an ad | Replace its copy: test the copy variants (links to the `copy` item for that ad if one exists) |
| CTR / CVR `signal`, rising, on an ad, ad group or campaign | Shift budget toward it from the weakest in the same campaign |
| Delivery (`impressions` volume) falling notably, spend flat | Check frequency and audience size (fatigue); refresh the copy |

Wording is fixed templates filled with entity ids and the signal's own numbers (from
its fact). `direction`, `metric`, `effort`, `risk` fixed per rule; `confidence` high
when `signal`, medium when only a described volume change.

### 2. `copy` workflow (model)
**Which ads (Python):** Meta ads only (Google ads arrive as CSV only and have another
text shape; later). Ads with creative text and at least
`reasoning.min_impressions` impressions in the last `period_days`. Targets: up to 3
with the lowest CTR below the account's median ad CTR, or with a falling CTR signal.
Model: the highest-CTR ad meeting the same volume bar, if it is not a target. Nothing
qualifies → `unavailable` with what is missing (no call).

**Facts given:** each target's text, the model ad's text, one line per ad saying where
it stands ("below the account's median CTR", "the account's highest CTR"; no daily
numbers), the profile's value propositions, ICP pains and offer (found facts only), up
to 10 of the company's own voice-of-customer phrases (praise first). Numbered like every
workflow. No daily-changing metric goes in, so the inference cache keeps the same
variants until an ad's text, the profile or the voice changes (copy does not churn
daily); the numbers live in the Python-built `test_plan`.

**Answer shape:**
`{"variants": [{"ad_id", "angle", "headline", "primary_text", "description"?, "cta", "facts": ["f?"], "rationale"}]}`
— 2–3 per target ad.

**Validation (drop the variant, never repair; count drops like the others):**
- `ad_id` is a target; facts cited exist; at least one cites the company's own profile
  or voice (the copy rests on the company, not on the metric alone).
- Meta length limits: headline ≤ 40, primary text ≤ 125, description ≤ 30. CTA in
  Meta's list: LEARN_MORE, SIGN_UP, SUBSCRIBE, GET_QUOTE, CONTACT_US, BOOK_NOW,
  SHOP_NOW, DOWNLOAD, APPLY_NOW, GET_OFFER, ORDER_NOW, REQUEST_TIME.
- No number that is not in a cited fact (existing `numbers()` check, over all text
  fields); no `{`, `[`, `<` placeholders; no competitor name or domain (analysis list),
  no `_AT_RIVALS` words; not identical to the target's current text (case- and
  space-insensitive).
- Unverifiable claim words dropped unless a cited fact holds them: "guarantee",
  "#1", "number one", "best", "fastest", "cheapest", "free" (builder may extend).

**To recommendations (Python):** one per target ad, workflow `copy`: title "New copy
for ad <id>", problem from the target's CTR fact, action "Run variant 1 against ad <id>
with Meta's A/B Test (Experiments) tool; keep the others for the next test", `metric`
ctr, `direction` increase,
effort low, risk low, `needs_experiment` true, and two extra payload keys:
- `variants`: the validated ones (headline, primary_text, description, cta, angle,
  rationale, facts).
- `test_plan`: computed in Python from the target's own baseline, with the same
  numbers `experiments.design` will use — baseline CTR, sample per variant for
  `reasoning.min_relative_effect` (`campaigns.sample_size`), days at its current daily
  impressions, `underpowered` past the max days; `randomisation`
  `platform_split_test` (Meta A/B Test), so the experiment can reach a causal verdict.
  One variant is tested at a time (experiments stay one control, one treatment); the
  user creates the new ad, then the existing accept → `POST .../experiment` flow maps
  it. The next variant is the next test.

A target ad whose variants were all dropped gives no recommendation.

### 2b. `campaign` workflow (model)
**Requires:** the company's profile with a value proposition or offer (found or
confirmed), and either imported ads of at least one approved competitor or the
company's own voice of customer. Neither → `unavailable` with what is missing.

**Facts given (no daily numbers, so the cache keeps the brief until an input changes):**
- profile: offer, value propositions, ICP and its pains, customer type, own site URLs
  (landing page candidates: pricing, signup, demo, trial pages from the site pack);
- own voice of customer: up to 10 phrases (praise first, then complaints);
- each approved competitor's imported ads, latest capture: headline, body, CTA,
  landing page (new `competitor_ad_facts`, party = the competitor);
- the existing theme signals (`strategy_facts.theme_signals`: which messaging themes
  rivals use and the company does not, and the reverse);
- own best ad text when one exists (the copy workflow's model ad), without metrics.

**Answer shape:**
`{"objective": "leads|signups|sales|traffic", "audience": {"text", "facts"},
  "angle": {"text", "versus": "what competitors keep saying", "facts"},
  "ad_sets": [{"name", "angle", "audience_note", "variants": [<copy variant as in 2>]}],
  "landing_page": "<url>", "test_first": "<ad set name>", "watch": ["ctr", "cvr", ...],
  "facts": ["f?"]}` — 2–3 ad sets, 2–3 variants each.

**Validation (item by item; the brief survives with what passes, or is dropped when no
ad set survives):**
- every variant: the copy rules of 2 (Meta limits, CTA list, no unbacked number or claim
  word, no placeholders, no competitor name or domain, no `_AT_RIVALS` word);
- `objective` from the fixed list and backed by a funnel fact (a signup or demo page for
  signups/leads, a pricing/checkout page for sales), else `traffic`;
- `landing_page` is one of the company's own URLs in the facts;
- `audience`, `angle` cite at least one own fact; `angle.versus` cites competitor-ad
  facts only and may name competitors (internal brief, never ad text), never their
  spend, reach, targeting or results (`FORBIDDEN`);
- `watch` metric names from `campaigns.METRICS`; no number anywhere not in a cited fact.

**To a recommendation:** workflow `campaign`, title "Campaign: <angle in a few words>",
action "Launch these ad sets; split-test <test_first> first", `metric` the first watched
one, `needs_experiment` true, payload keys `brief` (the validated brief) and
`test_plan` for the first ad set when the company has baseline data (else "no baseline:
first run sets it"). Shown first in the plan.

### 3. The plan (`GET /v1/companies/{id}/campaigns/plan`)
Python, read on request, no model:
- Items: the latest completed reasoning job's `proposed` recommendations from every
  workflow (rules, copy, performance, creative, funnel, audience), plus every `accepted`
  one not yet `done` from any job.
- Order: accepted first (in progress), then a proposed `campaign` brief, then by the
  stored `rank`.
- Suppression: a `rules` or `copy` item whose key (workflow, rule, entity) matches one
  a person `rejected` in the last `period_days` is left out; a proposed item whose key
  matches an accepted, not-done one is left out (it is already in progress).
- Each item: id, status, workflow, title, action, why (`rationale` + cited fact texts),
  metric and direction, effort, risk, `variants` and `test_plan` when present.
- Header: when the data was last synced (per ad account), the job it came from, and
  what was unavailable (e.g. "no conversion event chosen: CPA, ROAS not reasoned").

Dismiss / accept / done: the existing `POST .../recommendations/{id}/decision`.

### Refresh
Already wired: the daily sync queues a reasoning job when results change; the job runs
`ads_sync → rules → campaign → copy → performance → creative → audience → funnel`, so the plan
refreshes after each sync. Copy uses the inference cache: unchanged ads, unchanged
copy.

## Constraints
- qwen3:8b, 16k context, one shared inference gate; two extra calls per run (campaign,
  copy), both usually cache hits since their inputs carry no daily numbers. The
  campaign context is capped (competitor ads: latest 5 per competitor, 5 competitors).
- Stored per company only; never shown to another company.
- Recommendations table unchanged (payload is JSONB); a `key` for suppression lives in
  the payload. No migration expected.
- `PROMPT_VERSION` / `SCHEMA_VERSION` bump (cache holds validated outputs).

## Calls made after the builder check (Claude's, for the user to check)
- One copy variant per experiment (experiments keep one control, one treatment).
- Copy tests use Meta's A/B Test tool (`platform_split_test`), not two ads in one ad set.
- Test sizing uses `reasoning.min_relative_effect`, same as `experiments.design`.
- A model-down job still fails; `rules` does not count as inferred for that check.
- Copy facts carry no daily numbers, so copy stays stable between syncs.
- Meta ads only as copy targets for now.

## Left to the builder
- Exact prompt wording; the fixed rule templates' wording.
- Whether `rules` lives in `reasoning.py` or its own module.
- Report rendering (PDF section) — not required for this change.

## Testing
- Unit: target/model selection; each validation rule drops what it should; rules
  templates per signal kind; test_plan sizing; plan assembly order and suppression.
- Job: a reasoning run with a fake model yields copy recommendations with variants and
  rule items, ranked; the plan route serves them; decision route removes or moves them.
- Live: cal.com (no ads, competitors from discovery) exercises the campaign brief once
  competitor ads are imported for it; the copy and rules parts need a company with a synced ad account or an imported Meta export with creative text.
