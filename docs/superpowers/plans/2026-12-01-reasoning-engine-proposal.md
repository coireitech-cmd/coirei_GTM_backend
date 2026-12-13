
# Marketing Intelligence Reasoning Engine — Audit & Architecture Proposal
 · 

## Summary
Most of the 11 requested layers already exist in gtm-crawler; the proposal adds 4 modules, 5 tables and one job kind instead of 11 packages. The real gaps are a single inference gate, Pydantic validation, persisted model and input provenance, and any first-party campaign performance data.
Audited: feat/strategy-engine @ 4a0da93 (top of the stack: ad-intelligence, competitor-discovery, business-profile, competitor-finder, integration-p1, social-intel, voice-of-customer). No files changed. Test suite not re-run; last recorded result 1807 pass / 9 skip.
Blocker: the Performance Analyst and the Learning layer have no input data. The repo holds no ad-platform, GA4 or CRM metrics; only self-reported onboarding figures and live-fetched organic social metrics.
Biggest risk on 8 GB VRAM: current code sends up to 4 concurrent requests to Ollama and can block one strategy part for about 40 minutes through stacked retries and 600 s timeouts.
Decisions needed before planning: performance data source, Pydantic scope, the FORBIDDEN word rule, base branch (last section).

## Phase 1: Audit

### 1. LLM clients
Every LLM call except the market engine goes through PageReader.complete(), so that one function is where a single gate belongs.
 | Client

 | File

 | Provider

 | Used by

 | PageReader.complete() (sync, httpx)

 | gtm_crawler/extract/llm.py:98

 | OpenAI-compatible /chat/completions; in practice Ollama qwen3:8b at localhost:11434/v1 (LlmSettings, config.py:879)

 | extract page reads, profile, discovery, compare themes, battlecard, marketing tags, voc tagging, questions, strategy, strategy_plays

 | ChatModel.complete() (async)

 | gtm_crawler/market/llm.py:112

 | Same protocol, separate settings market.llm_* (config.py:859)

 | market narrative and Q&A (market/runner.py:84, market/api.py:162)

No global concurrency limit. read_crawl runs ThreadPoolExecutor(llm.concurrency=4) (extract/llm.py:242): 4 requests hit Ollama at once. ChatModel can point at a second endpoint or model, which means two model loads in 8 GB.
Retries stack. complete() retries once on a transport error, including ReadTimeout; strategy._ask asks twice. With profile_timeout = 600 s, one strategy part can block for about 40 minutes.
Model version not recorded. strategy and voc cache under fake model names (_CACHE_MODEL = "strategy" / "voice", strategy.py:44, voc.py:87). Swapping the model does not invalidate their cache, and the strategy result does not store the real model.
LlmPageResult is the cache for every caller: no organization_id, input references, latency or error field.
The API process makes no LLM calls; all inference runs in the worker.

### 2. Prompts and response schemas
Prompt versions in use: page-llm-3, profile-10, facts-1, offerings-5, brand-1, icp-4, value-prop-2, questions-2, strategy-4, market-narrative-1, plus versions inside discovery (HYP / JUDGE / LIST), voc and compare.
Schemas are plain dicts, not Pydantic: SCHEMA in strategy.py:56, parse_answer in extract/llm.py:152, voc._valid, discovery LIST_SCHEMA.
Pydantic is used only for API request models and market/models.py.
Every request uses response_format: json_object, strips <think> and parses with json.loads.

### 3. Evidence verification already in place
 | Layer

 | Where

 | Quote must appear verbatim on the page

 | evidence.find_quote, db/evidence.check_draft (rejects negated or qualifier-dropping quotes)

 | Re-checking stored evidence

 | market/verify.py (re-extracted or stored)

 | Citation and number checks on model text

 | market/llm.validated: each sentence cites [ev_id], numbers must be in the cited excerpt

 | Strategy item checks

 | strategy._item: cited ids allowed, identity-only facts rejected, ABOUT_YOU needs your own fact, no numbers outside cited facts, FORBIDDEN blocks spend / reach / performance wording, rival names must be in cited facts

 | Play checks

 | strategy_plays: claims_ok, quotes_ok, contacts_ok, placeholders_ok, field_ok, outside_rivals

 | Fact and citation format

 | pack.fact / cite / unavailable

### 4. Strategy engine architecture
Chain: analysis job → voc job → strategy job (worker.NEXT).
strategy.run_strategy: load_inputs (business profile, own pack, analysis view, rival packs, voice view) → strategy_facts.gather (numbered facts f1..f60 plus derived signals) → one call each for positioning, icp, channels (write_part: call, validate, cache) → plan via strategy_plays.write_plan (outline call, then one call per play, validate).
Result stored in crawl_job.result["strategy"]. A FAILED job keeps the last good result served.
Parts degrade independently (unavailable plus a note). After the first MODEL_DOWN the remaining calls are skipped. Pause is checked between parts.

### 5. Job queue and worker
One table, crawl_job, for every kind: crawl, refresh, discovery, analysis, voc, strategy (db/models.py:57, CHECK constraint).
FOR UPDATE SKIP LOCKED claim, lease with heartbeat every lease / 3, pause and cancel delivered by heartbeat, max_job_attempts = 5, dead letters, max_queued cap raising QueueFull.
One job at a time per worker; market runs are claimed only when no crawl job waits.
Dispatch by kind in pipeline._run_job (pipeline.py:185-205).

### 6. Database and migrations
Alembic at 0033 (0033_strategy.py, 34 revisions).
Relevant tables: crawl_job, llm_page_result, voice_item, ad, ad_observation (append-only), social_capture, social_connection (Fernet-encrypted tokens), competitor_pack, company_verification, market_research, cost_event.
No tables for diagnoses, recommendations, experiments, outcomes or campaign metrics.

### 7. Reusable analytics and marketing modules
 | Need

 | Already exists

 | Signals

 | strategy_facts: theme_signals, price_signal, channel_signal, voice_signals, segment_signal; voc.openings_and_risks; marketing.changes

 | Context

 | strategy_facts.gather / for_part / number; strategy.load_inputs

 | Funnel

 | funnel.py: page kinds, forms, journey, trust signals (site structure only)

 | Creative and messaging

 | compare.themes, marketing.tag_items, battlecard.positioning_map, market/ads.py (manual import)

 | Audience

 | voc (aspects, shares), profile ICP, own_social IG breakdowns (age, gender, country)

 | Stats

 | own_social._private medians, market/scoring, market/sizing; stdlib statistics only, no numpy or scipy

### 8. Test coverage
 | Area

 | Tests

 | strategy (core, facts, plays, write, report)

 | 15, 24, 34, 16, 10

 | voc / voice

 | 16 / 37

 | marketing

 | 31

 | funnel

 | 6

 | market_ads

 | 20

 | own_social

 | 10

 | extract_llm

 | 6

 | jobs / queue

 | 14 / 8

 | evidence / truthfulness

 | 15 / 19

 | market

 | 86

The model is faked with httpx.MockTransport passed into PageReader; new tests can reuse it. No test covers concurrent LLM calls, timeout-retry stacking or model version persistence.

## Duplicates and conflicts
Six items affect the design; the data gap (4) blocks two of the six agents.
Two LLM clients (PageReader, ChatModel) with separate settings. Both must go through one gate.
Copied helpers. <think> stripping is in extract/llm, voc and questions; JSON parsing is profile._json; cache helpers exist separately in strategy, voc, discovery _cached_call, questions _stored_wording and extract/llm.
FORBIDDEN (market/ads.py:646) conflicts with a Performance Analyst. It removes any mention of impressions, conversion, CTR, ROAS or spend, because competitor ad data has no performance figures. New workflows need those words for your own metrics, so the rule must apply per claim: keep it for claims about rivals; for your own metrics, check numbers against cited facts instead.
Performance Analyst has no data source. No ad-platform, GA4 or CRM data exists. The only figures are self-reported onboarding fields (monthly_marketing_budget, monthly_leads, lead_conversion_rate, average_order_value) and organic metrics from own_social, fetched live and not stored. Learning is blocked for the same reason.
Tenant isolation is one shared bearer token (api.py:235) plus organization_id filters in queries. Private rows (voice imports, social connections) are filtered per org. No per-user auth exists in gtm-crawler; new tables follow the same pattern.
Branch state. The 8 marketing-intel fix commits (9b28399..e67eefe) are not in the strategy-engine stack; feat/competitor-discovery has diverged; the market-audit worktree has uncommitted changes.

## Files to modify and new files
Nine existing files change in small, local ways; nine new files hold the engine and its tests.

### Files to modify
 | File

 | Change

 | gtm_crawler/extract/llm.py

 | Gate, wait timeout and busy error in PageReader.complete; optional tag / refs kwargs; call logging; no retry on ReadTimeout

 | gtm_crawler/market/llm.py

 | ChatModel.complete goes through the same gate

 | gtm_crawler/config.py

 | Gate settings (max_waiting, wait_timeout, job inference budget); default llm.concurrency = 1; [reasoning] section

 | gtm_crawler/db/models.py

 | reasoning in JOB_KINDS; new tables

 | gtm_crawler/pipeline.py

 | Dispatch reasoning; prune inference_call

 | gtm_crawler/worker.py

 | NEXT["strategy"] = "reasoning"

 | gtm_crawler/api.py

 | Campaign and outcome import, reasoning view, recommendation accept / reject, experiments

 | gtm_crawler/progress.py

 | Reasoning step

 | gtm_crawler/strategy.py, gtm_crawler/voc.py

 | Cache key uses the real model; persist model name and digest

### New files
 | File

 | Holds

 | gtm_crawler/inference.py

 | Gateway: gate, Ollama model digest, inference_call log, infer(schema=PydanticModel) with one repair retry

 | gtm_crawler/campaigns.py

 | Campaign CSV import (same pattern as voice.import_reviews), analytics, signals

 | gtm_crawler/reasoning.py

 | Workflow specs, context builder, Pydantic schemas, semantic validation, decision engine, run_reasoning

 | gtm_crawler/experiments.py

 | Experiment design (sample size), outcome evaluation

 | gtm_crawler/db/migrations/versions/0034_reasoning.py

 | Migration

 | tests/test_inference.py, tests/test_campaigns.py, tests/test_reasoning.py, tests/test_experiments.py

 | Tests

## Phase 2: Architecture
One new worker job kind, reasoning, runs every agent in turn through one gated Qwen call; Python computes every metric, statistic and ranking.
The API only stores imports and queues jobs; every model call happens in the worker, one at a time, behind the gate.
Outcomes imported after an accepted experiment become inputs to the next reasoning run.

### Layer mapping
 | Layer

 | Implemented as

 | 1 Analytics

 | campaigns.py (new) plus existing funnel, own_social, voc, market/scoring

 | 2 Signals

 | campaigns.signals (new) plus existing strategy_facts.*_signal, voc.openings_and_risks, marketing.changes

 | 3 Context Builder

 | reasoning.context() reusing the strategy_facts Fact format and numbering

 | 4 Evidence Builder

 | Existing pack, evidence, db/evidence; each fact keeps its source references

 | 5 Orchestrator

 | reasoning.run_reasoning (same shape as run_strategy)

 | 6 Agents

 | One WorkflowSpec per agent in reasoning.py; GTM Strategy Analyst is the existing strategy job, used as input, not re-run

 | 7 Gateway

 | inference.py plus a gate inside PageReader.complete

 | 8 Validation

 | Pydantic for shape, then existing semantic checks (strategy._item rules)

 | 9 Decision

 | reasoning.rank(): Python scoring; Qwen never ranks

 | 10 Experiment Designer

 | experiments.design(): Python sizes the test, Qwen only words the hypothesis

 | 11 Learning

 | experiments.evaluate(): Python, run at the start of each reasoning job

### Module responsibilities and output contract
Diagnosis (Pydantic): facts[] may cite only facts with status found or derived; hypotheses[] each cite ids, give low / medium / high confidence and what would confirm them; missing[] names the missing data and why it matters.
Recommendation: action, rationale, supporting_facts (at least one that is not identity-only), expected direction of effect (no number unless a cited fact holds it), effort enum, needs_experiment.
Python computes: CTR, CVR, CPC, CPA, ROAS; Wilson intervals; two-proportion z-test (statistics.NormalDist, stdlib only); period-over-period change; sample size per variant.
Agents: Performance (campaign metrics), Creative (themes, tags, ads, own posts), Audience (voc, ICP, social breakdowns), Funnel (funnel.py plus campaign conversion steps), GTM Strategy (existing job output), Experiment Designer (accepted recommendations).

## Database, inference and failure handling
Migration 0034 adds 8 tables and one job kind; inference runs one call at a time at about 6.5–7 GB VRAM; failures reuse the existing job machinery.

### Database changes (migration 0034)
 | Table

 | Key columns

 | inference_call

 | org_id, job_id, workflow, model, model_digest, prompt_version, input_sha256, context_refs JSONB, output JSONB, status (valid / invalid / timeout / busy / error), dropped count, latency_ms, tokens, created_at. Also the cache for new workflows; pruned at 90 days

 | conversion_definition

 | org_id, import_id, platform, event_name, counting (one_per_click / every), attribution_model, attribution_label, click_window_days, view_window_days, includes_view_through, created_at

 | campaign_metric

 | org_id (private), import_id, conversion_definition_id, operator, raw_sha256, platform, campaign_id, ad_group_id, ad_id, creative_id, day, impressions, clicks, spend, conversions, revenue, currency. Unique on (org, platform, campaign, ad, day, import)

 | recommendation

 | org_id, job_id, workflow, rank, payload JSONB, facts JSONB, status (proposed / accepted / rejected / done), decided_by (operator label in the MVP, user id in production), decided_at

 | experiment

 | org_id, recommendation_id, hypothesis, primary_metric, metric_kind, conversion_definition_id, alpha, power, mde, min_sample_per_variant, measure_start, measure_end, attribution_lag_days, max_days, stop_rule, status, verdict, diff, ci_low, ci_high, p_value

 | experiment_variant

 | experiment_id, role (control / treatment; one each, enforced by a unique index), name, allocation_share

 | variant_mapping

 | variant_id, experiment_id, platform, campaign_id, ad_group_id, ad_id, creative_id. Unique on (experiment_id, platform, campaign_id, ad_group_id, ad_id) so an id belongs to one variant

 | outcome

 | experiment_id, variant_id, metric, numerator, denominator, value, window_start, window_end, conversion_definition_id, source (computed or import_id)

crawl_job.kind gains reasoning. The diagnosis view stays in crawl_job.result, as strategy does.

### Inference on 8 GB VRAM
Ollama environment: OLLAMA_NUM_PARALLEL=1, OLLAMA_MAX_LOADED_MODELS=1, OLLAMA_FLASH_ATTENTION=1, OLLAMA_KV_CACHE_TYPE=q8_0, OLLAMA_CONTEXT_LENGTH=<largest size that passes the benchmark, starting at 4096>, OLLAMA_KEEP_ALIVE=30m.
Memory estimate: weights about 5.0 GB. KV cache about 144 KB per token in f16 (36 layers × 8 KV heads × 128 dims × 2 × 2 bytes); at 16k context that is 2.3 GB in f16 or about 1.2 GB in q8_0, for roughly 6.5–7 GB total. Check with ollama ps: it should show 100% GPU.
Gate: one threading.BoundedSemaphore(1) inside PageReader.complete, a waiting counter capped at max_waiting (e.g. 4) and an acquire timeout. Busy or timed out raises a subclass of LlmError, so every existing caller's graceful-failure path already handles it. The market ChatModel takes the same gate. In-process only; a Postgres advisory lock replaces it if a second worker process is ever run.
Budget per call: at most about 6k input tokens (facts capped at 60 × 220 characters, as now) and 4k output including thinking. Reasoning workflows use reasoning_effort=medium; wording-only tasks use none.
Retries: no transport retry on ReadTimeout, so one call is capped at its timeout, not double it.
Structured output: try Ollama's json_schema response format generated from each Pydantic model; if the installed Ollama rejects it, fall back to json_object plus Pydantic validation. Thinking combined with grammar constraints needs a live test.
Speed: about 2–4 minutes per reasoning call on the laptop, so 5 workflows at about 2 calls each is roughly 20–40 minutes per company. Mitigations: cache by input hash; a workflow with missing inputs makes no call (Performance with no campaign import is unavailable); skip workflows whose inputs have not changed.

### Queue and failure handling
Reuse crawl_job: lease, heartbeat, pause between workflows, max_queued, dead letters. Nothing new to build.
Chain: strategy → reasoning. A campaign or outcome import also queues a reasoning job.
Per workflow: ends inferred, unavailable or failed with a note. After the first MODEL_DOWN, remaining calls are skipped (existing pattern).
Whole job: if every workflow fails for want of the model, the job is FAILED and the last good result stays served (existing pattern).
Budget: a job-wide inference deadline is checked before each call; when it runs out, the job completes as partial.
No path to change campaigns. Qwen has no tools; output is stored as data only; recommendations stay proposed until a person accepts them. A test asserts connect.py requests only read scopes.

## Integration order and testing
Superseded by the revised plan v2 below. Seven steps on one branch, feat/reasoning-engine off feat/strategy-engine; only the last needs Ollama running.
 | Step

 | Work

 | Needs Ollama

 | 0

 | Merge the 8 marketing-intel fixes into the stack

 | No

 | 1

 | Gateway: gate, inference_call, model digest, timeout fix

 | No (MockTransport)

 | 2

 | Campaign import, analytics, signals

 | No

 | 3

 | Reasoning job with Performance, Funnel, Creative and Audience workflows; Pydantic schemas; validation

 | No

 | 4

 | Decision ranking, experiment designer, recommendation and experiment tables and routes

 | No

 | 5

 | Outcome import and evaluation

 | No

 | 6

 | Live eval: 5 companies plus a synthetic campaign CSV

 | Yes (started by you)

Existing modules are not rewritten. Their move to Pydantic and the cleanup of copied cache code come later, one PR each, with current tests as the safety net.

### Testing strategy
Unit: stats against known values (Wilson, z-test, sample size); signal thresholds; Pydantic rejecting bad shapes.
Validation cases that must be dropped: an invented number, an unknown fact id, an identity-only citation, a rival claim using FORBIDDEN words, a hypothesis presented as a fact.
Gateway: 2 threads → calls run one after the other; waiting queue full → busy error; slow transport → timeout with no retry; model digest persisted; cache invalidated when the model changes.
Integration (Postgres test DB): chain queues reasoning; pause and resume; model down → FAILED with the previous result kept.
Tenant: org B cannot read org A's campaigns, recommendations or experiments.
Security: recommendation routes only change status; connect.py scopes are read-only.
Regression: full suite (about 1807) stays green.

## Decisions
All four decided on 2026-12-01, each taking the recommended option; the implementation plan follows from these.
 | Decision

 | Chosen

 | Why

 | Performance data source

 | Operator CSV import of own campaign metrics into campaign_metric

 | Same proven pattern as review and ad imports; no developer tokens or app review; API connectors can feed the same table later

 | Pydantic scope

 | New workflows only; existing 10 callers migrate later, one PR each

 | Keeps 1807 passing tests untouched; meets the requirement for everything this engine adds

 | FORBIDDEN rule

 | Applies to any claim about a rival; own-metric claims pass only when every number is in a cited fact

 | Keeps the guard against invented competitor ad figures while letting the Performance Analyst name CTR, spend, conversions

 | Base branch

 | New feat/reasoning-engine off feat/strategy-engine, after merging the 8 marketing-intel fixes

 | Strategy-engine is the top of the stack; the fixes would otherwise conflict later

## Revised implementation plan (v2)
Nine gated steps replace the earlier seven; nothing is implemented until you approve. Four final adjustments are folded in: full-size GPU workloads, conversion definitions, experiment variants and the shared-token limit. Today's read-only checks changed two things: the marketing-intel merge conflicts in 2 files, and existing profile, strategy and discovery calls need about 12k tokens, so they cannot run at 4096 context.

### Pre-flight facts (read-only checks, 2026-12-01)
 | Check

 | Result

 | 8 marketing-intel fixes (9b28399..e67eefe)

 | Touch 6 source and 6 test files; no migrations

 | Trial merge (git merge-tree, nothing written)

 | Conflicts in gtm_crawler/analysis.py and tests/test_marketing.py; 4 other files merge cleanly

 | Migration chain

 | Linear 0001–0033, one head (0033)

 | market-audit worktree

 | fix/locale-number-formats @ 1dab598, 6 modified files under market/ and tests; will not be touched

 | GPU

 | RTX 4060 Laptop, 8,188 MiB total, 347 MiB used at idle, driver 621.01

 | Context need of existing calls

 | Page read: 4,000 chars + 600 output tokens (fits 4096). Profile, strategy, discovery: up to 14,000 chars + 8,000 output tokens (needs about 12k)

 | Previous test result

 | 1807 pass / 9 skip is a recorded result, not a current one; Step 0 re-measures it

### Implementation sequence
Each step ends only when its acceptance criteria hold; targeted tests run after every step and their output is recorded.
Step 0. Branch and merge safety
Record git status --porcelain and HEAD of the market-audit worktree before and after every step. No command runs inside it.
New worktree .claude/worktrees/reasoning-engine, branch feat/reasoning-engine off feat/strategy-engine @ 4a0da93.
Merge feat/marketing-intel as a merge commit: no rebase, reset, amend or force push. Resolve the 2 conflicts keeping both sides' behaviour.
Migrations 0001–0033 are never edited; 0034 is only ever added on top.
Recovery plan: before push, a failed merge is undone by deleting the new worktree and branch (feat/strategy-engine is untouched). Migrations run only on a new test DB gtm_crawler_test_reasoning. Before 0034 touches any shared DB (e2e), take a pg_dump; rollback is a tested alembic downgrade 0033 or restoring the dump.
Acceptance: merge commit exists; test_analysis, test_marketing, test_compare, test_content, test_funnel, test_commercial, test_strategy* pass; alembic heads returns only 0033; market-audit status and HEAD identical before and after; full suite run on the merged branch before any new code, recorded as the regression baseline.
Step 1. GPU benchmark (before any code depends on a context size)
scripts/llm_bench.py calls native Ollama /api/chat with options.num_ctx and num_predict; one separate run per context size (4096, 8192, 16384), Ollama restarted between runs; OLLAMA_NUM_PARALLEL=1, OLLAMA_MAX_LOADED_MODELS=1; requests strictly sequential.
Workloads are every existing caller's real maximum prompt and output, built from stored real inputs (table below).
Each workload runs with thinking off and on (none and medium), 5 calls each, plus one sustained run of 3 back-to-back maximum calls to catch heat and memory creep.
A workload whose prompt plus maximum output exceeds the context size is recorded does not fit and not sent, since sending it would truncate.
Recorded per call: peak nvidia-smi memory sampled every 0.5 s across the whole generation (the KV cache grows with output), ollama ps processor split, prompt_eval_count against tokens sent, eval_count, done_reason (stop or length), time to first token, total latency, tokens/s, GPU temperature and clock, HTTP errors, timeouts against the caller's own timeout, JSON parse success.
KV cache f16 first; q8_0 with flash attention as its own run only for a size where f16 fails.
 | Workload

 | Caller

 | Maximum prompt

 | Maximum output tokens

 | Thinking

 | Page read

 | extract/llm

 | 4,000-char page + system prompt

 | 600

 | Off

 | Question wording

 | questions

 | Company context + open questions

 | 2,000

 | Off

 | Discovery judge and listing read

 | discovery

 | Up to 8,000 chars of listing or evidence

 | 3,000

 | Off

 | Profile, themes, marketing tags, voc tags

 | profile, compare, marketing, voc

 | Up to 14,000 chars of evidence

 | 8,000

 | On and off

 | Strategy part and play

 | strategy, strategy_plays

 | 60 facts × 220 chars + rules

 | 8,000

 | On and off

 | Market narrative

 | market/llm

 | 40 evidence excerpts

 | 800

 | Off

 | New reasoning workflows

 | reasoning

 | Set from these results

 | Set from these results

 | On and off

Acceptance: a workload passes at a size only when every one of its calls shows 100% GPU in ollama ps, peak VRAM ≤ 7,600 MiB throughout generation, no truncation, done_reason = stop (a length stop fails that budget), 0 HTTP errors, latency under the caller's configured timeout (600 s for profile and strategy, 120 s for page reads) and valid JSON. Results per size and workload, with a summary matrix, in reports/llm-bench-<date>/. Production llm.context_tokens = the largest size at which every existing workload that fits passes, approved by you. A workload that passes at no size (likely profile and strategy at 8,000 output tokens if 16384 fails) gets a separate budget decision and fails closed until then, never truncated. New workflow budgets are set from the measured p95 latency and output length.
Step 2. One inference gate (inference.py)
One module-level gate, capacity 1, shared by PageReader.complete (sync) and ChatModel.complete (async).
Sync: with gate.slot() on a threading.Condition; waiting count above max_waiting raises LlmBusy at once; wait beyond wait_timeout raises LlmBusy.
Async: async with gate.aslot() runs the blocking acquire in a thread; if the awaiting task is cancelled, a done-callback releases the slot the moment the thread gets it, so no slot leaks.
Distributed: inference.coordination = "process" | "postgres". In postgres mode, after the in-process slot the call takes a session advisory lock (pg_try_advisory_lock, polled until the wait deadline) on a dedicated connection held for the call; a dead process frees it automatically. Default process (one worker today).
LlmBusy, LlmTimeout, LlmContextError subclass LlmError, so every existing caller's fallback applies unchanged.
Context guard: estimated prompt tokens + max_tokens above llm.context_tokens is refused before any HTTP request; a reply whose prompt_tokens shows truncation counts as failed.
llm.concurrency default 1; every call logged to inference_call with model, digest (/api/tags, read once per process), prompt version, input hash, refs, status, latency, tokens.
Acceptance: 2 sync threads never overlap (recorded timestamps); mixed sync and async callers never overlap; a cancelled async waiter leaves the gate free; caller max_waiting + 1 gets LlmBusy within 50 ms; wait timeout fires within timeout + 0.5 s; postgres mode serializes two connections and frees the lock when the holder's connection dies; an oversize prompt sends no request; test_extract_llm, test_strategy_write, test_voc, test_market pass unchanged.
Step 3. Latency controls
Per-call timeout = min(llm.timeout, time left in the job deadline). No retry on ReadTimeout; one retry only on connect error or HTTP 5xx.
Job-wide reasoning.max_inference_seconds, checked before every call; once spent, remaining workflows are unavailable: inference deadline and the job completes partial.
Workflow cache key = sha256(workflow, prompt version, schema version, model digest, canonical context JSON); a hit returns the stored validated output with zero calls.
Unchanged-input detection: a workflow whose context hash equals its last successful run for the org is skipped, its output reused and reused_from_job recorded.
strategy and voc cache keys switch from the fake names to the real model and digest.
Acceptance: a second run on unchanged data makes 0 HTTP calls (MockTransport counter); a changed digest misses the cache; with a 1 s deadline and a slow transport the job ends partial within deadline + one call timeout; a timed-out call is sent exactly once.
Step 4. Campaign import, analytics and statistics (no model)
CSV import into campaign_metric: operator recorded, org-private, raw hash kept, idempotent per import_id.
Every import declares its conversion definition, persisted in conversion_definition: platform, conversion event name, counting (one_per_click or every), attribution model (last_click, first_click, linear, data_driven, or other with a label), click-through window in days, view-through window in days, and whether view-through conversions are included. A conversions column without a definition is rejected.
Rows always rejected, listed and never corrected or imputed: clicks > impressions, a negative value, an unknown currency, a missing date, a duplicate key within one import.
Conversions > clicks is rejected only when the definition makes it impossible: counting one_per_click with click-through attribution only. Under every, or with view-through included, it is accepted.
Metric registry: CTR = clicks / impressions is a proportion. CVR = conversions / clicks is a proportion only under that same click-only, one-per-click definition; otherwise it is a ratio, reported descriptively and labelled not tested. CPC, CPA and ROAS are ratios.
Trends and comparisons use only rows sharing one conversion definition; mixed definitions are reported not comparable.
Acceptance: reference-value tests for every formula; conversions > clicks accepted under every or with view-through, rejected under click-only one_per_click; CVR gets a proportion test only under that definition; rows with different definitions are never compared; a ratio metric never gets a p-value; a failed success-failure condition gives insufficient_data; org B cannot read org A's rows or definitions.
Step 5. Agent workflows with availability checks (reasoning.py)
Each workflow declares requires(inputs) returning the missing evidence; anything missing means unavailable with the list and zero model calls (table below).
Pydantic schema per workflow, then the existing semantic checks: cited ids exist, every number appears in a cited fact, FORBIDDEN applies to any claim about a rival.
Metric values come only from Python facts. A metric-looking number the model writes without a cited fact drops the item; nothing is synthesized, estimated or imputed.
GTM Strategy reads the latest completed strategy job and is unavailable if there is none.
Acceptance: for Performance, Creative, Audience and Funnel, a test with the required evidence missing returns unavailable and sends 0 requests; with evidence present the output validates; an invented number is dropped; a hypothesis placed in facts[] without a found or derived citation is dropped.
Step 6. Decision engine and experiment designer
Ranking in Python: BH-adjusted significance, practical effect size, volume, evidence count. Qwen never ranks.
Experiments only from recommendations a person accepted. Each experiment records its hypothesis, primary metric and metric kind, conversion definition and attribution model, α 0.05, power 0.8, MDE, minimum sample per variant, measurement window (start and end date), attribution lag (= the definition's click-through window), max_days, stop rule and status.
Variants: exactly one control and one treatment in the MVP, each with its allocation share.
Variant mapping: each variant lists the platform campaign, ad group and ad or creative ids that make it up. An id maps to only one variant per experiment; control and treatment may share a campaign only when mapped at ad level.
Python computes the baseline from the control's mapped ids over at least 14 days before the start, the sample size per variant, the expected duration from daily volume and the MDE at that duration. MDE above the practical threshold or duration above max_days marks the design underpowered, not runnable. Qwen only words the hypothesis.
No code path writes to an ad platform; a test asserts connect.py requests read-only scopes.
Acceptance: ranking identical across runs on the same input; sample size and MDE match reference values; an underpowered design is flagged; an experiment with no control, two controls, no treatment, or an id mapped to both variants is refused; recommendation and experiment routes only change status and design records.
Step 7. Outcome evaluation, chain and API (no frontend)
Outcome per variant is computed from the campaign_metric rows of that variant's mapped ids inside the measurement window, under the experiment's conversion definition; operator-imported outcome rows are accepted with the same keys.
Evaluation runs only after measurement end + attribution lag, and only when both variants reached the planned sample (no early peeking); past max_days the verdict is inconclusive.
Treatment is compared with control on the same metric, window and definition: absolute difference, relative lift, confidence interval of the difference; the z-test only for proportion metrics meeting its assumptions; then the practical-significance threshold. Verdict: win, loss, inconclusive, or invalid_comparison (a variant without data, a definition or window mismatch, or an id found in both variants' data).
Chain strategy → reasoning; a campaign or outcome import queues a reasoning job.
JSON API routes only: imports, reasoning view, recommendation accept / reject, experiments and variants.
Acceptance: evaluation before measurement end + lag returns pending; rows outside the window or under another definition are excluded (tested); each mismatch gives invalid_comparison; lift and interval match reference values; the chain queues exactly one reasoning job; pause and resume between workflows; model down → job FAILED with the previous result still served; tenant tests on every new route.
Step 8. Verification and live evaluation
Full regression suite on the final branch, compared with the Step 0 baseline; ruff and mypy clean on changed files.
Live eval on the 5 known companies at the approved context size (needs your OK to start Ollama). Companies without a campaign export must show Performance unavailable. Performance is evaluated live only with a real export you provide; otherwise only by tests.
Acceptance: no test that passed at baseline fails; inference never exceeds one concurrent call (from inference_call timestamps); peak VRAM during the eval stays under the Step 1 limit.

### Statistical tests and their assumptions
Every signal needs statistical and practical significance; ratio metrics get no significance test in the MVP. All tests use the stdlib only (math, statistics.NormalDist).
 | Method

 | Used for

 | Assumptions

 | Not used when

 | Wilson score interval (95%)

 | Confidence interval of one proportion (CTR, CVR)

 | Binary outcome per trial; trials independent; trial count fixed

 | Ratio metrics

 | Two-proportion z-test (pooled, two-sided, no continuity correction)

 | Variant A vs B, or period vs period, on CTR or CVR

 | Independent samples; n·p ≥ 10 and n·(1−p) ≥ 10 in both groups; numerator events are a subset of denominator events; fixed horizon, no peeking

 | Success-failure condition fails (→ insufficient_data); ratio metrics; overlapping periods

 | Benjamini–Hochberg (FDR 0.05)

 | All campaign × metric tests in one run

 | Tests independent or positively dependent

 | Only one test in the run

 | Sample size per variant (two proportions, α 0.05 two-sided, power 0.8)

 | Experiment design

 | Baseline from at least 14 days of imported data; equal split; stable daily volume

 | No baseline for the metric

 | Minimum detectable effect at planned duration

 | Experiment feasibility

 | Same as sample size; duration capped at max_days

 | No baseline

 | Practical significance

 | Every signal and every verdict

 | Relative change ≥ reasoning.min_relative_effect (default 10%) and counts ≥ min_events in both groups

 | Never skipped

 | Descriptive only (value, period change)

 | CPC, CPA, ROAS

 | Spend is continuous and heavy-tailed; no valid proportion test

 | Always labelled not tested

Caveats stated in every output: impressions are not independent people (frequency), so CTR tests are approximate. Period-over-period comparisons are signals, not causal findings; only experiments support causal claims. Comparisons are made within the same campaign so a change in mix is not read as a change in performance.

### Agent input availability
An agent missing any required input returns unavailable with the list of what is missing and makes no model call; optional inputs only add context.
 | Agent

 | Required (any missing → unavailable)

 | Optional context

 | Performance

 | Imported campaign_metric rows for the org in the last 90 days, impressions ≥ min_impressions

 | Conversions, revenue (their metrics are missing when absent)

 | Creative

 | Own creatives with metrics: campaign rows with creative_id, or own_social posts with metrics

 | Competitor themes, imported competitor ads

 | Audience

 | A completed voc job with ≥ min_voice_items non-thin items for the company, or own_social audience breakdowns, or a confirmed ICP profile field

 | Rivals' voice of customer

 | Funnel

 | Own site funnel found in the latest analysis pack

 | Campaign clicks and conversions (rates are missing when absent)

 | GTM Strategy

 | A completed strategy job

 | None

 | Experiment Designer

 | A recommendation a person accepted, plus ≥ 14 days of baseline for its metric

 | None

### Tenant security: shared-token limit
The API has one shared bearer token and no user identity; that is acceptable only for a controlled MVP, and per-user authentication with roles is a production requirement.
Current state
authorized() (api.py:235) checks one Bearer token, plus the previous one during rotation. Any holder can read or change every company by changing company_id in the path.
Isolation is query-level only: routes and private tables (voice imports, social connections, and the new campaign, experiment and recommendation tables) filter by organization_id; nothing checks that the caller belongs to that organization.
No users, roles or per-user audit; decided_by and import operator are free-text labels.
MVP restriction (in force until production auth exists)
API bound to loopback or a private network; the token lives only in the backend that calls it (Kuberan backend or operator scripts), never in a browser or with a customer.
Internal team on pilot companies only; a customer's campaign data imported only with that customer's consent for the pilot.
Token rotated through the existing previous_token mechanism whenever someone with access leaves.
New routes add no weakening: each filters by organization_id and has a tenant test.
Production requirement (outside this project)
Per-user authentication: OIDC or JWT from an identity provider, verified on every request.
Authorisation: one shared dependency checks the user's membership of the organization on every company_id route.
Roles: viewer (read), analyst (imports, run jobs), approver (accept or reject recommendations and experiments), admin (connections, users).
Audit log of imports, approvals and experiment changes with user id and time; decided_by becomes a user id.
Service-to-service tokens scoped per organization; rate limits per user.

### Definition of done
The engine is done only when every item below is shown with recorded output, not assumed.
Steps 0–8 acceptance criteria met, each with its test output saved
Benchmark covers every existing workload at its real maximum prompt and output, thinking on and off; context size approved by you
Exactly one gate for sync and async calls; never more than one concurrent model call in inference_call
Every agent returns unavailable when its required evidence is missing; no synthetic or inferred metric values anywhere
Conversion definitions persisted with every import; conversions > clicks rejected only under click-only one_per_click
Every experiment has exactly one control and one treatment with non-overlapping mappings; evaluation compares them on the same metric, window and definition
Every statistical output names its test and assumptions, or is labelled not tested / insufficient_data
Cache, unchanged-input skip, bounded waiting, per-call timeout and job deadline each covered by a test
Full regression suite: no test that passed at the Step 0 baseline fails
market-audit worktree unchanged; migrations 0001–0033 unchanged; 0034 downgrade tested
Shared-token limit documented, MVP restriction in place, per-user auth and roles recorded as a production requirement
No microservice, frontend change, fine-tuning or ad-platform write path added
Nothing pushed or merged into a shared branch without your OK
