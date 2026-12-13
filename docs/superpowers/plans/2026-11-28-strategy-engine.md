# GTM Strategy Engine Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task (user chose inline execution; one code-review subagent at the end only). Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** After a company's competitor analysis completes, the worker chains a `voc` job and then a `strategy` job; the strategy job turns every analysis into a four-part GTM strategy (positioning + messaging, ICP + segments, channels + content, pricing/offer + 30/60/90 plan), each recommendation citing numbered facts, served by API and an HTML/PDF report, with a progress endpoint for the whole chain.

**Architecture:** `worker.chain` queues the next kind after a COMPLETED finish (`NEXT = {"analysis": "voc", "voc": "strategy"}`). `gtm_crawler/progress.py` computes each step's state from the latest job per kind. `gtm_crawler/strategy_facts.py` (pure) flattens the business profile, the analysis and the VoC view into numbered facts `[f1]…` plus code-derived signals. `gtm_crawler/strategy.py` writes each part with the local model from the facts that part needs, validates every item in code (cited, known numbers, no `ads.FORBIDDEN`), runs the job and serves the view. The strategy lives in `crawl_job.result["strategy"]`; no new table.

**Tech Stack:** Python 3.11, SQLAlchemy 2 + Alembic, PostgreSQL, FastAPI, Qwen3-8B through `extract.llm.PageReader`, Playwright (PDF).

**Spec:** `docs/superpowers/specs/2026-11-27-voc-strategy-design.md` (Project 2), corrected by `docs/superpowers/handoffs/2026-11-28-strategy-engine.md` ("Corrections to the spec").

## Global Constraints

- Python: `PY=/c/Users/rajde/Desktop/coireigtm/gtm-crawler/.venv/Scripts/python.exe`, run from `.claude/worktrees/strategy-engine/gtm-crawler` with `PYTHONPATH=.`.
- Test DB: `GTM_TEST_DATABASE_URL=postgresql+psycopg://gtm:gtm@127.0.0.1:5432/gtm_crawler_test_strategy` (created). One pytest at a time; never a single file while the full suite runs.
- Migration is **`0033_strategy.py`**, revises `0032`.
- Job statuses are lowercase in the DB and in view dicts (`completed`, `failed`).
- JSONB loses key order: every ranked thing in the stored strategy is a list.
- Writing pattern (user, not up for choice): code numbers the facts; the model writes each part citing fact ids; code drops any item that cites no valid fact, writes a number absent from its cited facts, or matches `market.ads.FORBIDDEN`; every recommendation is `status: "inferred"`; a part with thin inputs is `unavailable` with its reason.
- KPIs: metric name + how to measure + baseline only when a cited fact holds it. **No numeric targets.**
- Imported reviews stay private: the strategy reads `voc.voice_view(engine, org)` only (it already scopes imports).
- Prompt version `strategy-1`; cache model name `"strategy"` in `llm_page_result`.
- Code with backslashes or non-ASCII goes in with Edit/Write, never bash heredoc + python replace.
- Commits: conventional, **no Co-Authored-By or Claude/Anthropic mention**. No push/PR without the user's OK.
- Each commit: `ruff check` + `ruff format --check` + `mypy` on changed files.

## Review Focus

1. The model cites a fact id that exists but was not given to that part (or invents `f999`). The item is dropped and counted. Test: `test_validate_drops_items_citing_facts_the_part_did_not_get` (Task 5).
2. The user queues a job (e.g. a manual VoC) while an analysis finishes: `jobs.create` returns that job (`created` false or another kind). Nothing is queued twice; progress shows the skipped step `not_started` with its `next_action`. Tests: `test_chain_does_not_queue_over_an_active_job`, `test_progress_stale_voc_is_not_started` (Tasks 1, 2).
3. You price in ₹/month, a rival in €/year, another "Free". Only same-terms prices (`market.analyze.price_key`) and free plans are compared; the rest is listed as not comparable; never "cheaper than all rivals". Test: `test_price_signal_compares_only_same_terms` (Task 4).
4. The customer type comes from the model, not the user (Tartine tagged b2b). The strategy says which type it assumed and lists `customer_type` in `unconfirmed`; items citing an unconfirmed fact are labelled in the report. Tests: `test_gather_assumed_customer_type_unconfirmed`, `test_render_labels_unconfirmed_and_inferred` (Tasks 3, 7).
5. Company A's rival is company B's rival too, and B imported reviews of it. A's strategy facts never contain B's imported text. Test: `test_strategy_facts_never_hold_another_companys_imports` (Task 6).

---

### Task 1: Job kind `strategy`, kept result, the chain

**Files:**
- Create: `gtm_crawler/db/migrations/versions/0033_strategy.py`
- Modify: `gtm_crawler/db/models.py:57` (`JOB_KINDS` + `"strategy"`), `gtm_crawler/pipeline.py:126` (`keep` + `"strategy"`), `gtm_crawler/worker.py` (`NEXT`, `chain`, call in `_process_job`)
- Test: `tests/test_strategy.py`

**Interfaces:**
- Produces: `worker.NEXT: dict[str, str] = {"analysis": "voc", "voc": "strategy"}`.
- Produces: `worker.chain(jobs: JobStore, settings: Settings, job: Any) -> Any | None` — the queued job, or None. Calls `jobs.create(job.root_url, settings.urls, kind=NEXT[job.kind], actor="chain")`. When `created` is false or the returned kind differs: `log.info("chain.skipped", extra={job_id, next, active_job_id})`, return None. `DBAPIError`, `InvalidUrl`, `QueueFull`: `log.warning("chain.failed", …)`, return None (a finished job is never failed by its chain).
- `_process_job`: `done = await finish(...)`; `if done == JobState.COMPLETED: await asyncio.to_thread(chain, jobs, settings, job)`; return `done`.
- Migration 0033: drop/recreate `ck_crawl_job_kind` with `'strategy'`, copying `0031_voice.py`'s pattern and its NOT VALID downgrade. No table.

- [ ] **Step 1: Write the failing tests**

```python
def test_job_result_keeps_the_strategy() -> None:
    assert job_result({"strategy": {"parts": {}}, "competitors": []})["strategy"] == {"parts": {}}

@pytest.mark.db
def test_chain_queues_voc_after_analysis_and_strategy_after_voc(engine: Engine) -> None:
    # a completed 'analysis' job row -> chain() returns a queued job of kind 'voc';
    # finish that one -> chain() gives 'strategy'; chain() of a 'strategy' or 'crawl' job is None

@pytest.mark.db
def test_chain_does_not_queue_over_an_active_job(engine: Engine) -> None:
    # an active 'voc' job exists for the org: chain(analysis job) is None and the
    # org still has exactly one active job

@pytest.mark.db
def test_failed_or_cancelled_job_does_not_chain(engine, tmp_path, monkeypatch) -> None:
    # monkeypatch pipeline.run_job to return job_status 'failed' for an analysis job;
    # run_worker(once=True): no 'voc' job exists afterwards
```

- [ ] **Step 2: Run and see them fail.** `PYTHONPATH=. $PY -m pytest tests/test_strategy.py -q`. Expected: ImportError `chain` / KeyError `strategy`.
- [ ] **Step 3: Implement** the migration, `JOB_KINDS`, `keep`, `NEXT` and `chain` as in Interfaces.
- [ ] **Step 4: Run and see them pass.** Same command. Expected: 4 passed.
- [ ] **Step 5: Run the neighbours** `tests/test_analysis.py`, then `tests/test_voc.py`, then `tests/test_worker.py`, one at a time. A test that now meets the chained `voc` job asserts that job's kind instead of assuming none (no behaviour change for it).
- [ ] **Step 6: Commit** `feat(strategy): strategy job kind; analysis chains voc, voc chains strategy`.

---

### Task 2: Progress across the chain

**Files:**
- Create: `gtm_crawler/progress.py`
- Modify: `gtm_crawler/api.py` (`GET /v1/companies/{company_id}/progress`, tag Onboarding, after `get_voice`)
- Test: `tests/test_strategy.py`

**Interfaces:**
- Produces: `STEPS = ("crawl", "confirm_profile", "discovery", "approve_competitors", "analysis", "voc", "strategy")`; states `done | running | waiting_user | failed | not_started`.
- Produces: `steps_of(latest: dict[str, tuple[int, str] | None], approved: int) -> list[dict[str, Any]]` — pure. `latest` maps `crawl` (latest of kinds crawl/refresh), `discovery`, `analysis`, `voc`, `strategy` to (job id, lowercase status). Each step `{"step", "state", "job_id"}`. Rules:
  - job steps: `completed`→done; `failed`/`cancelled`→failed; `paused`→waiting_user; other active statuses→running; no job→not_started.
  - `confirm_profile`: crawl done and no discovery job newer than it → waiting_user; a newer discovery → done; else not_started.
  - `approve_competitors`: discovery done and (no analysis newer, or `approved == 0`) → waiting_user; a newer analysis → done; else not_started.
  - stale: `voc` whose job id is below the analysis's, `strategy` below the voc's (or the analysis's when no voc) → not_started, once that upstream is done.
- Produces: `next_action(steps: list[dict[str, Any]]) -> str | None` — text for the first step not done; None when all done. Exact texts: crawl not_started `"enter the company's URL (POST /v1/crawls)"`; confirm_profile `"confirm the business profile, then start discovery (POST /v1/companies/{id}/competitors/discover)"`; approve_competitors `"approve competitors, then start the analysis (POST /v1/companies/{id}/competitors/analyse)"`; voc not_started/failed `"start VoC (POST /v1/companies/{id}/voice)"`; strategy not_started/failed `"regenerate strategy (POST /v1/companies/{id}/strategy)"`; any running `"wait: {step} is running"`; any waiting_user job step (paused) `"resume {step} (POST /v1/crawls/{job_id}/resume)"`; crawl/discovery/analysis failed `"{step} failed: start it again"`. `{id}` is filled by `progress()`.
- Produces: `progress(engine: Engine, organization_id: int) -> dict[str, Any]` → `{"company_id", "steps", "next_action"}`; one query for the latest job per kind, plus `analysis.approved_count`.

- [ ] **Step 1: Write the failing tests**

```python
def test_progress_gates_wait_for_the_user() -> None:
    s = steps_of({"crawl": (1, "completed"), "discovery": None, "analysis": None,
                  "voc": None, "strategy": None}, approved=0)
    assert [x["state"] for x in s][:3] == ["done", "waiting_user", "not_started"]
    s = steps_of({"crawl": (1, "completed"), "discovery": (2, "completed"),
                  "analysis": None, "voc": None, "strategy": None}, approved=2)
    assert state(s, "approve_competitors") == "waiting_user"
    assert "approve competitors" in next_action(s)

def test_progress_running_failed_and_done() -> None:
    # analysis (3, 'running') -> 'running', next_action 'wait: analysis is running';
    # voc (4, 'failed') -> 'failed', next_action starts with 'start VoC';
    # everything completed in order -> all 'done', next_action None

def test_progress_stale_voc_is_not_started() -> None:
    s = steps_of({"crawl": (1, "completed"), "discovery": (2, "completed"),
                  "analysis": (5, "completed"), "voc": (4, "completed"),
                  "strategy": (6, "completed")}, approved=1)
    assert state(s, "voc") == "not_started" and next_action(s).startswith("start VoC")

@pytest.mark.db
def test_progress_api(engine: Engine, tmp_path: Path) -> None:
    api, company = crawled(engine, settings_for(tmp_path), "progress-acme")
    body = api.get(f"/v1/companies/{company}/progress").json()
    assert state(body["steps"], "confirm_profile") == "waiting_user"
    assert f"/v1/companies/{company}/competitors/discover" in body["next_action"]
    assert api.get("/v1/companies/999999/progress").status_code == 404
```

- [ ] **Step 2: Run and see them fail.** Expected: ImportError `gtm_crawler.progress`.
- [ ] **Step 3: Implement** `steps_of`, `next_action`, `progress` and the route (`company(company_id)` first, as the other routes).
- [ ] **Step 4: Run and see them pass.** Expected: 4 more passed.
- [ ] **Step 5: Commit** `feat(strategy): GET /v1/companies/{id}/progress from the latest job per kind`.

---

### Task 3: Facts from the profile, the packs and the voice

**Files:**
- Create: `gtm_crawler/strategy_facts.py`
- Test: `tests/test_strategy.py`

**Interfaces:**
- Produces: `PARTS = ("positioning", "icp", "channels", "plan")`.
- Produces: a fact is a dict `{"id": "f7" (set by number), "party": "you" | domain, "name": str, "parts": list[str], "label": str, "text": str, "citations": list[cite], "status": "found" | "inferred" | "derived", "confirmed": bool | None, "from": list[str]}`. `text` is `f"{name} · {label}: {flattened value}"`, the value flattened with `discovery.texts` joined by `"; "`, cut to `MAX_TEXT = 220`.
- Produces: `profile_facts(bip: dict[str, Any]) -> list[Fact]` — one fact per BIP field (`sections[*].fields`, plus `products_services` items as one "offerings" fact) whose value is not None and whose `status` is not `"Not found"`. `confirmed` = `verified_by == "user"`; citations = the field's `sources` (url, quote), or `cite(f"profile://{key}", "your answer")` for a user value without sources. Field → parts (all others skipped):
  - every part: `company_name, market_domain, customer_type, geography_served, company_description, offerings`
  - positioning: `product_positioning, tagline, positioning_statement, key_messages, selling_points, differentiators, customer_proof, case_study, customer, customer_count`
  - icp: `target_segments, business_types, company_sizes, buyer_roles, target_industries, main_use_case, icp_hypotheses, valuable_customers, priority_markets`
  - channels: `social_profiles, marketing_channels, best_channels, marketing_challenges`
  - plan: `sales_motion, revenue_model, pricing_summary, price, plan_name, primary_objective, products_to_promote, monthly_marketing_budget, monthly_leads, lead_conversion_rate, average_order_value, customer_capacity`
- Produces: `pack_facts(party: str, name: str, pack: dict[str, Any], own: bool = False) -> list[Fact]` — facts of status found/inferred only (`confirmed` None). `own=True` (the company's `you_pack`) takes only the site facets the BIP lacks: `channels.*, content.*, funnel.*, trust.*`. Facet → parts:
  - positioning: `positioning.tagline, positioning.value_proposition, positioning.key_messages, positioning.differentiators, positioning.proof, trust.testimonials, trust.awards, trust.certifications`
  - icp: `business.customer_type, business.target_market, business.company_sizes, business.buyer_roles, business.industries, positioning.for_whom, marketing.segments`
  - channels: `channels.platforms, marketing.channels, marketing.themes, content.published_90d, content.topics, ads.ads`
  - plan: `pricing.price_range, pricing.plans, pricing.pricing_models, pricing.offers, funnel.free_trial, funnel.demo, business.sales_motion`
- Produces: `voice_facts(voice: dict[str, Any]) -> list[Fact]` — per party in `voice["parties"]` with `aspects.status == "found"`: its top `VOICE_TOP = 3` aspects by `pain + praise` (never dict order), text `"{name} customers · {aspect}: {pain} pains, {praise} praise of {opinions} opinions"` + `" (thin)"` when thin; citations = the aspect's quotes; parts `["icp", "positioning"]`. A party whose aspects are unavailable gives nothing. (Default for the open item below.)
- Produces: `social_facts(you_social: dict[str, Any] | None) -> list[Fact]` — the company's connected accounts (`analysis_view["you_social"]`): per platform in `private.value`, `"your {platform}: {followers} followers, {posts} posts read"` + its metric medians; parts `["channels", "plan"]` (KPI baselines); citations `private.citations`. Private: only ever in this company's own strategy. Unavailable `private` → [].
- Produces: `number(facts: list[Fact], start: int = 1) -> list[Fact]` — assigns `f{n}` in list order.
- Produces: `gather(bip, you: dict, rivals: list[dict], analysis: dict, voice: dict | None) -> dict[str, Any]` — pure. `rivals` items are `analysis_view`'s rivals (`domain`, `name`, `pack`). Order: profile, own pack, own social (`analysis["you_social"]`), voice, rivals in given order, then signals (Task 4). Returns `{"facts": [...], "assumed": {"customer_type": str | None, "confirmed": bool, "fact": id | None}, "unconfirmed": list[str]}`; `unconfirmed` = `discovery.KEY_FIELDS` + `"customer_type"` whose field is not user-verified, in that order.
- Produces: `for_part(facts: list[Fact], part: str) -> list[Fact]` — facts whose `parts` has `part`, the company's first, then signals, then rivals; at most `MAX_FACTS = 60`.

- [ ] **Step 1: Write the failing tests**

```python
def test_profile_facts_cite_sources_and_answers() -> None:
    # bip with tagline (sources [g2 url], verified_by None), primary_objective (edited
    # by user, no sources), legal_name (not in the map), price status "Not found"
    f = {x["label"]: x for x in profile_facts(BIP)}
    assert f["Tagline"]["confirmed"] is False and f["Tagline"]["citations"][0]["url"] == URL
    assert f["Primary business objective"]["citations"] == [cite("profile://primary_objective", "your answer")]
    assert "Legal name" not in f and "Published prices" not in f

def test_pack_facts_skip_unavailable_and_own_takes_site_facets_only() -> None: ...

def test_voice_facts_rank_by_mentions_not_key_order() -> None:
    # aspects {"support": 1 pain, "price and value": 5 pains 2 praise, ...} in that key order
    assert [x["label"] for x in voice_facts(V)][0].endswith("price and value")

def test_social_facts_give_kpi_baselines() -> None:
    s = social_facts({"private": fact({"Instagram": {"followers": 1200, "posts": 25,
                                                     "metrics": {}}}, [cite(U, "post")])})
    assert "1200 followers" in s[0]["text"] and s[0]["parts"] == ["channels", "plan"]
    assert social_facts({"private": unavailable("no social account connected")}) == []

def test_number_and_for_part() -> None:
    facts = number([...])
    assert [x["id"] for x in facts] == ["f1", "f2", "f3"]
    assert for_part(facts, "plan")[0]["party"] == "you" and len(for_part(many, "icp")) == MAX_FACTS

def test_gather_assumed_customer_type_unconfirmed() -> None:
    out = gather(BIP_B2B_MODEL, {}, [], {}, None)
    assert out["assumed"] == {"customer_type": "b2b", "confirmed": False, "fact": "f3"}
    assert "customer_type" in out["unconfirmed"]
```

- [ ] **Step 2: Run and see them fail.** Expected: ImportError `gtm_crawler.strategy_facts`.
- [ ] **Step 3: Implement** as in Interfaces (`gather` without signals yet; Task 4 adds them).
- [ ] **Step 4: Run and see them pass.**
- [ ] **Step 5: Commit** `feat(strategy): numbered facts from profile, packs and customer voice`.

---

### Task 4: Derived signals

**Files:**
- Modify: `gtm_crawler/strategy_facts.py`
- Test: `tests/test_strategy.py`

**Interfaces:** each signal is a fact with `status "derived"`, `party "you"`, `from` = the fact ids it rests on, citations = theirs (deduped, at most 6). `gather` appends them after the numbered base facts and numbers them on.
- `theme_signals(themes: dict | None, positioning_map: dict | None, names: dict[str, str]) -> list[Fact]` — from `themes["your_differentiators"]` ("only you claim: …", positioning), `themes["overlaps"]` ("crowded: … claimed by you and N rivals", positioning), `themes["rival_differentiators"]` ("only {rival} claims: …", positioning), `positioning_map["open_angles"]` (status `inferred`, "open angle: …", positioning). Citations from `themes["themes"][*]["claimed_by"]` (url, quote) and the angle's citations. `themes` with status other than `"ready"` → [].
- `price_signal(facts: list[Fact]) -> Fact | None` — entry price per party from its plan-part price facts (`Published prices`, `Pricing`, `price range`). Reuse `market.pricing.prices(text)`, keep `MetricKind.PRICE_POINT` subscriptions, entry = the lowest; a text with no amount that says "free" is a free entry (comparable to anyone). Compare the company's entry with each rival whose entry has the same `market.analyze.price_key`, or a free one. Text: `"your entry price {yours} vs {name} {theirs} (lower|same|higher); not comparable: {names} (other currency, period or basis)"`. No entry for you, or no comparable rival → a fact whose text says `"price position unavailable: …"` with the reason (still citable as the reason the plan avoids price claims). None when no price fact at all.
- `channel_signal(facts: list[Fact], share_of_search: dict | None) -> list[Fact]` — per channel named in any `channels.platforms` / `marketing.channels` fact: `"{channel}: {k} of {n} rivals active ({name} {items_90d} posts/90 days, …); you: {active|linked, no posts read|not linked}"`, from `marketing.channels` values (`items_90d`). Plus one fact from `share_of_search` when its status is found. Parts `["channels"]`.
- `voice_signals(voice: dict | None) -> list[Fact]` — one fact per `openings` / `risks` entry: `"opening: {aspect} — {why}"` / `"risk: {aspect} — {why}"`, parts `["positioning", "icp"]`, `from` = the matching `voice_facts` ids.
- `segment_signal(facts: list[Fact]) -> Fact | None` — groups the icp facts: `"you name: …; rivals name: {name}: …; …"`. No fuzzy matching (a grouping, not a judgement). None with no rival icp fact.

- [ ] **Step 1: Write the failing tests**

```python
def test_theme_signals_differentiators_crowded_open() -> None: ...
def test_price_signal_compares_only_same_terms() -> None:
    # you "₹585/mo/seat"; Pipedrive "Free"; Brevo "€9/month"; Monday "₹900/mo/seat"
    s = price_signal(number([...]))["text"]
    assert "Pipedrive" in s and "higher" in s and "Monday" in s and "lower" in s
    assert "not comparable: Brevo" in s
def test_price_signal_unavailable_without_your_price() -> None: ...
def test_channel_signal_counts_active_rivals() -> None: ...
def test_voice_signals_from_openings_and_risks() -> None: ...
def test_segment_signal_groups_without_matching() -> None: ...
```

- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement**; wire into `gather`.
- [ ] **Step 4: Run and see them pass.**
- [ ] **Step 5: Commit** `feat(strategy): theme, price, channel, voice and segment signals`.

---

### Task 5: Writing a part, and the validator

**Files:**
- Create: `gtm_crawler/strategy.py`
- Test: `tests/test_strategy.py`

**Interfaces:**
- Produces: `PROMPT_VERSION = "strategy-1"`; `SCHEMA: dict[str, dict[str, tuple[str, ...]]]` — per part, its lists and each item's required string fields besides `text` and `facts`:
  - positioning: `statement: ()` (one item), `versus: ("rival",)`, `messages: ("segment",)`, `proof: ()`
  - icp: `segments: ("segment",)` (ranked), `personas: ("role",)`, `lead_pains: ("aspect",)`
  - channels: `channels: ("channel", "cadence")` (ranked), `content: ("channel", "theme")`, `rivals_there: ("channel",)`
  - plan: `offer: ()`, `days_30 / days_60 / days_90: ("kpi", "measure", "serves")`, optional `baseline`
- Produces: `numbers(text: str) -> set[str]` — `(?<![A-Za-z])\d[\d,]*(?:\.\d+)?`, commas removed ("G2" is not a number; "121,000" → "121000").
- Produces: `validate(part: str, answer: Any, allowed: dict[str, Fact]) -> tuple[dict[str, list[dict]], int]` — (kept lists, dropped count). An item is kept only if: a dict; `text` and every required field non-empty strings; `facts` a non-empty list of ids all in `allowed`; every number in its strings is in the union of its cited facts' `numbers(text)`; `ads.FORBIDDEN` matches none of its strings. Kept items get `status: "inferred"`, keep at most 5 per list; `statement` at most 1.
- Produces: `thin(part: str, facts: list[Fact], voice: dict | None) -> str | None` — the reason a part cannot be written:
  - positioning: no positioning fact of yours, or none of any rival → `"no positioning read for you or for any competitor"`
  - icp: no icp fact of yours → `"no target customer known: confirm the profile's target market"`
  - channels: no channels fact → `"no channel of yours or any competitor's was found"`
  - plan: no plan fact → `"no pricing or sales motion found for you or any competitor"`
- Produces: `write_part(reader: PageReader | None, engine: Engine, part: str, facts: list[Fact], earlier: dict[str, Any], settings: LlmSettings) -> dict[str, Any]` → `{"status": "inferred" | "unavailable", "note": str | None, "dropped": int, **lists}`. `reader` None → unavailable `analysis.NO_MODEL`. Prompt user text = the part's `for_part` lines `[f7] {text}` + `" (unconfirmed)"` when `confirmed is False`; for `plan`, also the kept items of parts 1–3 as `"{part}.{list}: {text} [cites f…]"`, and `allowed` grows by the facts they cite. One retry on unusable JSON; `<think>` stripped (`voc._THINK`, `profile._json`). Answer cached in `llm_page_result` keyed `sha256(system + user)`, model `"strategy"`, version `PROMPT_VERSION` (pattern: `voc._cached` / `voc._store`). `LlmError` → unavailable `"the model was unavailable"`. All items dropped → unavailable `"every suggestion was dropped: none was backed by a fact"`.
- System prompts: one per part, built from one shared rule block (exact copy):

```text
Use ONLY the numbered facts. Every item gives the ids of the facts it rests on in "facts".
Write no number that is not in a fact you cite. Never speak of ad spend, budgets, reach,
impressions, conversions or performance. Name competitors by name. Nothing generic:
every item must be about this company and these competitors. Answer with JSON only.
```

  plus the part's JSON shape from `SCHEMA`, and for `plan`: `"A KPI is a metric name and how to measure it; give a baseline only when a cited fact states it; never give a target."`

- [ ] **Step 1: Write the failing tests**

```python
def test_numbers_ignore_names_and_join_thousands() -> None:
    assert numbers("G2 says ₹121,000/mo for 3 seats") == {"121000", "3"}

def test_validate_drops_uncited_forbidden_and_unknown_numbers() -> None:
    allowed = {f["id"]: f for f in number([fact_with("Brevo · price: €9/month")])}
    kept, dropped = validate("plan", {"offer": [
        {"text": "Match Brevo's 9 euro entry", "facts": ["f1"]},       # kept
        {"text": "Start at 5 euro", "facts": ["f1"]},                  # unknown number
        {"text": "Lift conversions", "facts": ["f1"]},                 # forbidden
        {"text": "Offer a trial", "facts": []},                        # uncited
    ]}, allowed)
    assert [i["text"] for i in kept["offer"]] == ["Match Brevo's 9 euro entry"]
    assert dropped == 3 and kept["offer"][0]["status"] == "inferred"

def test_validate_drops_items_citing_facts_the_part_did_not_get() -> None: ...
def test_validate_kpi_needs_measure_and_no_invented_baseline() -> None: ...
def test_thin_parts_are_unavailable_with_reason() -> None: ...

@pytest.mark.db
def test_write_part_retries_once_caches_and_feeds_plan_the_earlier_parts(engine) -> None:
    # FakeModel answers "not json" then a valid answer: 2 requests; second call of
    # write_part with the same facts makes 0 requests; the plan prompt holds
    # "positioning.messages:" and an item citing a fact only part 1 had is kept
```

- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run and see them pass.**
- [ ] **Step 5: Commit** `feat(strategy): four parts written from cited facts, validated in code`.

---

### Task 6: The strategy job, view and routes

**Files:**
- Modify: `gtm_crawler/strategy.py`, `gtm_crawler/pipeline.py` (dispatch `kind == "strategy"` after `voc`), `gtm_crawler/api.py` (`POST` / `GET /v1/companies/{company_id}/strategy`, tag Onboarding)
- Test: `tests/test_strategy.py`

**Interfaces:**
- Produces: `load_inputs(engine: Engine, settings: Settings, organization_id: int) -> dict[str, Any]` — `build_business_profile`, `analysis.you_pack`, `analysis_view`, `voc.voice_view`: `{"bip", "you", "analysis", "rivals", "voice"}`; `voice` None when `voiced_by_job` is None.
- Produces: `run_strategy(engine, settings, job, owner, stage, stop=None, transport=None, search_transport=None) -> dict[str, Any]` — stages `inputs → facts → positioning → icp → channels → plan → done`; `out` carries `job_id, organization_id, status, job_status, stats, competitors` like `voc.run_voice`; a set `stop` before a part → `job_status` paused (written parts are cached for the resume); ends with `stage("done")` and `JobStore(engine).set_stage(job.id, owner, JobState.FINALIZING)`. `out["strategy"] = {"assumed", "unconfirmed", "inputs": {"analysed_by_job", "voiced_by_job", "voice_note"}, "facts", "parts": {part: write_part(...)}}`; `voice_note` = `"no completed voice-of-customer job: buyer pains are not used"` when voice is None.
- Produces: `strategy_view(engine: Engine, organization_id: int) -> dict[str, Any]` — `{"company_id", "job", "strategy_by_job", **result}` like `voice_view` (`_latest(engine, org, "strategy")`).
- `POST …/strategy`: 202 `view(refresh(company_id, "strategy").id)`; 409 `"run the competitor analysis first"` when `analysis_view(...)["analysed_by_job"]` is None. `GET …/strategy`: `jsonable_encoder(strategy_view(...))`; docstring names the four parts, `facts`, `status inferred`, `unavailable`, `unconfirmed`, `assumed`.

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.db
def test_strategy_api_needs_a_completed_analysis(engine, tmp_path) -> None:
    api, company = crawled(engine, settings_for(tmp_path), "strategy-none")
    assert api.post(f"/v1/companies/{company}/strategy").status_code == 409
    assert api.get(f"/v1/companies/{company}/strategy").json()["job"] is None

@pytest.mark.db
def test_analysis_chains_voc_then_strategy_end_to_end(engine, tmp_path, monkeypatch) -> None:
    # ana.discovered → POST analyse → ana.run → the org's next job is kind 'voc';
    # run it (voc_search, voc_model) → next is 'strategy'; run it with a model that
    # answers each part citing the first fact id it was shown →
    # GET /strategy: strategy_by_job set, 4 parts, every kept item has status
    # 'inferred' and facts ⊆ ids in body['facts']; progress: every step 'done'

@pytest.mark.db
def test_strategy_without_voc_says_so(engine, tmp_path, monkeypatch) -> None:
    # manual POST /strategy after the chained voc job is cancelled:
    # inputs.voice_note is set and no fact has 'customers ·' in its text

@pytest.mark.db
def test_strategy_facts_never_hold_another_companys_imports(engine, tmp_path, monkeypatch) -> None:
    # import a review of globex.example for another organization (voice.store_items with
    # organization_id=other); company's strategy facts have no fact with that text

@pytest.mark.db
def test_a_stop_before_a_part_pauses_the_strategy(engine, tmp_path, monkeypatch) -> None: ...
```

- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement** `load_inputs`, `run_strategy`, `strategy_view`, the dispatch and the routes.
- [ ] **Step 4: Run and see them pass**, then `tests/test_voc.py` and `tests/test_analysis.py` once each.
- [ ] **Step 5: Commit** `feat(strategy): strategy job, GET/POST /v1/companies/{id}/strategy`.

---

### Task 7: The strategy report (HTML → PDF)

**Files:**
- Create: `scripts/strategy_report.py`
- Test: `tests/test_strategy_report.py` (loads the script like `tests/test_competitor_analysis_report.py`)

**Interfaces:**
- Consumes: the `GET …/strategy` body.
- Produces: `render(body: dict[str, Any], name: str | None = None) -> str` and `main()` (`strategy_report.py IN.json OUT.html [OUT.pdf]`, Playwright PDF as `competitor_analysis_report.main`). Copy `esc()`. Layout: title + "Assumed: {customer type} (unconfirmed)" + the `unconfirmed` list + `inputs.voice_note`; one section per part in `PARTS` order (heading, then each list as rows; an unavailable part shows its `note`; `dropped > 0` shows `"{n} suggestions dropped: not backed by a fact"`); every item has an `inferred` chip, an `unconfirmed` chip when it cites a fact with `confirmed is False`, and footnote links `<a href="#f7">[7]</a>`; KPI rows show kpi, measure, baseline (or "no baseline known"), serves; a closing "Facts" list `<li id="f7">` with each citation as a link. No battlecards.

- [ ] **Step 1: Write the failing tests**

```python
def test_render_has_four_parts_and_facts_footnotes() -> None: ...
def test_render_labels_unconfirmed_and_inferred() -> None: ...
def test_render_unavailable_part_shows_reason_and_dropped_count() -> None: ...
def test_render_without_a_strategy() -> None:
    assert "No strategy yet" in report.render({"job": None, "strategy_by_job": None})
```

- [ ] **Step 2: Run and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run and see them pass.**
- [ ] **Step 5: Commit** `feat(strategy): HTML/PDF strategy report with cited footnotes`.

---

### Task 8: Verify, review, live eval

- [ ] **Step 1: Full suite, alone.** `PYTHONPATH=. $PY -m pytest -q > $SCRATCH/suite.txt 2>&1`, read the tail. Expected: 1706 + new passed, 9 skipped, 0 failed. Ruff + mypy on all changed files.
- [ ] **Step 2: One code-review subagent** (opus, fresh) on `git diff feat/voice-of-customer...HEAD`, with this plan, the spec and the Review Focus list. Fix findings test-first; one commit per fix group.
- [ ] **Step 3: Live eval (ask the user before starting Ollama).** Harness `strategy_eval.py` in the scratchpad (cwd main `gtm-crawler`, `PYTHONPATH` = this worktree's `gtm-crawler`, run as a script, `.env` read into `os.environ`): DB `gtm_crawler_discovery_e2e`, `alembic upgrade head` (0033), then per company 910, 562, 690, 555, 879: `POST …/strategy`, `run_worker(once=True)` until final, `GET …/strategy` → `reports/strategy-eval-2026-11-28/{domain}.json`, then `scripts/strategy_report.py` → `.html` + `.pdf`. Never alongside the suite.
- [ ] **Step 4: Read each PDF against the anti-goals:** every line cited, nothing generic, no forbidden ad claims, unconfirmed facts labelled, customer type assumption shown, no invented numbers or targets. Each bug found: RED test, fix, commit. Write findings to `reports/strategy-eval-2026-11-28/README.md`.
- [ ] **Step 5: Ask the user** about push/PR (this branch is stacked on unpushed `feat/voice-of-customer` → `feat/social-intel`).

## Open item for the user (default chosen, plan runs with it)

VoC `openings`/`risks` are empty for big B2B parties (HubSpot: none in both runs; `voc.OPEN_SHARE` 0.2 over ~12 aspects). **Default in this plan:** no VoC change; the strategy reads each party's top aspects by mentions (`voice_facts`, Task 3) besides `openings`/`risks` (`voice_signals`, Task 4), so pains reach parts 1–2 even when no opening fires. Alternative: recalibrate VoC (relative to rivals, or a lower share with a minimum count) as a separate VoC change with tests.
