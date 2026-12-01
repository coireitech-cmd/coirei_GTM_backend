# Competitor Analysis (public-site pack) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** For every approved competitor of a company, build an evidence-cited pack (business, product and pricing, positioning, website funnel, content, reputation) and a founder grid, per-rival battlecards and a positioning map, served by API and PDF.

**Architecture:** A new `crawl_job.kind = 'analysis'` runs in the existing worker. It crawls each chosen rival's site with the existing `crawl()` (bounded, no rival-of-rival crawl), runs `reextract` + `build_profile` on the rival, then pure rule readers (funnel, content, reputation) over the stored pages, and one LLM synthesis step that reuses `profile.clean` so uncited claims are dropped. Packs go in a new `competitor_pack` table; grid and map in `crawl_job.result["analysis"]`.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy 2 + Alembic (Postgres), httpx, lxml, pytest (`-m db` tests need the dev Postgres), ruff, mypy.

**Spec:** `gtm-crawler/docs/superpowers/specs/2026-11-14-competitor-analysis-design.md`

All paths below are relative to `gtm-crawler/`.

## Global Constraints

- Only public pages; robots + netguard as the crawler already applies; never submit a form, never log in.
- Every shown fact is `{"value", "citations": [{"url", "quote", ...}], "status"}`; `status` ∈ `found | inferred | unavailable`. Uncited → not shown.
- Always `unavailable`, never estimated: private/negotiated pricing, margins, contract values, competitor traffic, keyword performance, ad spend.
- Reputation stores rating, review count, source URL, as-of only — never review text (VoC owns it).
- Topics by keyword lexicon, no LLM labelling.
- Talk tracks and "where you win" carry `status: "inferred"`.
- Settings defaults: `analysis.max_full = 5`, `analysis.reuse_days = 14`, `analysis.max_search_pages = 6`, `analysis.max_reference_pages = 6`; rival crawl pages = `external.competitor_max_pages` (30); 2 rival crawls at once (`pipeline.COMPETITOR_CRAWLS_AT_ONCE`).
- One pytest file at a time. No dry_run. ruff + mypy clean on changed files. No Claude/Anthropic attribution in commits or PRs.

## Review Focus

1. **Rival site refuses or is robots-blocked** (crawl `failed`, 0 pages) → that rival gets a pack with every facet `unavailable` + note "site could not be read", job still COMPLETED. Test in Task 2.
2. **Job paused mid-rival, then resumed** → resumes the same rival crawl (no second crawl row), no duplicate `competitor_pack` rows. Test in Task 2.
3. **No approved rivals** (discovery never run, or all rejected) → `POST .../analyse` 409 with message, nothing queued. Test in Task 2.
4. **No LLM model configured** → packs still built from rules (funnel/content/reputation), profile facets `unavailable` "no model", grid built, battlecards/map omitted with `status: "disabled"`. Test in Task 6.
5. **Model cites an id not in evidence or a number not in evidence** → sentence dropped (via `profile.clean`), never shown. Test in Task 6.

---

### Task 1: Migration 0028, settings, models

**Files:**
- Create: `gtm_crawler/db/migrations/versions/0028_competitor_analysis.py`
- Modify: `gtm_crawler/db/models.py` (`JOB_KINDS` :56, `CrawlUrl` :414, new `CompetitorPack`)
- Modify: `gtm_crawler/config.py` (new `AnalysisSettings`, `Settings.analysis`)
- Modify: `gtm_crawler/frontier.py:77` (`FrontierEntry.lastmod`), `gtm_crawler/db/store.py:160-172` (write it), `gtm_crawler/crawl.py:484-489` (pass `parse_lastmod(u.lastmod)`)
- Modify: `config.example.toml` (`[analysis]` block)
- Test: `tests/test_analysis.py` (new)

**Interfaces:**
- Produces: `JOB_KINDS = ("crawl", "refresh", "discovery", "analysis")`; ORM `CompetitorPack(id, job_id, organization_id, rival_organization_id: int|None, domain, name, class_ (column "class"), tier, pack: dict, created_at)`; `CrawlUrl.lastmod: datetime | None`; `FrontierEntry.lastmod: datetime | None = field(default=None, compare=False, hash=False)`; `AnalysisSettings(max_full=5, reuse_days=14, max_search_pages=6, max_reference_pages=6)` (frozen dataclass, `_require_positive`), `Settings.analysis`.

- [ ] **Step 1: Write failing tests** — `test_analysis_settings_defaults` (asserts the four defaults; `AnalysisSettings(max_full=0)` raises `ValueError`); `@pytest.mark.db test_sitemap_lastmod_is_stored` (crawl a FakeSite whose sitemap has `<lastmod>2026-10-01</lastmod>` for `/blog/a`; assert that `crawl_url.lastmod` row == `datetime(2026,10,1,tzinfo=UTC)`). Reuse `FakeSite`/`settings_for` from `tests/test_crawl.py`.
- [ ] **Step 2:** `pytest tests/test_analysis.py -v` → FAIL (no `AnalysisSettings`).
- [ ] **Step 3: Migration 0028** (revises 0027): kind check adds `'analysis'` (downgrade restores 0027's list `NOT VALID`, same as 0027 does); `crawl_url.lastmod TIMESTAMPTZ NULL`; table `competitor_pack` (FKs to organization ×2, crawl_job; `class` check = `COMPETITOR_CLASSES`; `tier IN ('full','light')`; unique `(job_id, domain)`; index on `organization_id`). Model, settings, frontier/store/crawl wiring as listed.
- [ ] **Step 4:** `pytest tests/test_analysis.py -v` → PASS; `pytest tests/test_migrations.py -v` (or the repo's migration round-trip test) → PASS.
- [ ] **Step 5: Commit** `feat(analysis): analysis job kind, competitor_pack table, sitemap lastmod`

### Task 2: Analysis job — choose rivals, crawl, profile, store packs; POST route

**Files:**
- Create: `gtm_crawler/analysis.py`
- Modify: `gtm_crawler/pipeline.py:185-190` (dispatch `kind == "analysis"`), `gtm_crawler/api.py` (route after `post_discover` :477)
- Test: `tests/test_analysis.py`

**Interfaces:**
- Consumes: `discovery.competitors_view(engine, org_id)`, `pipeline.reextract`, `pipeline._job_crawl`, `pipeline.COMPETITOR_CRAWLS_AT_ONCE`, `pipeline._with_quality`, `crawl.crawl`, `profile.build_profile`, `profile.stored_profile`.
- Produces:
  - `CLASS_ORDER = ("direct", "indirect", "substitute", "emerging")`
  - `fact(value: Any, citations: list[dict[str, Any]], status: str = "found", note: str | None = None) -> dict[str, Any]`
  - `unavailable(note: str) -> dict[str, Any]` → `{"value": None, "citations": [], "status": "unavailable", "note": note}`
  - `choose_rivals(view: dict[str, Any], max_full: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]` — pure; only `review in ("approved", "user_added")`; full = first `max_full` by `CLASS_ORDER` then `score` desc (None last); rest light.
  - `approved_count(engine, organization_id: int) -> int`
  - `recent_crawl(engine, domain: str, days: int) -> int | None` — latest `Crawl` of the org with that `registrable_domain`, `status == "completed"`, `finished_at >= now - days`.
  - `business_facets(profile: dict[str, Any] | None) -> dict[str, Any]` — pure; maps profile keys into `{"business": {...}, "pricing": {...}, "positioning": {...}}`: business ← `company.*`, `business_model.customer_type/revenue_model/sales_motion`, `offerings[].name`, `icp`/`target_customers`, `market.geography`, facts (`total_funding`, `investors`); pricing ← `business_model.plans/pricing_summary/price_range`, `offerings[].price/pricing_model`, plus fixed `private_pricing = unavailable("negotiated prices, discounts and contract values are not public")`; positioning ← `brand.tagline/positioning_statement/key_messages/claims/calls_to_action`, value-prop `statement/for_whom/problem/proof`, `differentiators`. Profile leaves already are `{value, citations}`: copy them, add `status: "found"`. Missing key → `unavailable("not found on its public pages")`. `None` profile → every facet `unavailable("no model configured")`.
  - `announcements(engine, rival_org_id: int, limit: int = 5) -> dict[str, Any]` — current `Observation` rows with `field == "recent_update"` (from `extract/product.py:_updates`), newest first, each cited with its evidence URL + quote → `pack["business"]["announcements"]`; none → `unavailable("no dated announcements on its site")`.
  - `light_pack(candidate: dict[str, Any]) -> dict[str, Any]` — from discovery `profile` (`sells`, `positioning`, `pricing`, `target_customers`, `founded`): each item's `{value, citations}` → `fact`.
  - `async run_analysis(engine, settings, job, owner: str, stage, stop: asyncio.Event | None = None, transport=None, search_transport=None) -> dict[str, Any]` — stages `rivals → crawl → read → synthesise → done`; result `{"job_id", "organization_id", "status", "job_status", "stats", "competitors": [], "analysis": {"full": [domains], "light": [domains], "failed": [domains]}}`.
  - `store_packs(engine, job_id: int, organization_id: int, packs: list[dict[str, Any]]) -> None` — upsert on `(job_id, domain)` (resume-safe).
- Bounded settings for a rival crawl: `replace(settings, crawl=replace(settings.crawl, max_pages=ext.competitor_max_pages), external=replace(ext, max_search_pages=a.max_search_pages, max_reference_pages=a.max_reference_pages, max_competitor_queries=0, max_competitor_search_pages=0, second_hop_competitors=0, max_competitor_crawls=0))`. Resume: `_job_crawl(engine, job.id, rival_org_id)` where rival org is looked up by domain. Skip crawl when `recent_crawl(...)` hits. After crawl: `reextract(engine, settings, crawl_id)` then `build_profile(engine, settings, rival_org_id)` (only if `settings.llm.model`). Never call `_competitors` or `word_questions`. Run rivals under `asyncio.Semaphore(COMPETITOR_CRAWLS_AT_ONCE)`; check `stop` before each rival.
- Route: `POST /v1/companies/{company_id}/competitors/analyse` → 202 + `view(refresh(company_id, "analysis").id)`; 409 `"approve at least one competitor first"` when `approved_count == 0`. No `domains[]` body (spec's optional filter dropped: jobs carry no parameters; rejecting a rival in review does the same).

- [ ] **Step 1: Write failing tests**
  - `test_choose_rivals_orders_by_class_then_score_and_keeps_only_approved` — view with direct(0.5, approved), indirect(0.9, approved), direct(0.8, suggested), substitute(None, user_added), emerging(0.7, rejected); `max_full=2` → full domains `[direct-0.5, indirect-0.9]`, light `[substitute]`.
  - `test_business_facets_marks_missing_and_private_pricing_unavailable` — profile with `company.founded_year` cited and no `brand` → `business["founded_year"]["status"] == "found"`, `positioning["tagline"]["status"] == "unavailable"`, `pricing["private_pricing"]["status"] == "unavailable"`; `business_facets(None)` → all facets unavailable with note `"no model configured"`.
  - `@pytest.mark.db test_analysis_job_crawls_approved_rivals_once_and_stores_packs` — reuse discovery e2e setup (`crawled`, `FakeSite`, `exa`, `model` from `tests/test_discovery.py`): discover, approve Globex, add Vandelay; `POST .../analyse` → 202, `kind == "analysis"`; run worker once → COMPLETED; `competitor_pack` has 2 rows (`tier == "full"`); no `crawl_job`/`crawl` rows for Globex's own competitors; no onboarding questions written for Globex's org; a rival whose FakeSite route 403s gets every facet `unavailable` (Review Focus 1).
  - `@pytest.mark.db test_analysis_resumes_without_a_second_crawl` — set `stop` after the first rival's crawl starts (monkeypatch `crawl` to set it), job PAUSED; rerun → COMPLETED, one `crawl` row per rival for this job, no duplicate packs (Review Focus 2).
  - `@pytest.mark.db test_analyse_needs_an_approved_rival` → 409, no job row (Review Focus 3).
- [ ] **Step 2:** `pytest tests/test_analysis.py -v` → FAIL.
- [ ] **Step 3:** Implement `analysis.py` per Interfaces; dispatch in `pipeline._run_job`; route in `api.py`.
- [ ] **Step 4:** `pytest tests/test_analysis.py -v` → PASS; then `pytest tests/test_discovery.py -v` → PASS (unchanged).
- [ ] **Step 5: Commit** `feat(analysis): analysis job crawls and profiles approved rivals`

### Task 3: Funnel reader (D) + trust signals

**Files:**
- Create: `gtm_crawler/funnel.py`
- Modify: `gtm_crawler/analysis.py` (call it in the `read` stage; add `pack["funnel"]`, `pack["positioning"]["trust_signals"]`)
- Test: `tests/test_funnel.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class SitePage: url: str; page: ParsedPage; html: bytes; duration_ms: int | None; size: int | None; lastmod: datetime | None`
  - `load_site(engine, settings, crawl_id: int) -> list[SitePage]` (in `analysis.py`; via `EvidenceStore.load_page` + `rawstore.get(raw_sha256)`, `Fetch.duration_ms/content_length`, `CrawlUrl.lastmod`; own-domain, non-duplicate pages; unreadable pages skipped)
  - `PAGE_KINDS = ("home", "product", "pricing", "landing", "contact", "demo", "signup", "resources", "case_study", "comparison", "blog")`
  - `page_kind(url: str, title: str | None) -> str | None` — URL path + title regexes; `"comparison"` for `/vs/`, `-vs-`, `alternative`.
  - `forms(html: bytes, url: str) -> list[dict[str, Any]]` — lxml; each `{"url", "purpose": demo|contact|newsletter|download|signup|other, "fields": int (visible inputs+selects+textareas, excluding hidden/submit), "quote": submit button or heading text}`; never fetches `action`.
  - `BOOKING_HOSTS = ("calendly.com", "meetings.hubspot.com", "chilipiper.com", "savvycal.com", "cal.com")`
  - `funnel(site: list[SitePage]) -> dict[str, Any]` — `{"page_kinds": fact({kind: [urls]}), "primary_ctas": fact({kind: [cta texts]}) (link/button texts matching CTA verbs on each kind's pages), "forms": fact([...]), "lead_magnets": fact([...]) (download/ebook/whitepaper/report/template/guide links or forms with purpose download), "booking_tools": fact([hosts]), "free_trial": fact(bool), "demo": fact(bool), "journey": fact([home → first CTA target kind → form purpose]), "mobile_ready": fact(bool, note="observed: viewport meta"), "speed": fact({"median_ms", "median_kb"}, status="found", note="observed by our crawler, not a lab test")}`; every fact's citations = `[{"url", "quote"}]`; nothing found → `unavailable`.
  - `trust_signals(site: list[SitePage]) -> dict[str, Any]` — `{"logos": ..., "certifications": (SOC 2|ISO 27001|GDPR|HIPAA|PCI DSS) ..., "testimonials": ..., "awards": ...}` each a `fact`/`unavailable`.

- [ ] **Step 1: Write failing tests** with inline HTML fixtures: `test_page_kind` (parametrized: `/pricing`→pricing, `/book-a-demo`→demo, `/signup`→signup, `/blog/x`→blog, `/hubspot-vs-acme`→comparison, `/about`→None); `test_forms_count_visible_fields_and_guess_purpose` (demo form with 4 inputs + hidden → `{"purpose": "demo", "fields": 4}`; newsletter single email field → `newsletter`); `test_funnel_finds_trial_demo_booking_and_journey` (home CTA "Start free trial" → /signup with form; /demo links calendly → `free_trial.value is True`, `booking_tools.value == ["calendly.com"]`, journey `["home", "signup", "signup"]`, citations carry the CTA quote); `test_funnel_with_no_pages_is_unavailable`; `test_trust_signals_find_soc2_and_testimonials`.
- [ ] **Step 2:** `pytest tests/test_funnel.py -v` → FAIL.
- [ ] **Step 3:** Implement `funnel.py`; wire into `analysis.py` read stage.
- [ ] **Step 4:** `pytest tests/test_funnel.py -v` → PASS; `pytest tests/test_analysis.py -v` → PASS (pack now has `funnel`).
- [ ] **Step 5: Commit** `feat(analysis): read each rival's website funnel and trust signals`

### Task 4: Content and organic reader (H)

**Files:**
- Create: `gtm_crawler/content.py`
- Modify: `gtm_crawler/analysis.py` (`pack["content"]`, `pack["channels"]`)
- Test: `tests/test_content.py`

**Interfaces:**
- Consumes: `SitePage`, `page_kind` (Task 3); sitemap URLs = `CrawlUrl` rows of the crawl with `discovered_via == "sitemap"` (fetched or not) with `lastmod`.
- Produces:
  - `CONTENT_TYPES = ("blog", "guide", "whitepaper", "report", "webinar", "event", "case_study", "demo_video", "podcast", "video")`
  - `content_type(url: str, title: str | None) -> str | None`
  - `TOPIC_STOPWORDS: frozenset[str]`; `topics(titles: list[str], top: int = 10) -> list[tuple[str, int]]` — lowercase words and bigrams from titles, stopwords + the company's name removed, count ≥ 2.
  - `content(site: list[SitePage], sitemap: list[tuple[str, datetime | None]], now: datetime) -> dict[str, Any]` — `{"by_type": fact({type: count}) (sitemap URLs ∪ fetched pages, deduped), "published_90d": fact(int), "published_365d": fact(int)` (dates: `page.published_at`, else sitemap `lastmod`; note `"from page dates and sitemap lastmod"`), `"last_published": fact(iso date)`, `"topics": fact([[word, n], ...])`, `"seo_pages": fact([urls])` (comparison/alternative/use-case pages), `"distribution": fact([...])` (RSS/Atom `<link rel=alternate>`, newsletter form, YouTube/podcast links), `"traffic": unavailable("competitor traffic and keyword rankings are not public; third-party estimates are not used")}`.
  - `channels(business_profile_social: list[dict[str, Any]]) -> dict[str, Any]` — platforms present from `business_profile` `social_profiles`, each with its URL citation; `"posts": unavailable("social posts are collected in a later phase")`.

- [ ] **Step 1: Write failing tests:** `test_content_type` (parametrized: `/blog/x`→blog, `/resources/whitepaper-2026`→whitepaper, `/webinars/q3`→webinar, `/customers/acme`→case_study, `/podcast/ep-4`→podcast); `test_topics_count_repeated_words_without_stopwords` (titles `["How to scale cold email", "Cold email templates", "Scale your SDR team"]` → contains `("cold email", 2)`, no `"how"`); `test_content_frequency_uses_page_dates_then_lastmod` (now=2026-11-14; 3 blog URLs dated 2026-10-01, 2026-03-01, 2025-01-01 → `published_90d == 1`, `published_365d == 2`, `last_published == "2026-10-01"`); `test_content_traffic_is_always_unavailable`.
- [ ] **Step 2:** `pytest tests/test_content.py -v` → FAIL.
- [ ] **Step 3:** Implement; wire into `analysis.py`.
- [ ] **Step 4:** `pytest tests/test_content.py -v` → PASS; `pytest tests/test_analysis.py -v` → PASS.
- [ ] **Step 5: Commit** `feat(analysis): read each rival's content and organic growth`

### Task 5: Reputation reader

**Files:**
- Create: `gtm_crawler/reputation.py`
- Modify: `gtm_crawler/search.py` (`SearchResult.snippet: str | None = None`; fill from Tavily `content` and Exa `text`/`highlights` where the response has it; `normalize_results` accepts an optional 4th tuple item), `gtm_crawler/analysis.py` (`pack["reputation"]`)
- Test: `tests/test_reputation.py`

**Interfaces:**
- Produces:
  - `REVIEW_SOURCES = ("g2.com", "capterra.com", "trustpilot.com", "trustradius.com", "getapp.com", "play.google.com", "apps.apple.com")`
  - `from_json_ld(site: list[SitePage]) -> list[dict[str, Any]]` — `aggregateRating` (`ratingValue`, `reviewCount`|`ratingCount`, `bestRating` default 5) from `page.json_ld_nodes`.
  - `from_text(text: str, url: str) -> dict[str, Any] | None` — regex for "4.6 out of 5", "4.6/5", "★ 4.6", plus "(1,234 reviews)" / "1,234 reviews"; returns `{"rating", "scale", "count", "source", "url", "quote"}` only when a rating is found.
  - `async reputation(site: list[SitePage], profile_pages: list[SitePage], provider: SearchProvider | None, name: str, domain: str, now: datetime) -> dict[str, Any]` — order: (1) `from_json_ld(site)`; (2) review-site pages already fetched by the rival crawl's external research (`profile_pages`, i.e. pages on `REVIEW_SOURCES`); (3) one search `f'"{name}" reviews'` with `include_domains=REVIEW_SOURCES`, `num_results=5`, `from_text(snippet)` of each; (4) `unavailable("no public rating found")`. Returns `{"ratings": fact([{rating, scale, count, source, as_of}], citations=[{url, quote}]), "review_text": unavailable("review content is analysed in Voice of Customer")}`; one entry per source, first found wins. Search failure (`SearchError`) → step 4, never raises.

- [ ] **Step 1: Write failing tests:** `test_from_text` (parametrized: `"Rated 4.6 out of 5 from 1,234 reviews"` → `(4.6, 5, 1234)`; `"4.5/5 (89)"` → `(4.5, 5, None)`; `"5 stars for teamwork"` → None); `test_from_json_ld_reads_aggregate_rating`; `test_reputation_falls_back_to_search_snippets_then_unavailable` (fake provider returns a g2 result with snippet `"4.7 out of 5 stars · 812 reviews"` → `ratings.value[0] == {..., "source": "g2.com", "count": 812}`; provider raising `SearchError` → `ratings.status == "unavailable"`); `test_reputation_never_keeps_review_text`.
- [ ] **Step 2:** `pytest tests/test_reputation.py -v` → FAIL.
- [ ] **Step 3:** Implement; snippet in `search.py`; wire into `analysis.py` (provider from `search.make_search(settings.search, search_transport)`).
- [ ] **Step 4:** `pytest tests/test_reputation.py -v` → PASS; `pytest tests/test_search.py -v` → PASS; `pytest tests/test_analysis.py -v` → PASS.
- [ ] **Step 5: Commit** `feat(analysis): public ratings and review counts per rival`

### Task 6: Synthesis — founder grid, battlecards, positioning map; GET routes

**Files:**
- Create: `gtm_crawler/battlecard.py`
- Modify: `gtm_crawler/analysis.py` (`synthesise` stage, `analysis_view`, `rival_view`), `gtm_crawler/api.py` (2 GET routes)
- Test: `tests/test_battlecard.py`

**Interfaces:**
- Consumes: `profile.clean`, `profile._call`, `profile._S/_R/_V/_M` markers, `llm.PageReader`, the user company's `profile.stored_profile` + `business_profile.build_business_profile`, `market.analyze.price_comparison` only if its input shape fits plain plan/price lists (else compare in `battlecard.py` without it), imported ads via `market/ads.py` loader for `pack["ads"]` (else `unavailable("no ads imported; add them with gtm-market --import-ads")`).
- Produces:
  - `GRID_ROWS = ("identity", "offering", "customers", "pricing", "positioning", "funnel", "reputation", "content", "overlap")`
  - `grid(you: dict[str, Any], packs: list[dict[str, Any]]) -> dict[str, Any]` — pure, no model: `{"columns": ["you", *domains], "rows": {row: {column: short text | None}}}`; light packs fill what they have; `overlap` from discovery's `same_buyers/same_problem/same_budget` levels.
  - `pack_lines(you: dict[str, Any], pack: dict[str, Any]) -> tuple[str, dict[str, dict[str, Any]]]` — numbered `[eN]` lines `"(you|rival) facet.key: value — quote"`, refs `{"eN": {"text", "url", "quote"}}` from every cited fact.
  - `BATTLECARD_SCHEMA = {"reasoning": _R, "their_pitch": _V, "strengths_claimed": [_S], "where_you_differ": [_S], "where_you_win": [_S], "landmines": [_S], "talk_tracks": [_S]}`
  - `POSITIONING_SCHEMA = {"reasoning": _R, "rivals": [{"name": _M, "label": _S}], "overlaps": [_S], "open_angles": [_S]}`
  - `battlecard(reader, settings, you, pack) -> dict[str, Any]` — `_call(...)` with a system prompt that says: use only the evidence lines, cite `[eN]` after each sentence, no prices or numbers not in evidence; then mark `where_you_win` and `talk_tracks` items `status: "inferred"`, the rest `"found"`; `{"error"}` passes through as `{"status": "unavailable", "note": error}`.
  - `positioning_map(reader, settings, you, packs) -> dict[str, Any]` — same pattern over all full packs.
  - `analysis_view(engine, organization_id) -> dict[str, Any]` — latest COMPLETED analysis job: `{"company_id", "job": {...latest analysis job...}, "grid", "positioning_map", "rivals": [{"domain", "name", "class", "tier", "battlecard"?}]}`.
  - `rival_view(engine, organization_id, domain) -> dict[str, Any] | None` — the full pack + battlecard.
  - Routes: `GET /v1/companies/{company_id}/competitors/analysis`, `GET /v1/companies/{company_id}/competitors/analysis/{domain}` (404 when no pack for the domain).
  - No `settings.llm.model` → grid built; `battlecard`/`positioning_map` = `{"status": "disabled", "reason": "no llm.model"}` (Review Focus 4).

- [ ] **Step 1: Write failing tests:** `test_grid_has_every_row_for_you_and_each_rival` (2 packs, one light → `columns == ["you", "a.example", "b.example"]`, every `GRID_ROWS` key present, light pack's `funnel` cell None); `test_pack_lines_number_only_cited_facts`; `test_battlecard_drops_uncited_and_unknown_numbers_and_labels_inferred` (MockTransport model answers `talk_tracks: ["Lead with setup time [e1]", "We are 40% cheaper [e1]"]` where e1 has no "40" and `landmines: ["Uncited claim"]` → talk_tracks == 1 item with `status == "inferred"`, landmines None) (Review Focus 5); `@pytest.mark.db test_analysis_routes_return_grid_and_one_rival` (extend Task 2's e2e run: `GET .../analysis` 200 with grid + battlecard per full rival; `GET .../analysis/globex.example` 200; `.../analysis/nobody.example` 404); `@pytest.mark.db test_analysis_without_a_model_still_builds_the_grid`.
- [ ] **Step 2:** `pytest tests/test_battlecard.py -v` → FAIL.
- [ ] **Step 3:** Implement `battlecard.py`, synthesise stage, views, routes.
- [ ] **Step 4:** `pytest tests/test_battlecard.py -v` → PASS; `pytest tests/test_analysis.py -v` → PASS.
- [ ] **Step 5: Commit** `feat(analysis): founder grid, battlecards and positioning map`

### Task 7: Report script, docs, live eval

**Files:**
- Create: `scripts/competitor_analysis_report.py` (pattern: `scripts/competitor_report.py` — same HTML/PDF approach and CLI shape)
- Modify: `README.md` (analysis section: route, what is `unavailable` and why), `docs/` API notes if the repo lists routes there
- Test: `tests/test_competitor_analysis_report.py`

**Interfaces:**
- Consumes: `GET .../competitors/analysis` and `.../analysis/{domain}` JSON.
- Produces: `render(view: dict[str, Any], rivals: list[dict[str, Any]]) -> str` (HTML: page 1 grid + positioning map; one page per full rival battlecard + pack facets; `Inferred` badge on inferred items; `Unavailable — <note>` for unavailable facts; every value links its citation URL); CLI `python scripts/competitor_analysis_report.py --company <id> [--api URL] [--pdf out.pdf]`.

- [ ] **Step 1: Write failing test** `test_render_shows_inferred_badges_unavailable_notes_and_citations` (fixture view with one inferred talk track, one unavailable `private_pricing` → HTML contains `Inferred`, `Unavailable — negotiated prices`, and the citation `href`).
- [ ] **Step 2:** `pytest tests/test_competitor_analysis_report.py -v` → FAIL.
- [ ] **Step 3:** Implement; README section.
- [ ] **Step 4:** test → PASS; `ruff check` + `ruff format --check` + `mypy gtm_crawler` on changed files → clean.
- [ ] **Step 5: Commit** `feat(analysis): competitor analysis report`
- [ ] **Step 6: Live eval** (needs `GTM__SEARCH__TAVILY_API_KEY` in `.env`; without it rivals' size/funding and search-snippet ratings come back `unavailable`): for 2–3 companies with approved rivals in the dev DB (Clay, Agorapulse, HubSpot), run analysis, render PDFs to `reports/analysis-2026-11-14/`; record run time per company (target ≤ 25 min for 5 full rivals) and spot-check 5 facts per rival against the cited URL. Findings → fixes as their own commits.
- [ ] **Step 7:** Push `feat/competitor-analysis`; open draft PR (base `feat/competitor-finder`, i.e. stacked on #17). No Claude attribution in the PR.
