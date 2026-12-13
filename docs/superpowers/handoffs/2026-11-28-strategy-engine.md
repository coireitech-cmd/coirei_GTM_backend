# Handoff: Project 2, the GTM strategy engine

Written 2026-11-28, at the end of Project 1 (Voice of Customer). Read this first,
then the spec. Nothing here overrides the spec except the corrections listed under
"Corrections to the spec".

## What Project 2 is

A company enters its URL. The backend runs every analysis already built and gives
the company a GTM / marketing strategy, served as a JSON API and an HTML/PDF report.
The reader is **the customer**.

- **Spec (binding):** `docs/superpowers/specs/2026-11-27-voc-strategy-design.md`,
  section "Project 2: Strategy engine" and "Verification".
- **Project 1 plan (format to copy):** `docs/superpowers/plans/2026-11-27-voice-of-customer.md`.
- **Next step:** a new writing-plans pass for Project 2 from the spec, then execute
  it inline (executing-plans, TDD), one task per user "go".

## User decisions (2026-11-27, do not re-ask)

- **The chain pauses at the two existing human gates:** confirm profile → discover;
  approve competitors → analyse. After analysis the worker auto-queues `voc`, then
  `strategy`.
- **Thin chain:** no orchestrator table. `GET …/progress` is computed from the jobs.
- **The strategy has all four parts:**
  1. Positioning + messaging.
  2. ICP + segments.
  3. Channels + content.
  4. Pricing/offer + a 30/60/90-day plan with KPIs.
- **The reader is the customer:** JSON API plus an HTML/PDF report.
- **Market engine is out of v1.** Buyer pains come from VoC.
- **Writing pattern (not up for choice):**
  - Code computes numbered facts.
  - The LLM writes each part, citing fact ids.
  - Code drops any item that is uncited, uses an unknown number, or uses an
    `ads.FORBIDDEN` word.
  - Every recommendation is `status: inferred`.
  - A part with thin inputs is `unavailable`, with its reason.
- **KPIs:** a metric name, how to measure it, and its baseline when a fact has one.
  **No numeric targets.**
- **A manual VoC refresh also re-chains a new strategy.**
- **`feat/gtm-brief` (`market/strategy.py`) is superseded** and not merged. Only its
  `ads.FORBIDDEN` rule carries over.
- **Imported reviews are private to the importing company** (decided 2026-11-28).
  The strategy for company A must never quote company B's imports. `voice_view` /
  `load_items` already enforce this.

## Working rules (from the user, keep them)

- **Subagents sparingly:** "use subagents cautiously as I dont want to hit the limit
  soon while maintaining fantastic code quality".
  - Build inline.
  - No explore/investigator agents.
  - **One** fresh code-review subagent (opus) on the whole branch at the end.
- **Commits and PRs:**
  - Never add a `Co-Authored-By` trailer or any Claude/Anthropic mention.
  - No push or PR without the user's OK.
- **Tests:**
  - Run one pytest at a time. Never run a single file while the full suite runs.
  - Do not run the live eval at the same time as the suite on a low-memory PC.
- **Editing:** use the Edit tool, not bash heredoc + python `str.replace`, for code
  with backslashes or non-ASCII. Heredocs have corrupted `\n` and `\b` here more
  than once.
- **Reviewer names are never stored.**

## Repository state

- **VoC branch:** `feat/voice-of-customer` in worktree
  `C:\Users\rajde\Desktop\coireigtm\.claude\worktrees\voice-of-customer`.
  - Stacked on `feat/social-intel`.
  - Commits 8f54ecd..acf1edd (+ this handoff).
  - **Unpushed. The user has not yet answered push/PR.**
- **Project 2:**
  - Branch `feat/strategy-engine` **off `feat/voice-of-customer`**.
  - Worktree `.claude/worktrees/strategy-engine`. Worktrees go inside the repo;
    no sibling folders on the Desktop.
- **Full suite at acf1edd:** 1706 passed, 9 skipped. ruff is clean except an older
  I001 in `gtm_crawler/market/pdf.py` (not ours). mypy is clean.
- **Ledger with every Project 1 ruling:**
  `.claude/worktrees/voice-of-customer/.superpowers/sdd/2026-11-27-voice-of-customer/progress.md`.

## Environment

- **Python:** `/c/Users/rajde/Desktop/coireigtm/gtm-crawler/.venv/Scripts/python.exe`
  with `PYTHONPATH=.` (run from the worktree's `gtm-crawler`).
- **Test DB:**
  - URL: `GTM_TEST_DATABASE_URL=postgresql+psycopg://gtm:gtm@127.0.0.1:5432/gtm_crawler_test_<name>`.
  - Create a fresh `gtm_crawler_test_strategy` in docker `scraper10-postgres-1`:
    `docker exec scraper10-postgres-1 psql -U gtm -d postgres -c "create database gtm_crawler_test_strategy"`.
  - Start Docker Desktop first if the DB is unreachable.
- **Full suite:** about 6 minutes. Redirect its output to a file and read the tail.
- **Ollama is started by hand:** `/c/Users/rajde/AppData/Local/Programs/Ollama/ollama serve`.
  - Check it is on the GPU: `curl localhost:11434/api/ps`, `size_vram` == `size`.
  - Model `qwen3:8b`.
  - The PC ran out of memory during the VoC eval, and Claude Code stopped both
    Ollama and the eval. Ask the user before restarting either.
- **Keys** are in the main checkout's `gtm-crawler/.env`:
  - Tavily and YouTube are set; Places is not.
  - `.env` is not auto-loaded: an eval harness must read it into `os.environ`.
  - Never print key values.
- **Live-eval DB:** `gtm_crawler_discovery_e2e`, now at migration 0032.
  - Completed analyses: HubSpot 910, Allbirds 562, Tartine 690, iTechPanda 555,
    Hypelead 879.
  - Raw store is the main checkout's `data/raw`.
  - Run the harness with cwd = main `gtm-crawler` and `PYTHONPATH` = the worktree's
    `gtm-crawler`, **as a script file**. `python -` puts cwd first and imports the
    main checkout's package.
  - The VoC harness `voc_eval.py` was in a session scratchpad and may be gone. It
    used TestClient(create_app), `POST …/voice`, `run_worker(once=True)` until
    final, then `GET` and the report script.
  - Searches are cached for 24 h (`search.cache_hours`).

## Corrections to the spec (found while building Project 1)

1. **Migration number:** the spec says `0032_strategy.py`, but 0032 is taken
   (`0032_voice_owner.py`). Use **`0033_strategy.py`**, revises 0032. Copy the kind
   check drop/recreate from `0031_voice.py`, including the NOT VALID downgrade.
2. **Job status strings are lowercase in the DB** (`completed`, `failed`). The API's
   `/v1/crawls/{id}` shows them uppercase. The view dicts (`analysis_view`,
   `voice_view`) keep them lowercase.
3. **`jobs.create` returns the company's active job, whatever its kind**
   (`uq_crawl_job_active_organization`). The chain must check `created` and the
   returned kind before assuming it queued `voc` or `strategy` (spec: log, don't
   queue).
4. **JSONB does not keep object key order.** Anything stored in `crawl_job.result`
   comes back with its shortest keys first. Never rely on dict order for ranking in
   a stored view. VoC's `aspects.value` is unordered; rank by `pain + praise`. Use
   lists where order matters (strategy items, ranked segments, channels).
5. **`pipeline.job_result` keeps a fixed key list** (`pipeline.py`, `keep = (…)`).
   Add `"strategy"` to it, or the result is silently dropped. A mutation test caught
   this for `voice`.
6. **The worker's failure text is now kind-aware**: `worker.failure_text(kind, out)`
   gives "strategy failed: …". No change needed.

## What Project 2 consumes (verified names)

- **Dispatch:**
  - `pipeline._run_job` dispatches by `job.kind` (analysis, then `voc`; add
    `strategy` the same way).
  - `out` must carry `job_id`, `organization_id`, `status`, `job_status`, `stats`
    and `competitors`, like `voc.run_voice`.
  - End with `stage("done")` and `JobStore(engine).set_stage(job.id, owner, JobState.FINALIZING)`.
- **Chain point:** `worker._process_job`, after `finish(status, job_result(out), error)`,
  on a COMPLETED status. `NEXT = {"analysis": "voc", "voc": "strategy"}`. Then call
  `jobs.create(job.root_url, settings.urls, kind=…)`.
- **Business profile:**
  - `business_profile.assemble(organization_id, dossier, profile, answers, job,
    identities=…)` (`business_profile.py:366`), or `build_business_profile(engine,
    settings, organization_id)` (`:532`).
  - Each field has a status.
  - The unconfirmed list follows `discovery.py:149-204` (`KEY_FIELDS`, `unconfirmed`).
- **Competitor analysis:** `analysis.analysis_view(engine, org)` gives:
  - `grid`;
  - `pricing_table`, `messaging_table`, `funnel_table`, `marketing_table`;
  - `themes` (with `overlaps`, `your_differentiators`, `rival_differentiators`);
  - `positioning_map`, `share_of_search`;
  - `you_social` (its `private` part is for "you" only);
  - `rivals`.
  - `rival_view(engine, org, domain)` returns a rival's whole pack.
  - `analysis.you_pack(engine, settings, org)` returns the company's own pack.
  - `analysis._latest(engine, org, kind)` returns (latest job of a kind, latest
    completed one), and works for any kind.
- **Voice of customer:** `voc.voice_view(engine, org)` gives `{company_id, job,
  voiced_by_job, parties, names, voice_table, openings, risks, aspects}`.
  - Per party: `items`, `tagged`, `opinions`, `thin`, `sources`, `from`, `to`,
    `notes`, and `aspects` (a `pack.fact` or `unavailable`).
  - Each aspect has `pain`, `praise`, `pain_share`, `praise_share`, and `quotes`
    (`quote`, `polarity`, `url`).
  - Openings and risks are `{aspect, rivals, why}`.
- **Own social:** `own_social.own_social(engine, settings, org, now, transport)`
  (async, `own_social.py:345`), for connected accounts only.
- **Ads:** each rival pack's `ads` facet (`analysis.ads_fact`). `market.ads.FORBIDDEN`
  is the forbidden-claims regex.
- **Model calls:**
  - `extract.llm.PageReader(replace(settings.llm, timeout=settings.llm.profile_timeout))`,
    then `reader.complete(system, user, max_tokens, …)`, then `reader.close()`.
  - Strip `<think>…</think>`.
  - Retry unusable JSON once (`voc._ask` is the pattern).
  - Cache answers in `llm_page_result` keyed by input hash + prompt version (`voc._cached` / `_store`).
- **Facts shape:** `pack.fact(value, citations, note=)`, `pack.unavailable(note)`,
  `pack.cite(url, quote)`.
- **Report:** copy `scripts/competitor_analysis_report.py`: `esc()`, the `render()`
  structure, and Playwright PDF in `main()`.

## Known weak spots Project 2 must handle

- **VoC openings and risks are often empty for big B2B companies.** With about 100
  opinions over 12 aspects, few aspects reach `voc.OPEN_SHARE` (0.2). HubSpot had
  none in both eval runs. Either calibrate (relative to rivals, or a lower share
  with a minimum count) as a VoC change with tests, or let strategy read the raw
  `parties[*].aspects` shares instead of only `openings` and `risks`. Raise it with
  the user when planning.
- **Customer type from the profile can be wrong.** Tartine is tagged b2b by qwen3 8B,
  so it got business aspects and themes. The strategy should say which customer type
  it assumed, and mark it unconfirmed when it is.
- **Name clashes:** an ambiguous name ("Tech Panda") pulls in another entity's
  reviews. VoC filters what it can, so treat thin VoC as thin.
- **Services and local businesses have no theme or aspect list of their own**
  (an open item from marketing-intel).
- **The model is an 8B running locally.** Keep each part's input small: number only
  the facts that part needs, and expect long runs (the analysis job takes ~55 min
  per company).

## Still open on Project 1 (for the user)

- **Push / PR of `feat/voice-of-customer`:** waiting on the user's OK. Its base,
  `feat/social-intel`, is unpushed too.
- **Live eval run 2 is partial:** HubSpot is done (`reports/voc-eval-2026-11-27/`;
  run 1 is in `run1/`). Allbirds voc job 109 was left `running` when the eval was
  stopped for low memory; its lease expires and a worker resumes it. Tartine,
  iTechPanda and Hypelead are not rerun.
- **Deferred VoC minors** are listed in the ledger (`Final: minor (deferred)` lines).
  The App Store id one is already fixed by a60ff8c.

## Suggested first steps

1. Ask the user about push/PR and the eval rerun, if they haven't answered.
2. Create the worktree and branch off `feat/voice-of-customer`, plus the test DB
   `gtm_crawler_test_strategy`.
3. Read the spec's Project 2 section and this file, then write the plan with
   writing-plans. Use 0033 for the migration. Put the chain + progress first, then
   facts/signals, the four parts with the validator, routes, the report, and the
   eval. Include the Review Focus list.
4. Get the user's review of the plan, then execute it inline, one task per "go".
