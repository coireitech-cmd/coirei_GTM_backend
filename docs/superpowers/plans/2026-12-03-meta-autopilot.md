# Meta autopilot Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** After each reasoning job, a company with autopilot on gets its campaign brief checked, accepted, given posters from a folder, published and turned on; a route compares our ads with theirs.

**Architecture:** New `gtm_crawler/meta_autopilot.py` called from `meta_apply.after_reasoning` before the optimizer; it reuses `meta_publish.publish`, `meta_run.activate`, `creatives.add`, `experiments.decide`. Comparison reads `campaigns.rows`.

**Tech Stack:** Python 3.12, SQLAlchemy Core, Alembic, FastAPI, httpx MockTransport tests.

**Spec:** `docs/superpowers/specs/2026-12-03-meta-autopilot-design.md`

## Global Constraints

- Autopilot refuses without `monthly_budget > 0` and `daily_cap > 0`; budget = `min(monthly_budget // 30, daily_cap)`.
- No new campaign while one of ours on that connection is ACTIVE.
- Never raises into the worker.
- No Claude/Anthropic attribution in commits.

## Review Focus

- Poster folder missing or empty → stop with a reason, nothing published.
- Brief whose every variant fails the copy check → stop with a reason, brief not accepted.
- A brief already published but left PAUSED → activated, not published again.
- Kill switch on → nothing written.
- Non-image files in the folder (`.txt`, `Thumbs.db`) → ignored.

---

### Task 1: Outcome promises dropped from ad copy

**Files:** Modify `gtm_crawler/adcopy.py` (OUTCOME regex, `check_variant`); Test `tests/test_adcopy.py`.

**Interfaces:** Produces `adcopy.OUTCOME: re.Pattern[str]`, `adcopy.promises(text: str) -> bool`.

- [ ] Test `test_variants_promising_outcomes_are_dropped`: `check_variant` returns None for headlines "90% Placement Rate", primary text "helps students secure visas and jobs", "job placement in Canada"; keeps "placement assistance".
- [ ] Implement; run `pytest tests/test_adcopy.py -q`; commit.

### Task 2: Settings and migration

**Files:** Create `gtm_crawler/db/migrations/versions/0038_meta_autopilot.py`; Modify `db/models.py` (MetaAdsSettings: `autopilot` bool default false, `poster_dir` text null, `monthly_budget` bigint default 0), `meta_run.py` (`AdsSettingsIn`, `SETTINGS_COLUMNS`).

- [ ] Test in `tests/test_meta_autopilot.py::test_settings_take_autopilot_fields`: PUT ads-settings with `{"autopilot": true, "poster_dir": "...", "monthly_budget": 1500000}` round-trips.
- [ ] Implement; run; commit with Task 3.

### Task 3: Autopilot

**Files:** Create `gtm_crawler/meta_autopilot.py`; Modify `gtm_crawler/meta_apply.py` (`after_reasoning` calls `run_company` first); Test `tests/test_meta_autopilot.py`.

**Interfaces:**
- `clean_brief(brief: dict) -> tuple[dict | None, list[str]]` — variants failing Meta limits/CTA/placeholder/OUTCOME dropped; reasons.
- `match_posters(names: list[str], files: list[str]) -> dict[str, str]` — ad set name → file name, most shared words, else rest in turn (cycling).
- `ingest(engine, raw, org, folder: Path) -> dict[str, int]` — file name → asset id; skips non-JPEG/PNG and digests already stored.
- `async run_company(engine, settings, org, transport=None, now=None) -> list[dict]` — per connection with autopilot: `{"connection_id", "recommendation_id", "steps": [...], "note"}`.

- [ ] Tests: full run (proposed brief → accepted by "autopilot", published, ACTIVE, `payload.autopilot.steps` = checked, accepted, posters, published, activated); no budget → note, no Meta call; ACTIVE campaign exists → note, nothing new; paused published → only activated; empty folder → note; all copy bad → note, status stays proposed; `match_posters` unit test.
- [ ] Implement; run `pytest tests/test_meta_autopilot.py tests/test_meta_apply.py -q`; commit.

### Task 4: Ours vs theirs

**Files:** Modify `gtm_crawler/meta_autopilot.py` (`compare`), `gtm_crawler/meta_run.py` (route `GET /v1/companies/{org}/integrations/{cid}/compare?days=90`); Test `tests/test_meta_autopilot.py`.

**Interfaces:** `compare(engine, org, connection_id, since: date) -> dict` with `ours`, `theirs`: `{spend, impressions, clicks, link_clicks, conversions, ctr, cpc, cost_per_conversion, campaigns}` and `currency`.

- [ ] Test: imported rows for campaign 100 (ours) and 555 (theirs) split and totalled; ratios None on zero denominators.
- [ ] Implement; run; commit.

### Task 5: Runbook, full suite

- [ ] `docs/meta-ads-run.md`: autopilot section. Full `pytest -q`, ruff, mypy on changed files. Commit.
