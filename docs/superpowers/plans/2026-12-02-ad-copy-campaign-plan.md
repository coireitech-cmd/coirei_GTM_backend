# Ad Copy, Campaign Brief and Action Plan Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Three new reasoning workflows (Rules, Copy, Campaign) and a rules-only Action Plan route, so a company gets ranked actions, ready ad text and a launch-ready campaign brief from its own data and its competitors' imported ads.

**Architecture:** `Workflow` gains an optional `run` callable so non-standard workflows plug into the existing loop in `reasoning.run_reasoning`; their outputs use the existing result shape (`status`, `facts_used`, `recommendations`) so `experiments.rank` / `store` / `decide` work unchanged. Copy and campaign share one variant validator. The plan is read from stored `recommendation` rows.

**Tech Stack:** Python 3.11, FastAPI, SQLAlchemy Core, Postgres, Pydantic v2, local qwen3:8b via `extract.llm.PageReader`, pytest.

**Spec:** `docs/superpowers/specs/2026-12-02-ad-copy-and-action-plan-design.md`

## Global Constraints
- Meta limits: headline ≤ 40, primary_text ≤ 125, description ≤ 30 characters.
- Meta CTAs: LEARN_MORE, SIGN_UP, SUBSCRIBE, GET_QUOTE, CONTACT_US, BOOK_NOW, SHOP_NOW, DOWNLOAD, APPLY_NOW, GET_OFFER, ORDER_NOW, REQUEST_TIME.
- Claim words dropped unless a cited fact holds them: guarantee(d), #1, number one, best, fastest, cheapest, free.
- No number in any text that no cited fact states (`strategy.numbers`); no `{`, `[`, `<`; no competitor name/domain or `_AT_RIVALS` word in ad text; nothing about a competitor's spend/reach/targeting/results (`market.ads.FORBIDDEN`).
- Copy and campaign facts carry no daily metrics (cache stability); numbers live only in Python-built `test_plan`.
- Copy targets: Meta ads only, ≥ `reasoning.min_impressions` impressions in the last `period_days`, up to 3; 2–3 variants each.
- Campaign: ≤ 5 competitors × latest 5 ads; 2–3 ad sets × 2–3 variants; objective in {leads, signups, sales, traffic}.
- Test sizing: `campaigns.sample_size(p, settings.reasoning.min_relative_effect)`, `underpowered` past `reasoning.max_experiment_days`, randomisation `platform_split_test`, one variant per test.
- Plan suppression window: `reasoning.period_days` (14).
- A model-down job still fails: workflows without a model call do not count as inferred for that check.
- Bump `PROMPT_VERSION` to `reasoning-4`, `SCHEMA_VERSION` to `diagnosis-4`.
- Never write to an ad platform. No Claude attribution in commits.
- Run single test files only when no full-suite run is in progress (shared test DB).

## Review Focus
- An ad with no creative text (image-only) → never a copy target; copy says what is missing.
- The model returns copy for an ad id that is not a target, or repeats the current text → variant dropped.
- A company with no ads at all but competitors' ads imported → campaign brief still produced, `test_plan` says no baseline.
- The same rule fires every day after the user dismissed it → hidden for 14 days.
- Model down on every model workflow while rules produced items → job fails, plan keeps the previous job's items.

Each is pinned by a named test in the owning task below.

---

### Task 1: Variant validator (`adcopy.py`)

**Files:**
- Create: `gtm_crawler/adcopy.py`
- Test: `tests/test_adcopy.py`

**Interfaces:**
- Produces: `META_LIMITS: dict[str, int]`, `META_CTAS: frozenset[str]`, `CLAIMS: re.Pattern`,
  `check_variant(raw: Any, allowed: dict[str, Fact], rival_names: list[str], current: dict[str, str] | None) -> dict[str, Any] | None`
  — returns `{"headline", "primary_text", "description" (may be ""), "cta", "angle", "rationale", "facts": [ids]}` or None.

- [ ] **Step 1: Write failing tests** in `tests/test_adcopy.py` with a small `allowed` map built with `strategy_facts._fact` (one own profile fact "you · value propositions: Book meetings without back and forth; free plan", one own voice fact, one rival fact named "Calendly"):
  - `test_a_good_variant_passes`: headline "Book meetings without the back and forth", primary_text ≤125, cta "SIGN_UP", facts [own profile id] → returned with same fields.
  - `test_limits_and_cta_drop_it`: headline of 41 chars → None; cta "BUY_NOW_PLEASE" → None.
  - `test_unbacked_numbers_and_claims_drop_it`: "Save 50% today" → None; "The best scheduler" → None; "Start free" passes only when a cited fact contains "free".
  - `test_placeholders_and_rivals_drop_it`: "{first_name}, book now" → None; "Better than Calendly" → None; "Unlike competitors" → None.
  - `test_it_must_rest_on_the_company`: citing only the rival fact → None; citing an unknown id → None.
  - `test_same_as_current_is_dropped`: current `{"headline": "Book Meetings  without the back and forth", ...}` vs same words different case/spaces → None.

- [ ] **Step 2: Run** `PYTHONPATH=. ../../../../gtm-crawler/.venv/Scripts/python.exe -m pytest tests/test_adcopy.py -q -p no:cacheprovider` — Expected: FAIL (module missing).

- [ ] **Step 3: Implement** `check_variant` in `gtm_crawler/adcopy.py`: Pydantic model for shape (`str_strip_whitespace`), then the Global Constraints rules in that order; reuse `strategy.numbers`, `reasoning._AT_RIVALS` (import lazily or move to `strategy_facts` if circular), `strategy_facts.identity`, `YOU`. A claim word passes when any cited fact's text contains it (case-insensitive).

- [ ] **Step 4: Run** the same command — Expected: PASS.

- [ ] **Step 5: Commit** `feat(adcopy): validate ad copy variants`.

### Task 2: Pluggable workflows + Rules workflow

**Files:**
- Modify: `gtm_crawler/reasoning.py` (`Workflow`, `load_inputs`, `run_reasoning` loop and model-down check, versions)
- Create: `gtm_crawler/actions.py`
- Test: `tests/test_actions.py`, `tests/test_reasoning_job.py`

**Interfaces:**
- Produces in `reasoning.py`: `Workflow.run: Callable[[Engine, Settings, PageReader | None, int, dict[str, Any]], dict[str, Any]] | None = None`; `Workflow.model: bool = True`; `load_inputs` adds `"rivals": [{"domain","name","pack"}]` (as `strategy.load_inputs` builds them) and `"positioning_map"`.
- Produces in `actions.py`: `rules_workflow(engine, settings, reader, organization_id, inputs) -> dict[str, Any]` returning `{"status": "inferred"|"unavailable", "facts_used": [...], "recommendations": [payload...], "facts": [], "hypotheses": [], "missing": [], "dropped": 0}`; each payload has the `Recommendation` fields plus `"key": "rules:<rule>:<platform>:<level>:<entity_id>"`.

- [ ] **Step 1: Write failing tests** in `tests/test_actions.py` feeding `rules_workflow` hand-made `inputs` whose `signals["items"]` hold:
  - `test_spend_without_results_says_pause`: one `spend_without_results` item on ad `a3` → one rec, key `rules:pause:meta:ad:a3`, direction `decrease`, metric `spend`, action mentions `a3`, cites the signal fact (key `signal.campaign`, with `stats`).
  - `test_falling_ctr_says_test_new_copy` (status `signal`, change < 0, metric `ctr`, level ad) → key `rules:copy:…`, direction `increase`, needs_experiment True.
  - `test_rising_rate_says_shift_budget` (ctr or cvr, change > 0, signal) → key `rules:shift:…`.
  - `test_falling_delivery_flat_spend_says_fatigue` (impressions volume `change` < 0, no spend signal for that entity) → key `rules:fatigue:…`.
  - `test_no_signal_items_is_unavailable` → status `unavailable`.
  - every action text contains only numbers present in its cited fact (`strategy.numbers`).
- In `tests/test_reasoning_job.py`: update `test_the_job_pauses_between_workflows` expected stages to `["ads_sync", "experiments", "inputs", "rules", "campaign", "copy", "performance", "creative"]` (campaign/copy added in Tasks 3–4; add them there), and add `test_model_down_still_fails_with_rule_items`: rows producing a `spend_without_results` signal, model `None` → job `failed`, `GET .../reasoning` still serves the earlier job.

- [ ] **Step 2: Run** `tests/test_actions.py` — Expected: FAIL.

- [ ] **Step 3: Implement** `actions.rules_workflow` (signal → fact via `reasoning.signal_facts`, fixed templates per spec table, `confidence` high for `signal`, medium for described volume changes; effort/risk: pause low/low, copy low/low, shift low/medium, fatigue medium/low) and the `reasoning.py` changes: loop calls `wf.run(...)` when set, else `run_workflow`; `Workflow("rules", ..., run=actions.rules_workflow, model=False)` first in `WORKFLOWS`; model-down check becomes `not any(r["status"] == "inferred" for name, r in results.items() if by_name[name].model)`. Bump versions.

- [ ] **Step 4: Run** `tests/test_actions.py`, then `tests/test_reasoning_job.py`, then `tests/test_reasoning.py` — Expected: PASS.

- [ ] **Step 5: Commit** `feat(reasoning): rules workflow turns signals into actions`.

### Task 3: Copy workflow

**Files:**
- Modify: `gtm_crawler/adcopy.py`, `gtm_crawler/reasoning.py` (`WORKFLOWS`)
- Test: `tests/test_adcopy.py`

**Interfaces:**
- Consumes: `check_variant` (Task 1), `Workflow.run` (Task 2).
- Produces: `copy_targets(inputs, settings) -> tuple[list[dict[str, Any]], dict[str, Any] | None]` (targets and the model ad, each `{"platform","ad_id","creative_id","campaign_id","ad_group_id","text": {...}, "ctr": float}`); `test_plan(rows: list[dict], ad_id: str, s: ReasoningSettings) -> dict[str, Any]` → `{"metric": "ctr", "baseline_ctr", "sample_per_variant", "days", "status": "ready"|"underpowered", "randomisation": "platform_split_test", "how": "Meta A/B Test: variant 1 vs ad <id>"}`; `copy_workflow(engine, settings, reader, organization_id, inputs) -> dict` (same result shape as rules; payload keys add `"variants"`, `"test_plan"`, `"key": "copy:meta:<ad_id>"`).

- [ ] **Step 1: Write failing tests:**
  - `test_targets_are_weak_meta_ads_with_text`: 4 Meta ads with text (CTR 0.5%, 1%, 2%, 3%, each ≥ 1,000 impressions in 14 days), 1 ad with no text, 1 Google ad → targets the two below the median by CTR (lowest first), model ad = the 3% one; text-less and Google never targets.
  - `test_no_text_means_unavailable_without_a_call`: only image ads → `copy_workflow(..., reader=None)` status `unavailable`, `missing` names ad text.
  - `test_copy_facts_carry_no_daily_numbers`: the facts given to the model (capture via fake reader) contain no impressions/clicks/CTR numbers.
  - `test_variants_become_one_rec_per_ad_with_a_test_plan`: fake reader (a `PageReader` over `httpx.MockTransport`, as `tests/test_reasoning_job.model`) answering 3 variants for target ad, 1 for a non-target → one rec, 3 variants, `test_plan.sample_per_variant == campaigns.sample_size(baseline, 0.10)`, `days` from its daily impressions × 0.5 split, key `copy:meta:<ad>`.
  - `test_all_variants_dropped_means_no_rec`.

- [ ] **Step 2: Run** — Expected: FAIL.

- [ ] **Step 3: Implement** in `adcopy.py`: target selection; facts = own `creative.text` facts for targets + model ad, standing lines ("your Meta ad a1 has a click rate below the account's median" — no digits), `strategy_facts.profile_facts(bip)` filtered to positioning/icp keys, own `voice_facts` (≤10, praise first); prompt asks for `{"variants": [...]}`; reuse `inference.workflow_key` / `reuse` / `reader.complete(check=...)` exactly as `reasoning.run_workflow` does (cache under workflow name `copy`); build recs. Register `Workflow("copy", ..., run=adcopy.copy_workflow)` after `rules`.

- [ ] **Step 4: Run** `tests/test_adcopy.py` then `tests/test_reasoning_job.py` — Expected: PASS.

- [ ] **Step 5: Commit** `feat(adcopy): copy workflow writes tested rewrites for weak ads`.

### Task 4: Campaign workflow

**Files:**
- Modify: `gtm_crawler/adcopy.py`, `gtm_crawler/reasoning.py` (`WORKFLOWS`)
- Test: `tests/test_adcopy.py`

**Interfaces:**
- Consumes: `check_variant`, `copy_targets` (model ad), `test_plan`.
- Produces: `competitor_ad_facts(rivals: list[dict]) -> list[Fact]` (party = rival domain, key `ads.ad`, status `found`, latest 5 ads per rival, first 5 rivals); `campaign_workflow(engine, settings, reader, organization_id, inputs) -> dict` with one rec, workflow `campaign`, payload adds `"brief": {"objective","audience","angle","ad_sets","landing_page","test_first","watch"}`, `"test_plan"`, `"key": "campaign"`.

- [ ] **Step 1: Write failing tests:**
  - `test_needs_an_offer_and_rival_ads_or_voice`: profile without value props → unavailable, no call.
  - `test_competitor_ad_facts_cap_and_shape`: 7 rivals × 7 ads → 25 facts, text "Calendly ad · headline: …; text: …; call to action: …".
  - `test_a_brief_passes_with_what_survives`: fake answer with 3 ad sets (one all-invalid) → brief keeps 2; `landing_page` not an own URL → brief dropped… (assert None rec); objective `sales` without a pricing/checkout fact → becomes `traffic`.
  - `test_angle_versus_may_name_rivals_but_not_their_results`: versus "Calendly says 'easy scheduling'" passes; "Calendly's ads perform well" → angle dropped → brief dropped.
  - `test_no_ad_history_means_no_baseline`: company without rows → `test_plan == {"status": "no_baseline", "note": "the first run sets the baseline"}`.

- [ ] **Step 2: Run** — Expected: FAIL.

- [ ] **Step 3: Implement**: requires (offer/value-prop fact + (rival ad facts or own voice)); facts = profile, voice, `competitor_ad_facts(inputs["rivals"])`, `strategy_facts.theme_signals(inputs["themes"], inputs["positioning_map"], names)`, model ad text; validation per spec §2b using `check_variant` for every variant; own URLs = citations/values of own facts; objective backed by funnel facts from `inputs["you"]`/`funnel_table` (signup|demo|trial → signups/leads, pricing|checkout → sales), else `traffic`. Register `Workflow("campaign", ..., run=adcopy.campaign_workflow)` between `rules` and `copy`.

- [ ] **Step 4: Run** `tests/test_adcopy.py`, `tests/test_reasoning_job.py` — Expected: PASS.

- [ ] **Step 5: Commit** `feat(adcopy): campaign brief from profile, voice and competitor ads`.

### Task 5: Action plan route

**Files:**
- Modify: `gtm_crawler/actions.py`, `gtm_crawler/api.py` (route under `Reasoning` tag, next to `/campaigns/monitor`)
- Test: `tests/test_actions.py`

**Interfaces:**
- Consumes: `Recommendation` rows (`payload["key"]`), `meta_ads` connections (sync state), latest reasoning job (`reasoning.reasoning_view` or `_latest`).
- Produces: `plan_view(engine: Engine, organization_id: int, s: ReasoningSettings, now: datetime | None = None) -> dict[str, Any]` → `{"from_job", "synced": [{"account_name","last_synced_at","status"}], "unavailable": [{"workflow","missing"}], "items": [{"id","status","workflow","rank","title","action","why","facts","metric","direction","effort","risk","variants"?,"test_plan"?,"brief"?}]}`; route `GET /v1/companies/{company_id}/campaigns/plan`.

- [ ] **Step 1: Write failing tests** (insert `recommendation` rows directly for two jobs):
  - `test_plan_orders_in_progress_then_campaign_then_rank`.
  - `test_dismissed_items_stay_away_for_the_period`: job 1 rec key `rules:pause:meta:ad:a3` rejected at T; job 2 same key proposed → hidden at T+13 days, shown at T+15.
  - `test_a_proposed_duplicate_of_accepted_work_is_hidden`.
  - `test_model_down_keeps_the_last_good_plan`: latest *completed* job is the source; a failed job's rows are not shown.
  - `test_plan_route_is_per_company` (another company's id → its own empty plan; unknown company 404).

- [ ] **Step 2: Run** — Expected: FAIL.

- [ ] **Step 3: Implement** `plan_view` and the route (`jsonable_encoder`); `why` = rationale + cited fact texts from `Recommendation.facts`.

- [ ] **Step 4: Run** `tests/test_actions.py` — Expected: PASS.

- [ ] **Step 5: Commit** `feat(actions): action plan route`.

### Task 6: Docs, full suite, agents doc

**Files:**
- Modify: `docs/REASONING.md` (modules table: `adcopy.py`, `actions.py`; job chain order; plan route), README one line.

- [ ] **Step 1:** Update docs as above.
- [ ] **Step 2:** `ruff check gtm_crawler tests` and `mypy` on changed modules — Expected: clean.
- [ ] **Step 3:** Full suite (nothing else touching the test DB): `PYTHONPATH=. ../../../../gtm-crawler/.venv/Scripts/python.exe -m pytest tests -q -p no:cacheprovider` — Expected: all pass (baseline 1926 + new).
- [ ] **Step 4:** Commit `docs: ad copy, campaign brief and action plan`.
- [ ] **Step 5:** Update the agents doc (https://claude.ai/artifact/9WVqU3hfLRBPGRbRtrPK4Q): Rules, Copy, Campaign, Action Plan status → built (unpushed).
