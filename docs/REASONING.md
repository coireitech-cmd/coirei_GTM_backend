# Marketing reasoning engine

Python computes every metric, statistic, signal and ranking. One Qwen3-8B on Ollama
interprets numbered facts, one gated call at a time. A person accepts a recommendation
before an experiment is designed. No code path writes to an ad platform.

## Modules

| Module | Does |
| --- | --- |
| `inference.py` | The one gate (sync and async; `llm.coordination` process or postgres), the context guard, call timeouts and the job inference deadline, the `inference_call` log and the workflow cache |
| `campaigns.py` | CSV import of the company's own campaign results (our columns, a Meta Ads Manager daily export or a Google Ads report; `columns` maps any other header) with its conversion definition; one canonical row per platform, campaign, ad group, ad and day (a conflicting row is rejected unless `replace`, which supersedes the old one and keeps it); optional exported metrics and creative text; the metric registry (CTR, link CTR, CVR, CPC, CPA, CPM, ROAS), stdlib statistics, signals at campaign, ad group, ad and creative level, and performance by level |
| `meta_ads.py` | Sync of the company's connected Meta ad accounts: each ad's daily Insights (7-day click, 1-day view) and creative, written as a CSV in our columns and stored through `import_campaigns` with `replace`; 90-day backfill, then the last 28 days; conversions only for the action type the company chose; the worker's hourly idle sweep and the conversion routes |
| `actions.py` | The Rules workflow (no model): spend without results -> pause or cut; an ad's falling CTR -> test new copy; a rising CTR/CVR -> shift budget; falling delivery at flat spend -> check fatigue; each with a stable `key`. The action plan (`GET /campaigns/plan`): accepted work first, then the latest completed job's proposals (campaign brief first, then rank); a dismissed rule or copy item stays away for `period_days` |
| `adcopy.py` | The ad copy check (Meta limits and CTA list; no unbacked number or claim word, placeholder or competitor name; rests on the company; not the current text). The Copy workflow: up to 3 weak Meta ads (below the median CTR, or a falling CTR signal), 2-3 rewrites each from the best ad, the profile and customers' words, and a split-test plan (one variant at a time, Meta A/B Test, sized at `min_relative_effect`). The Campaign workflow: one brief (objective backed by a site page, audience, angle versus competitors' imported ads, 2-3 ad sets of 2-3 ads, own landing page, what to test first, what to watch). Neither gets daily numbers, so the cache keeps them until their inputs change |
| `reasoning.py` | Performance, Creative, Audience and Funnel workflows (each `unavailable` without its inputs, no call), validation (the recommendation contract: title, problem, action, rationale, facts, direction, effort, risk, confidence, measurement, missing; a hypothesis's contradicting facts), the reasoning job and view |
| `experiments.py` | Python ranking (signal, significance, effect, volume, evidence, then lower effort and risk), the decision on a recommendation (accepted, rejected, then done), experiment design with declared randomisation, outcome import, evaluation (a comparison that was not randomised gets no causal verdict) and learning status (provisional until a person validates or retires it) |

Overlapping imports: rows two imports already held for one grain before migration 0035
were resolved by it to the newest import's row. A second conversion event for the same
grain needs `replace` (one definition per grain in the MVP). Typed model failures:
`LlmBusy`, `LlmTimeout`, `LlmContextError`, `LlmModelDown`, `LlmInvalidOutput` (all
`LlmError`).

Job chain: `analysis → voc → strategy → reasoning`. A reasoning job runs
`ads_sync → experiments → rules → campaign → copy → performance → creative → audience →
funnel`; a job whose model workflows all failed fails even when rules found actions. A campaign or outcome import also
queues a reasoning job. Routes are under the `Reasoning` tag in the API docs.

## Monitoring connected Meta ads

A company that connects Meta (`POST .../integrations/meta/start`) shares its ad
accounts too (`ads_read`, read-only). From then on:

1. The idle worker sweeps hourly. Each account not synced for 24 h (a new one at once)
   is pulled: the last 90 days the first time, then the last 28 days, since Meta
   restates recent days as late conversions arrive (newer numbers supersede older
   rows, which are kept). Today is left out until it is over.
2. When the results changed, a reasoning job is queued: Performance and Creative
   diagnose the new data and rank recommendations (`GET .../reasoning`). Each reasoning
   job also syncs first (accounts not synced in the last hour).
3. `GET /v1/companies/{id}/campaigns/monitor` shows, without a model, each account's
   sync state, every campaign over the last `period_days` of data and the signals
   (what moved against the period before, tested, with severity).

Conversions: `GET .../integrations/{connection_id}/conversions` lists the action types
the account recorded in the last 90 days; `PUT` with `{"action_type": ...}` picks the
one counted (e.g. `offsite_conversion.fb_pixel_purchase`) and resyncs 90 days under
that definition. None picked: impressions, clicks, spend, reach, link clicks and
landing-page views are stored; CVR, CPA and ROAS are unavailable.

A refused token marks the connection `expired` (the user reconnects: Meta user tokens
last about 60 days and cannot be refreshed). A rate limit or outage is retried by the
next sweep. Before businesses outside the Meta app's own roles can connect, `ads_read`
needs Advanced Access (Meta App Review) and the app needs the Marketing API product.

## Ollama

One model, one call at a time:

```
OLLAMA_NUM_PARALLEL=1
OLLAMA_MAX_LOADED_MODELS=1
OLLAMA_FLASH_ATTENTION=1
OLLAMA_KV_CACHE_TYPE=q8_0
OLLAMA_CONTEXT_LENGTH=16384
```

Approved 2026-12-01 from the benchmark on an RTX 4060 Laptop (8 GB), qwen3:8b Q4_K_M:

| Size, KV cache | Result |
| --- | --- |
| 4096, f16 | Only the page read fits; it passes |
| 8192, f16 | Every workload that fits passes (peak 6,492 MiB); profile, strategy and plays do not fit |
| 16384, f16 | The model spills 20% off the GPU: fails |
| 16384, q8_0 | Every workload passes, thinking on and off, plus 3 back-to-back profile calls: 100% GPU, peak 6,792 MiB, slowest p95 103 s (profile, thinking) |

One profile call with thinking on, in an interrupted run, used its whole 8,000-token budget
and returned no JSON; it is a failed call (the caller's fallback applies), not a truncation.

`llm.context_tokens` (default 16384) must equal the server's context. A prompt whose estimate plus its
answer budget exceeds it is refused (`LlmContextError`) before any request, never
truncated. The size comes from `scripts/llm_bench.py` (`reports/llm-bench-<date>/`) and
is approved by the owner.

## Tenant security: shared-token limit

The API has one shared bearer token (`api.token`, plus `api.previous_token` during a
rotation) and no user identity. Any holder can read or change every company by changing
`company_id` in the path. Isolation is query-level only: every route and private table
(voice imports, social connections, campaign rows, conversion definitions,
recommendations, experiments) filters by `organization_id`; nothing checks that the
caller belongs to that organization. `decided_by` and an import's `operator` are
free-text labels.

**This is acceptable for a controlled MVP only.** Until production authentication exists:

- the API is bound to loopback or a private network, and the token lives only in the
  backend that calls it (the Kuberan backend or operator scripts), never in a browser or
  with a customer;
- internal team on pilot companies only; a customer's campaign data is imported only
  with that customer's consent for the pilot;
- the token is rotated through `api.previous_token` whenever someone with access leaves;
- every new route filters by `organization_id` and has a tenant test.

**Production requirement (outside this project):**

- per-user authentication: OIDC or JWT from an identity provider, verified on every
  request;
- one shared dependency that checks the user's membership of the organization on every
  `company_id` route;
- roles: viewer (read), analyst (imports, run jobs), approver (accept or reject
  recommendations and experiments), admin (connections, users);
- an audit log of imports, approvals and experiment changes with user id and time;
  `decided_by` becomes a user id;
- service-to-service tokens scoped per organization; rate limits per user.
