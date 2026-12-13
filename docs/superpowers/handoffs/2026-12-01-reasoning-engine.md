# Handoff: Marketing Intelligence Reasoning Engine

Written 2026-12-01, after the audit and the architecture proposal (v2 + final
adjustments). **Nothing is implemented.** The user has approved the architecture in
principle and is reviewing the implementation sequence. **Do not start Step 0 until
the user approves the implementation sequence in chat.**

This file is untracked in the `feat/strategy-engine` worktree. Step 0 creates a new
worktree; copy this file there and commit it with the first commit.

## Where everything is

- **Proposal (binding, the source of truth):** Claude Doc
  https://claude.ai/artifact/JmLwRnPnG1vXyHQgmfPNSW, titled "Marketing Intelligence
  Reasoning Engine — Audit & Architecture Proposal". Read the sections "Decisions",
  "Revised implementation plan (v2)", "Statistical tests and their assumptions",
  "Agent input availability", "Tenant security: shared-token limit" and "Definition
  of done". The older "Integration order and testing" section is marked superseded.
- **Audited code:** `feat/strategy-engine` @ `4a0da93`, worktree
  `.claude/worktrees/strategy-engine` (top of the stack: ad-intelligence,
  competitor-discovery, business-profile, competitor-finder, integration-p1,
  social-intel, voice-of-customer).
- **Memory:** `reasoning-engine.md` in the project memory folder.

## What the engine is

The engine extends `gtm-crawler` with a reasoning layer. Python computes metrics,
statistics, signals and rankings. One Qwen3-8B (Ollama) interprets verified, numbered
facts through one gated call at a time. Pydantic checks the shape of each answer, then
the existing semantic checks run. Every diagnosis separates facts, hypotheses and
missing information. Every recommendation cites its facts. A person accepts a
recommendation before an experiment is designed. No code path writes to an ad
platform.

It stays a modular monolith: FastAPI, PostgreSQL, Alembic, and the existing
`crawl_job` queue and worker. No microservices, frontend, ClickHouse, vector DB or
fine-tuning.

## User decisions (2026-12-01, do not re-ask)

| Decision | Chosen |
| --- | --- |
| Performance data source | Operator CSV import into `campaign_metric` (no Ads API in this project) |
| Pydantic scope | New workflows only; the 10 existing LLM callers migrate later, one PR each |
| `FORBIDDEN` (`market/ads.py:646`) | Applies to any claim about a rival; for own metrics, every number must be in a cited fact |
| Base branch | New `feat/reasoning-engine` off `feat/strategy-engine`, after merging `feat/marketing-intel` |

The user's added constraints (all binding):

- **GPU:**
  - Start at 4096 context.
  - Benchmark 8192 and 16384 as separate runs.
  - Use every existing caller's real maximum prompt and output, up to 8,000 output
    tokens, with thinking on and off.
  - Never assume 16k is safe.
  - Inference stays sequential.
- **One gate:**
  - `PageReader.complete` (sync) and `ChatModel.complete` (async) share exactly one
    gate.
  - A cancelled async waiter must not leak the slot.
  - A Postgres advisory-lock mode is available for multiple workers.
- **Availability:** each agent checks its required inputs. If any is missing, it
  returns `unavailable` and makes no model call. No synthetic, imputed or inferred
  metric values.
- **Statistics:**
  - Each test's assumptions are documented.
  - Proportion tests run only on true proportions.
  - Sample size, MDE and practical significance are checked.
  - Ratio metrics are descriptive only.
- **Latency:** workflow cache, unchanged-input skip, bounded waiting, per-call
  timeout, job-wide inference deadline.
- **Conversions:**
  - A conversion definition and its attribution metadata are stored with every
    import.
  - Conversions > clicks is rejected only under click-only, one-per-click counting.
- **Experiments:**
  - Exactly one control and one treatment.
  - Each variant maps to campaign, ad group or ad ids, with no id in both variants.
  - Each experiment has a measurement window and an attribution lag.
  - The comparison uses the same metric, window and definition; otherwise the
    verdict is `invalid_comparison`.
- **Tenant security:**
  - The shared bearer token (`api.py:235`) is documented as acceptable for a
    controlled MVP only.
  - Per-user OIDC authentication, an org-membership check on every route, roles
    (viewer / analyst / approver / admin) and an audit log are a production
    requirement, outside this project.
- **Branch safety:**
  - Verify the 8 marketing-intel fixes and the migration graph before merging.
  - Never touch the market-audit worktree.
  - Never reset or rewrite history, and never edit migrations 0001–0033.
- **Testing:**
  - 1807 pass / 9 skip is an old recorded result, not a current one.
  - Run targeted tests after each step.
  - Run the full suite at the Step 0 baseline and again before completion.

## Pre-flight facts (read-only checks, 2026-12-01)

- The 8 marketing-intel fixes (`9b28399..e67eefe`) touch 6 source and 6 test files and
  no migrations.
- A trial merge (`git merge-tree`, nothing written) conflicts in
  `gtm_crawler/analysis.py` and `tests/test_marketing.py`. The rest merges cleanly.
- The migration chain is linear from 0001 to 0033, with one head (0033). The new
  migration will be 0034.
- The market-audit worktree is on `fix/locale-number-formats` @ `1dab598` and has 6
  modified files under `market/` and tests. **Do not run anything in it.** Record its
  `git status --porcelain` and HEAD before and after every step.
- GPU: RTX 4060 Laptop, 8,188 MiB VRAM, 347 MiB used at idle, driver 621.01.
- Existing calls need these context sizes:
  - A page read is 4,000 chars plus 600 output tokens, which fits 4096.
  - Profile, compare, marketing, voc and strategy calls send up to 14,000 chars and
    allow up to 8,000 output tokens (`profile_max_tokens`), about 12k tokens in all.
  - Discovery allows up to 3,000 output tokens.
  - These calls must fail closed (`LlmContextError`) when they don't fit; they must
    never be truncated.

## Audit findings that drive the design

- `PageReader.complete` (`extract/llm.py:98`) is used by every LLM caller except the
  market engine. `ChatModel.complete` (`market/llm.py:112`) has separate settings.
  There is no global gate today: `read_crawl` uses a `ThreadPoolExecutor` of 4.
- **Retries stack:** `complete` retries once on ReadTimeout, and `strategy._ask` asks
  twice. With a 600 s timeout, one strategy part can block for about 40 minutes.
- **The cache ignores the model:** strategy and voc cache under fake model names
  (`_CACHE_MODEL = "strategy"` / `"voice"`). The strategy result does not store the
  real model.
- Response schemas are plain dicts, not Pydantic.
- The 11 requested layers mostly exist already:
  - Signals: `strategy_facts.*_signal`, `voc.openings_and_risks`, `marketing.changes`.
  - Context: `strategy_facts.gather`, `for_part`, `number`.
  - Evidence: `pack`, `evidence`, `db/evidence`, `market/verify`.
  - Validation: `strategy._item`, `strategy_plays` checks.
- There is no first-party performance data: no ad-platform, GA4 or CRM data. The only
  figures are onboarding self-reports and live, unstored `own_social` organic metrics.
- Tests fake the model with `httpx.MockTransport` passed to `PageReader`. Reuse that.

## Design summary

New modules:

- `gtm_crawler/inference.py`: the gate (sync and async; process or postgres mode),
  context guard, Ollama model digest, `inference_call` log, `infer(schema=…)`.
- `gtm_crawler/campaigns.py`: CSV import, conversion definitions, metric registry,
  analytics, signals.
- `gtm_crawler/reasoning.py`: workflow specs with `requires()`, context builder,
  Pydantic schemas, semantic validation, ranking, `run_reasoning`.
- `gtm_crawler/experiments.py`: statistics, experiment design, variants, outcome
  evaluation.
- `gtm_crawler/db/migrations/versions/0034_reasoning.py`.
- `scripts/llm_bench.py`.
- Tests: `test_inference.py`, `test_campaigns.py`, `test_reasoning.py`,
  `test_experiments.py`.

Small changes to existing files:

- `extract/llm.py`: gate, context guard, no retry on ReadTimeout, `concurrency`
  default 1.
- `market/llm.py`: same gate.
- `config.py`: gate, deadline and `[reasoning]` settings; `llm.context_tokens`.
- `db/models.py`: `reasoning` job kind, new tables.
- `pipeline.py`: dispatch the new kind; prune `inference_call`.
- `worker.py`: `NEXT["strategy"] = "reasoning"`.
- `api.py`: JSON routes.
- `progress.py`: the new step.
- `strategy.py`, `voc.py`: cache keys use the real model and digest.

Migration 0034 adds `reasoning` to the `crawl_job.kind` check and 8 tables:

- `inference_call`
- `conversion_definition`
- `campaign_metric`
- `recommendation`
- `experiment`
- `experiment_variant`
- `variant_mapping`
- `outcome`

The doc lists their columns.

## Implementation sequence (approval pending)

Full acceptance criteria are in the doc, one paragraph per step.

0. **Branch and merge safety.** Create worktree `.claude/worktrees/reasoning-engine`
   and branch `feat/reasoning-engine` off `4a0da93`. Merge `feat/marketing-intel` as a
   merge commit and resolve the 2 conflicts. Check that `alembic heads` returns only
   0033. Run the targeted tests, then the **full suite as the new baseline**. Create
   the test DB `gtm_crawler_test_reasoning`.
1. **GPU benchmark (needs the user's OK to start Ollama).** Run the workload matrix
   at 4096, 8192 and 16384, one run each. Pass rule: 100% GPU, peak VRAM ≤ 7,600 MiB,
   no truncation, `done_reason = stop`, 0 errors, latency under the caller's timeout,
   valid JSON. Write results to `reports/llm-bench-<date>/`. The user approves the
   context size.
2. **One inference gate.** Covers sync and async calls, the context guard, the
   `inference_call` log and the model digest.
3. **Latency controls.** Per-call timeout, job deadline, workflow cache,
   unchanged-input skip, real model in the strategy and voc cache keys.
4. **Campaign import, conversion definitions, analytics and statistics** (no model).
5. **Agent workflows** with `requires()` availability checks.
6. **Decision ranking and experiment designer**, with control and treatment variants
   and their mappings.
7. **Outcome evaluation**, the strategy → reasoning chain, and JSON API routes. No
   frontend.
8. **Full regression suite against the Step 0 baseline**, ruff and mypy, then the live
   eval on the 5 companies (HubSpot 910, Allbirds 562, Tartine 690, iTechPanda 555,
   Hypelead 879). Performance is tested live only with a real campaign export from the
   user.

## Working rules (from memory)

- No Claude, Anthropic or Co-Authored-By mention in commits or PRs.
- Worktrees live in `.claude/worktrees/`; remove each one after its merge.
- No dry run after merges: tests, lint, mypy and corpus only.
- No "go" is needed between plan tasks once the plan is approved. Still ask before
  pushing, opening a PR, or starting Ollama (`ollama serve` by hand).
- Run one pytest at a time (memory pressure on 16 GB RAM).
- After a reboot, start Docker Desktop, then `docker start scraper10-postgres-1`.
- Test DB env: `GTM_TEST_DATABASE_URL=.../gtm_crawler_test_reasoning`.
- Use the Edit tool, not bash heredocs, for code containing backslashes or non-ASCII.
- Strategy output must be actionable, not observations
  ([[strategy-actionable-goal]]).

## Open items outside this project

- `feat/competitor-discovery` has diverged (1 ahead, 1 behind) and needs a
  merge-or-force decision from the user.
- The strategy-engine stack (37 commits) is pushed to `rajdeepkulkarni/Coirei-GTM`.
  No PRs are open for it.
- E2E cal.com run: job 172 is stuck "running"; the crawl ignores pause in its
  research and extract stages (fix not queued).
