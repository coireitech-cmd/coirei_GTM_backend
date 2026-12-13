# Voice of Customer + GTM Strategy Engine — design and plan

## Context

The user's onboarding diagram ends in **strategy**: URL → business profile (BIP) → competitor discovery → competitor analysis (packs, themes, marketing E, social F, ads) → voice of customer → pains/positives → **strategy**. Everything up to social is built on the stacked branch `feat/social-intel` (unpushed). The user now wants: a company enters its URL, the backend runs all the analysis, and the company gets a GTM strategy.

Two projects, in order (user's choice: build VoC first so the strategy has real buyer pains):

1. **Voice of Customer (VoC)**: pains and praise from review/forum text, for the company and each approved rival.
2. **Strategy engine**: the chain from URL to strategy, plus the strategy itself.

### Decisions made by the user (2026-11-27)
- The chain **pauses at the two existing human gates**: the user confirms the profile and starts discovery, then approves competitors and starts analysis. Everything after analysis runs on its own.
- The strategy contains **all four parts**: (1) positioning + messaging, (2) ICP + segments to go after, (3) channels + content plan, (4) pricing/offer + 30/60/90-day plan with KPIs.
- The reader is **the customer**, served by a JSON API **plus an HTML/PDF report** (like the competitor report).
- Buyer pains come from **VoC, built first**, not from the market engine (the market engine stays out of v1).
- VoC sources: **all four**. Search-provider results, direct fetch where robots.txt allows, official feeds/APIs, operator import. **Robots-blocked review sites (G2, Capterra, …) give search snippets only, never the provider's full copy.** Expect thinner B2B VoC; imports fill the gap.
- VoC scope: **the company plus its approved rivals**.
- VoC runs as **its own `voc` job** with its own routes, refreshable alone.
- Chain mechanism: a **thin chain**. No orchestrator table; the worker auto-queues `voc` after `analysis` and `strategy` after `voc`; progress is computed from jobs.

### Approaches considered
- VoC: (A) a stage inside the analysis job. Smallest, but every VoC refresh re-runs the ~55-min analysis. (B, chosen) a separate `voc` job. (Dropped) keyword-only tagging: English only, and the competitor work already moved off it.
- Chain: (1, chosen) a thin chain. (2) A `strategy_run` state-machine table with start/continue/cancel and per-step retries: a better audit trail, but more code. (Dropped) one long job: it can't pause at the human gates.
- Strategy writing: code computes the facts, the LLM writes each part citing fact ids, and code drops uncited claims. This is the same pattern as profile.py and value-prop. Not up for choice.

### Goals / non-goals / anti-goals
- Goals: every strategy line traceable to cited evidence. Works for any company type (B2B SaaS, consumer goods, local business, services), the lesson from the marketing-intel eval. Runs on the local Qwen3-8B via the existing `PageReader`.
- Non-goals (v1): the market engine (sizing/WTP), the frontend UI (Kuberan repo), battlecards (user said no), ad spend/performance claims, LLM-invented competitors or numbers.
- Anti-goals: generic advice that would fit any company ("post on LinkedIn regularly"); strategy built on unconfirmed facts without saying so; scraping that robots.txt or terms forbid; storing reviewer identities.

---

## Project 1: Voice of Customer

Branch `feat/voice-of-customer` off `feat/social-intel` (1f7c657), worktree `coireigtm/.claude/worktrees/voice-of-customer` (worktrees go inside the repo). Python: `gtm-crawler/.venv` from the main checkout, PYTHONPATH=. Test DB: dedicated `gtm_crawler_test_voc` in docker `scraper10-postgres-1`. Run one pytest at a time, never a single file while the full suite runs.

### Data
Migration `0031_voice.py`:
- `ck_crawl_job_kind` gains `'voc'`. Copy the drop/recreate pattern from `0027_discovery.py` / `0028_competitor_analysis.py`, with the downgrade's NOT VALID recreation.
- Table `voice_item`, **stored per party domain and shared across companies** (my call: a rival analysed for two companies is collected and tagged once; matches `social.import_posts`, which stores by domain): `id`, `party_domain` (a company's own domain or a rival's), `source` (registrable domain, e.g. g2.com, or `import`), `origin` (`search` | `fetch` | `feed` | `import`), `url`, `posted_at` (nullable), `rating` + `scale` (nullable), `text`, `text_hash` (unique per party_domain + text_hash: dedupe), `retrieved_at`, `import_file` (nullable). **No author or reviewer name column**: drop names at ingest. Retention (my call): extend the existing manual `gtm-crawl --prune` (`cli.py`, today raw docs only) to delete `voice_item` rows by `retrieved_at`: 90 days by default, **30 days for `places` and `youtube` origins** (their API terms limit caching). Quotes already copied into a `crawl_job.result` stay (they are the report as published).

### Collection: new module `gtm_crawler/voice.py`
For each party: the company itself (name/domain from Organization + BIP), then each approved rival (`competitors_view`, approved/added).
1. **Search-provider contents**: `"{name}" reviews`, `"{name}" complaints`, plus one forum query, restricted with `include_domains` to `reputation.REVIEW_SOURCES` + forums (reddit.com, quora.com, news.ycombinator.com; per audience add trustpilot/google maps-style sites). Use `reputation.about()` to keep only pages about this party (not vs/alternatives pages). Take snippets as `voice_item`s (`origin` `search`, marked `snippet` because they may be cut short). **User decision 2026-11-27: the robots rule holds.** `provider.contents(url)` is used only for pages robots.txt allows that refused our fetch, the same as `discovery._own_pages` (`discovery.py:1239`). A page robots.txt forbids, or that we couldn't check, gives its snippet only. Up to `voc.max_pages` pages per party. Go through the discovery search cache (`_LoggedSearch` / `llm_page_result`, model "search") so reruns spend no credits.
2. **Direct fetch, robots-allowed**: for review URLs found in step 1, fetch through the existing fetcher, which already enforces robots (RFC 9309). A disallowed URL is recorded as unavailable with its reason, never fetched around.
3. **Official feeds**: the Apple App Store customer-reviews RSS JSON when the party has an apps.apple.com link (identity/channels profiles); YouTube comments (`commentThreads`) on the party's recent uploads via the existing `[youtube]` key and marketing.py YouTube client; Google Places reviews **only if** `GTM__VOC__PLACES_API_KEY` is set (local businesses with an address). New config section `[voc]`: `max_pages`, `max_items_per_party`, `places_api_key`, `max_tagged`, `min_items`.
4. **Operator import**: `gtm-market --import-reviews FILE --operator NAME` (CSV or JSON: `domain, source, url, posted_at, rating, scale, text`). The parser mirrors `social.import_posts` (`gtm_crawler/social.py`) and `market/runner.py`'s `--import-posts` wiring. Rows are stored by `domain`, with no company. Author columns are ignored.

Review-passage extraction from a fetched page: reuse the `ParsedPage` blocks, keep text blocks near a rating (`reputation.from_text`) or in review-ish containers. The builder picks the heuristic; it must keep only customer text, never the vendor's own marketing copy.

### Tagging (LLM, closed lists)
`voice.tag()` follows `marketing.tag_items` (`gtm_crawler/marketing.py:583`): numbered lines `[e1]…`, JSON answer, one retry on unusable JSON, `<think>` stripped. Per item:
- `polarity`: pain | praise | neutral
- `aspect`: from a closed, **audience-aware** list. My call: follow `compare.theme_list` exactly, which only knows `customer_type` (b2b → business list, b2c → consumer list). Both lists share the generic aspects price/value, quality, support/service and staff, so services and local firms still tag usefully. Splitting out services/local waits until the profile has an offering-kind signal (a known open item from marketing-intel). Example software aspects: price/value, ease of use, missing features, reliability/bugs, performance, support, onboarding/setup, integrations, security/compliance, billing/contract. The consumer list covers quality, fit/size, delivery, returns, staff, ambience, and so on.
- `quote`: must be a verbatim substring of the item text (code checks; otherwise dropped).
Tags are cached in `llm_page_result`, keyed by text_hash, version `voice-tag-1`.

### Aggregation (code)
Per party: per aspect, the pain count, praise count, share of tagged items, up to 3 quotes with citations (url, source, posted_at), the date range, and sources used. A party with fewer than `voc.min_items` tagged items is `thin` (shown, flagged).
Cross-party `voice_table`: aspects × parties.
- `openings`: aspects where rivals' pain share is high and the company's is low, or where the company is praised.
- `risks`: the company's pains where a rival is praised.
Each cell uses the `pack.fact()` shape (`value`, `citations`, `status`, `note`).

### Job, routes, report
- `pipeline.run_job` dispatches `kind == "voc"` to `voice.run_voice(...)` (beside the analysis branch at `pipeline.py:191`), with stages `parties → collect → tag → aggregate → done`. Result (the whole VoC view) is stored in `crawl_job.result`. **Add a `voice` key to `pipeline.job_result`'s kept list** (it keeps fixed keys only), and make `worker._process_job`'s `"site crawl failed: …"` failure text kind-aware.
- One active job per company (`uq_crawl_job_active_organization`): `jobs.create` returns the active job whatever its kind. So `POST …/voice` during an analysis returns the analysis job (documented, as `post_analyse` does today).
- `POST /v1/companies/{id}/voice` (202; 409 if no approved competitor, reusing `approved_count`), `GET /v1/companies/{id}/voice` (latest completed voc job's view + the latest job's status). These go in `api.py` beside `post_analyse` / `get_analysis`, using the existing `refresh(company_id, "voc")`.
- Add a Voice of Customer section to `scripts/competitor_analysis_report.py` (after section F).

### Tests (TDD, one small file per module)
`tests/test_voice.py`: import parsing (author dropped, dedupe by hash), `about()` filtering, robots-disallowed is recorded not fetched (mock transport), tag validation (quote not in text → dropped; aspect off list → dropped), aggregation and openings/risks, the audience list choice. Plus a DB e2e in the style of `tests/test_analysis.py` using mock search/LLM.

---

## Project 2: Strategy engine

Branch `feat/strategy-engine` off `feat/voice-of-customer`, worktree `.claude/worktrees/strategy-engine`. The existing `feat/gtm-brief` (`market/strategy.py`, ads-only, on the market Report) is **superseded** and not merged. Its rule "never speak of ad spend, reach or performance" (`ads.FORBIDDEN`) carries over.

### Chain (thin)
- Front door unchanged: the URL is entered through the existing onboarding crawl (`POST /v1/crawls`).
- Gates unchanged: confirm/verify the profile, then `POST …/competitors/discover`; approve competitors, then `POST …/competitors/analyse`.
- New: in `worker._process_job`, after a **COMPLETED** finish, `NEXT = {"analysis": "voc", "voc": "strategy"}`. Queue the next kind with `jobs.create(job.root_url, settings.urls, kind=next)`. A failed or cancelled job does not chain. A failed `voc` still allows a manual `POST …/strategy`, which then marks VoC unavailable. If `jobs.create` returns another kind's active job (`created` false, e.g. a user refresh queued meanwhile), the chain does not queue; it logs, and progress shows that step `not_started` with `next_action` "start VoC" / "regenerate strategy". My call: a manual VoC refresh also chains to a new strategy, so the latest strategy always reflects the latest inputs.
- `GET /v1/companies/{id}/progress` is computed from the latest job per kind: steps `crawl, confirm_profile, discovery, approve_competitors, analysis, voc, strategy`, each `done | running | waiting_user | failed | not_started`, plus `next_action` text. `confirm_profile` is `waiting_user` when the crawl is done and no discovery job is newer. `approve_competitors` is `waiting_user` when discovery is done and no analysis job is newer.

### Data
Migration `0032_strategy.py`: `ck_crawl_job_kind` gains `'strategy'`. The strategy is stored in `crawl_job.result` (history = past strategy jobs; add a `strategy` key to `pipeline.job_result`). No new table.

### Inputs → facts (code, new module `gtm_crawler/strategy.py`)
Gather:
- `business_profile.assemble` (BIP, with each field's status; unconfirmed fields listed in `unconfirmed`, as discovery does)
- `analysis_view` (grid, themes with overlaps/yours_only/rival_only, pricing/messaging/funnel/marketing tables, rivals)
- the VoC view
- own-social metrics if connected (`own_social`, private: shown for "you" only)
- rivals' ads facets

Flatten them into a numbered fact list `[f1]…`, each with its citations. Derived signals, computed by code and then cited as facts:
- theme gaps: your differentiators, crowded themes, open angles
- price position vs rivals' entry prices (only when comparable units/currency, else unavailable)
- channel matrix: rivals' active channels + cadence + share of search vs yours
- VoC openings/risks
- segments: ICP hypotheses vs rivals' segment tags

### Writing (LLM, 4 calls)
One call per part, each with a JSON schema. Part 4 also receives parts 1–3.
1. **Positioning + messaging**: positioning statement, where to stand vs named rivals, 3–5 core messages per priority segment, proof points to use.
2. **ICP + segments**: segments ranked with why-first, buyer personas, the pains to lead with (from VoC).
3. **Channels + content**: channels ranked with cadence, content themes per channel, what rivals do there.
4. **Pricing/offer + 90-day plan**: pricing motion/offer vs rivals' plans/trials; 30/60/90-day actions, each with a KPI and the channel/segment it serves. My call: a KPI is a **metric name + how to measure it + its current baseline when a fact has one** (e.g. own social followers). **No numeric targets**: the model would invent them, and the anti-goals forbid invented numbers. The customer sets targets.
Validation in code, every item:
- must cite ≥1 valid fact id
- numbers must appear in a cited fact
- no `ads.FORBIDDEN` words
- uncited items are dropped and counted in `dropped`

Every recommendation is `status: inferred`. A part whose inputs are too thin is `unavailable` with its reason (e.g. no VoC, no pricing found). One retry on unusable JSON. Prompts and versions: `strategy-1`. The model is the existing `PageReader` (Qwen3-8B; thinking-mode temperature 0.6/top_p 0.95 as already configured).

### Routes and report
- `POST /v1/companies/{id}/strategy` (202; manual regenerate; 409 without a completed analysis), `GET /v1/companies/{id}/strategy` (latest completed + job status), `GET /v1/companies/{id}/progress`.
- `scripts/strategy_report.py`: API JSON → HTML → PDF, built the same way as `scripts/competitor_analysis_report.py`. Each recommendation shows its cited facts as footnotes; `unconfirmed` and `inferred` are labelled.

### Tests
`tests/test_strategy.py`: fact numbering, derived signals (theme gaps, price position incl. not-comparable, channel matrix), validator (uncited/forbidden/unknown-number dropped), thin-input unavailable, chain (analysis completed → voc queued; failed → nothing), progress states. DB e2e with mock LLM.

---

## Verification (both projects)
- Unit + DB tests per module; then the full suite once, alone (`gtm-crawler/.venv`, PYTHONPATH=.). Ruff + mypy on changed files. No dry_run (per memory).
- Live eval on 5 mixed companies (Clay or HubSpot, Allbirds, Tartine, iTechPanda, Hypelead) on the scratch DB `gtm_crawler_discovery_e2e`, reusing the job-tmp harness pattern (env_run + run_worker). **Needs the `GTM__SEARCH__TAVILY_API_KEY` in `.env`** (Exa out of credits); the YouTube key is optional, the Places key optional. Check Ollama is on GPU first (`/api/ps` size_vram > 0).
- For each eval company, review the VoC section and the strategy PDF by hand against the anti-goals: every line cited, nothing generic, no forbidden ad claims, unconfirmed facts labelled.
- No push/PR without the user's OK; no Claude attribution in commits/PRs.

## Execution mode (user, 2026-11-27: "use subagents cautiously … while maintaining fantastic code quality")
- Build **inline** (superpowers:executing-plans, TDD per task), not subagent-driven development.
- No Explore/investigator agents during build; read the code directly.
- Quality gates without agents: tests written first per task; ruff + mypy on changed files each commit; full suite alone at the end of each project.
- **One** fresh code-review subagent per project (VoC, then strategy) on the final diff, before asking to push. No other agents unless the user asks.

## Build order
1. Save this design to `gtm-crawler/docs/superpowers/specs/2026-11-27-voc-strategy-design.md` (committed on the VoC branch), then invoke writing-plans for Project 1.
2. VoC: migration → import → collection (search, fetch, feeds) → tagging → aggregation → job/routes → report section → eval.
3. Strategy: migration → chain + progress → facts/signals → 4 parts + validator → routes → report → eval.
