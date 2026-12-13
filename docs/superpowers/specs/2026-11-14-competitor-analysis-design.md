# Competitor Analysis — public-site pack (slice 1 of spec A–H)

## Context
User's spec ("3. Competitor analysis", sections A–H + own-account integrations) asks COIREI to build
an evidence-cited intelligence pack per competitor and say plainly what is unavailable.
Spec = 3–4 projects. User picked **slice 1: public-site pack** (A business, B product+pricing,
C positioning, D website funnel, H content/organic, + public ratings/review counts),
read by **both founder (grid) and sales (battlecards)** — matches 2026-11-13 design note
(one analysis, two views, rows 1–9 = BIP fields, facts cite evidence, talk tracks "Inferred").
User picked **approach 1: one `analysis` job** reusing crawl/profile per approved rival.

Out of this slice (later slices): social post collection (E/F), ad collection beyond the
existing manual import (G), own-account OAuth integrations (GA4, GSC, Meta, LinkedIn, Ads,
CRM, email), VoC review-text analysis (user: Competitor Analysis shows ratings/counts only;
VoC owns review text), frontend.

## What exists (reuse, don't rebuild)
- `pipeline.py:170 _run_job` dispatches on `crawl_job.kind` (crawl/refresh/discovery).
- `pipeline.py:362 _competitors` — bounded rival crawl pattern (`replace(settings, crawl.max_pages=
  ext.competitor_max_pages, external.enabled=False)`, `COMPETITOR_CRAWLS_AT_ONCE=2`, resume via
  `_job_crawl`, stop honoured). Template for per-rival crawl.
- `pipeline.py:329 reextract` (identity → LLM read → extract → assess) and `profile.py:883
  build_profile` — full BIP on any org id (business, offerings, plans, pricing, brand: tagline,
  key messages, claims, CTAs; value prop + typed proof; differentiators).
- `business_profile.py:532 build_business_profile` — 13 sections, cited values, social_profiles.
- `discovery.py:1426 competitors_view` + `reviews()`/`review_view()` — approved / user_added
  rivals with class + discovery `profile` JSONB (sells, positioning, pricing, ICP, overlap).
- `sitemaps.py` — sitemap URLs with `lastmod` already stored (migration 0008).
- `identity.py:59-85` + `db/identity.py:176 resolve_profiles` — G2/Capterra/LinkedIn/IG/YT links.
- `market/ads.py` — manual-import ads (0019); `market/analyze.py:243 price_comparison`,
  `:379 differentiation` — reuse for price/claim comparisons.
- `search.py` — Tavily primary, Exa fallback, 24h cache.
- `scripts/competitor_report.py` — HTML/PDF card renderer pattern.

## Approaches (decided)
1. **One `analysis` job per company (PICKED)** — per approved rival: bounded crawl + reextract +
   build_profile, no rival-of-rival crawl, no questions; new funnel/content/reputation readers on
   stored pages; synthesis step → grid + battlecards + positioning map. One progress view, pause/resume.
2. Separate crawl job per rival + combine step — live view/retry free, but cross-job orchestration,
   more search credits, slower.
3. Deepen discovery profile only — cheap; too shallow for D and H; no size/founding year.

## Design

### Job & data (migration 0028)
- `crawl_job.kind` adds `'analysis'`. Route `POST /v1/companies/{id}/competitors/analyse`
  (body optional: `domains[]` to restrict) → 409 if no completed discovery with ≥1 approved rival.
- Table `competitor_pack`: `id, job_id, organization_id (user co), rival_organization_id, domain,
  name, class, tier ('full'|'light'), pack JSONB, created_at`; unique (job_id, domain).
  Links rival org ↔ user org (gap today).
- Grid + positioning map stored in `crawl_job.result["analysis"]`.
- Stages: `rivals` → `crawl` → `read` → `synthesise` → `done`.

### Tiering (my call)
- Full pack: approved/user_added rivals, ordered direct > indirect > substitute > emerging, then
  score; cap `settings.analysis.max_full = 5` (2 concurrent crawls, `competitor_max_pages`).
- Light row: remaining approved rivals, built from discovery `profile` only (no fetch).
- Reuse existing rival crawl if one ≤ `analysis.reuse_days = 14` old (skip refetch).

### Per-rival orchestration
- `analysis.py` (new, one module): `run_analysis(engine, settings, job, owner, stage, stop, ...)`.
- For each full rival: `crawl(seed, bounded)` with `external.enabled` ON but capped
  (`analysis.max_search_queries = 6`) so size/founding/funding can come from LinkedIn/Crunchbase;
  then `reextract` + `build_profile`. Skip `_competitors` and `word_questions`.

### Pack facets — every fact `{value, evidence_ids[], status: found|inferred|unavailable, note}`
- **A business**: from build_profile (identity, founded, size, business model, offerings,
  segments, geos, partnerships, recent announcements).
- **B product & pricing**: plans, prices, pricing model, free trial / demo / freemium, published
  offers/discounts, guarantees/terms; private/negotiated pricing, margins, contract values →
  always `unavailable` (never estimated).
- **C positioning & messaging**: h1/tagline, value prop, target-customer messaging, pains,
  benefits, differentiators, claims, CTAs, trust signals (logos, certifications, security badges,
  testimonials, awards — new small rule pass on stored HTML), one positioning label
  (LLM, cites evidence).
- **D funnel** (new rule reader on stored HTML, no form submission ever): page kinds present
  (home, product, pricing, landing, contact, demo, trial/signup, resources, case studies), primary
  CTAs per page kind, forms (fields count, purpose: demo/contact/newsletter/download), lead
  magnets (gated downloads), demo booking tool links (Calendly/HubSpot meetings/Chili Piper),
  journey path home→CTA→form, mobile viewport meta + observed response time/page weight
  labelled "observed".
- **H content & organic** (new rule reader on sitemap + stored pages + RSS if linked): counts by
  type (blog, guides, whitepapers/reports, webinars/events, case studies, demos, podcasts,
  videos), publishing frequency (last 90/365 days from lastmod/published dates), recurring topics
  (keyword lexicon over titles, no LLM labelling — consistent with D10), SEO landing pages
  (comparison/alternative/"vs"/use-case pages), distribution channels (RSS, newsletter signup,
  YouTube/podcast links). Traffic/keyword performance → `unavailable` (third-party estimates not used).
- **Channels present** (E-lite, free): social profiles found, from social_profiles.
- **Reputation**: rating, review count, source, as-of. Order (my call): JSON-LD
  `aggregateRating` on fetched pages → review-site page if robots allows → search-snippet
  (Tavily/Exa) with source URL → `unavailable`. No review text stored (VoC's job).
- **Ads**: imported ads (`market/ads.py`) if any, else `unavailable — manual import`.

### Synthesis (LLM, cites evidence ids; uncited claim dropped)
- **Founder grid**: rows 1–9 (identity, offering, customers, pricing, positioning, GTM/funnel,
  reputation, content momentum, overlap vs you) × you + rivals. Light rows fill what discovery has.
- **Battlecard per full rival**: their pitch, pricing vs yours (`price_comparison`), where they
  claim strength, where you differ, landmines/objections, talk tracks — talk tracks and
  "where you win" labelled `Inferred`.
- **Positioning map**: label per rival, overlaps, open angles not claimed by anyone.

### Output
- `GET /v1/companies/{id}/competitors/analysis` (latest completed job: grid, map, packs).
- `GET .../analysis/{domain}` (one battlecard + full pack).
- `scripts/competitor_analysis_report.py` → HTML/PDF (grid page + battlecard pages), pattern from
  `scripts/competitor_report.py`.

### Constraints
- Respect robots + netguard; only public pages; never submit forms or log in.
- Facts uncited → not shown. Unknowns shown as `unavailable` with reason.
- Target run ≤ 25 min for 5 full rivals.

## Phases (each: TDD, own commit)
1. Migration 0028 + `analysis` kind + route + orchestration (rival list, tiering, bounded crawl,
   reextract, build_profile, `competitor_pack` rows with A/B/C from profile).
2. Funnel reader (D) + trust signals.
3. Content reader (H).
4. Reputation reader.
5. Synthesis: grid, battlecards, positioning map + GET routes.
6. PDF/HTML report script + live eval (2–3 companies, e.g. Clay, Agorapulse, HubSpot).

## Work setup
- New worktree `.claude/worktrees/competitor-analysis`, branch `feat/competitor-analysis` off
  `feat/competitor-finder` (ea1aef6). First commit: this design as
  `gtm-crawler/docs/superpowers/specs/2026-11-14-competitor-analysis-design.md`.
- Push to user repo as draft PR stacked on #17; org PR #1 only on user OK. No Claude attribution.

## Verification
- Unit tests per reader with fixture HTML/sitemaps (funnel, content, reputation, synthesis
  citation-drop) — one pytest file at a time.
- Pipeline test with httpx MockTransport: analysis job over 2 fake rivals → packs + grid stored,
  pause/resume honoured, no rival-of-rival crawl, no questions written.
- ruff + mypy on changed files. No dry_run.
- Live: Tavily key needed in `.env` (`GTM__SEARCH__TAVILY_API_KEY`) for external research and
  reputation snippets; without it runs proceed with site-only facts, reputation `unavailable`.
