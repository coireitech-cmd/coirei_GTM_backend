# Voice of Customer Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task (user chose inline execution; subagents only for the one final review). Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `voc` job that collects customer reviews and forum posts about a company and its approved rivals, tags each as pain or praise on a closed aspect list, and serves cited pains, praise, openings and risks via API and the competitor report.

**Architecture:** `gtm_crawler/voice.py` gets items: import, search snippets, robots-allowed fetch, official feeds, storage and prune. `gtm_crawler/voc.py` makes sense of them: aspect lists, LLM tagging with a cache, aggregation, openings/risks, the job (`run_voice`) and its view. Items live in a new `voice_item` table, shared per party domain. The view is the job's `crawl_job.result["voice"]`.

**Tech Stack:** Python 3.11, SQLAlchemy 2 + Alembic, PostgreSQL, httpx, pydantic v2, FastAPI, Qwen3-8B through `extract.llm.PageReader`.

**Spec:** `docs/superpowers/specs/2026-11-27-voc-strategy-design.md` (Project 1).

## Global Constraints

- Run Python from the main checkout: `PY=/c/Users/rajde/Desktop/coireigtm/gtm-crawler/.venv/Scripts/python.exe`. Run from the worktree's `gtm-crawler/` with `PYTHONPATH=.`.
- Test DB is `GTM_TEST_DATABASE_URL=postgresql+psycopg://gtm:gtm@127.0.0.1:5432/gtm_crawler_test_voc` (create it once in `scraper10-postgres-1`). Run one pytest at a time; never run a single file while the full suite runs.
- Robots rule: a page robots.txt forbids (`RetrievalStatus.BLOCKED`), or one we could not check, gives only its search snippet. `search.contents(url)` is used only when our fetch `FAILED`. This is the same as `discovery._own_pages`.
- Never store reviewer or author names. Import ignores author columns.
- Every shown value uses the `pack.fact()` shape (`value`, `citations`, `status`, `note`). Nothing is estimated. Missing data is `unavailable(reason)`.
- Code with backslashes or non-ASCII goes in with the Edit/Write tools, never bash heredoc + python replace. That corrupted regexes before.
- Commits: conventional style, no Claude attribution or Co-Authored-By. No push without the user's OK.
- Each commit: `ruff check` + `ruff format --check` + `mypy` on the changed files.

## Review Focus

1. Search snippets from review sites often hold the vendor's own name and site text, not a customer's words. Items whose url host is the party's own domain must never be stored. Test: `test_search_items_never_keep_the_partys_own_pages`.
2. A rival with zero reviews must not show as "no pains". It shows `thin`, with the `unavailable` notes from each source. Test: `test_party_voice_thin_and_empty`.
3. The same review arrives from search, from a fetch and from an import. It is stored once (hash of normalised text) and counted once. Test: `test_store_items_dedupes_across_origins`.
4. The model returns a quote that is not in the item, or an aspect not on the list. The tag is dropped, never counted. Test: `test_tag_drops_unfaithful_quotes_and_off_list_aspects`.
5. The company has no approved rival, or no completed analysis. `POST …/voice` answers 409, and the job never starts. Test: `test_voice_api_needs_approved_competitors`.

---

### Task 1: Storage, settings, job kind

**Files:**
- Create: `gtm_crawler/db/migrations/versions/0031_voice.py`
- Modify: `gtm_crawler/db/models.py` (add `VoiceItem` after `SocialConnection`), `gtm_crawler/config.py` (add `VocSettings`, `Settings.voc`), `config.example.toml` (add a `[voc]` section after `[analysis]`)
- Test: `tests/test_voice.py`

**Interfaces:**
- Produces: `VoiceItem` model with columns `id BigInteger pk`, `party_domain Text index`, `source Text`, `origin Text` (CHECK in `search, fetch, feed, import`), `url Text null`, `posted_at timestamptz null`, `rating Float null`, `scale Float null`, `text Text`, `snippet Boolean default false`, `text_hash Text`, `import_id Text null`, `operator Text null`, `retrieved_at timestamptz server_default now()`. `UniqueConstraint("party_domain", "text_hash")`.
- Produces: `VocSettings(max_pages: int = 6, max_items_per_party: int = 200, max_tagged: int = 120, min_items: int = 10, places_api_key: Secret = Secret(""), places_endpoint: str = "https://places.googleapis.com/v1", timeout: float = 20.0, retention_days: int = 90, short_retention_days: int = 30)`. `__post_init__` calls `_secrets(self)` and `_require_positive(self, "voc")`, the same as `YoutubeSettings`. Env var `GTM__VOC__PLACES_API_KEY`.
- Migration 0031: revises `0030`. Drop and recreate `ck_crawl_job_kind` with `'voc'` added. Copy the exact pattern of `0028_competitor_analysis.py`, including the downgrade's `NOT VALID` recreate. Create `voice_item`.

- [ ] **Step 1: Write the failing tests**

```python
def test_voc_settings_defaults() -> None:
    v = VocSettings()
    assert (v.max_pages, v.max_items_per_party, v.max_tagged, v.min_items) == (6, 200, 120, 10)
    assert (v.retention_days, v.short_retention_days) == (90, 30)
    with pytest.raises(ValueError):
        VocSettings(max_pages=0)

def test_example_config_loads_voc() -> None:
    s = load_settings(Path("config.example.toml"), environ={})
    assert s.voc.max_pages == 6

@pytest.mark.db
def test_voc_job_kind_and_voice_item_unique(engine: Engine) -> None:
    # a crawl_job with kind 'voc' inserts; two voice_item rows with the same
    # (party_domain, text_hash) raise IntegrityError
```

- [ ] **Step 2: Run and see them fail.** `PYTHONPATH=. $PY -m pytest tests/test_voice.py -q`. Expected: ImportError `VocSettings`.
- [ ] **Step 3: Implement the model, settings, example section and migration** as in Interfaces.
- [ ] **Step 4: Run and see them pass.** Same command. Expected: 3 passed.
- [ ] **Step 5: Commit** `feat(voc): voice_item table, voc job kind, [voc] settings`.

---

### Task 2: Items: hash, store, load, import, prune

**Files:**
- Create: `gtm_crawler/voice.py`
- Modify: `gtm_crawler/market/runner.py` (`--import-reviews FILE`, beside `--import-posts`, with `--operator`); `gtm_crawler/cli.py` `prune()` (also calls `prune_items` and returns `voice_removed`)
- Test: `tests/test_voice.py`

**Interfaces:**
- Produces, in `voice.py`:
  - `Item = dict[str, Any]` keys: `party_domain, source, origin, url, posted_at (datetime|None), rating, scale, text, snippet (bool)`, and optional `import_id, operator`.
  - `text_hash(text: str) -> str`: sha256 hex of `" ".join(text.lower().split())`.
  - `store_items(engine: Engine, items: list[Item]) -> int`: insert, skip conflicts on `(party_domain, text_hash)`, return the number added. Cut `text` to `MAX_TEXT = 4000` chars.
  - `load_items(engine: Engine, domains: list[str], limit: int) -> dict[str, list[Item]]`: per domain, newest `retrieved_at` first, at most `limit`.
  - `class ReviewImportError(ValueError)`.
  - `import_reviews(engine: Engine, data: bytes, filename: str, operator: str) -> dict[str, Any]` returns `{"import_id", "reviews", "added"}`. A `.csv` name is read with `csv.DictReader`; anything else is JSON, either `{"reviews": [...]}` or a bare list. Row model (pydantic, `extra="ignore"`, so author or name columns are dropped): `domain: str`, `text: str (1..4000)`, `source: str | None`, `url: str | None`, `posted_at: date | None`, `rating: float | None (ge 0)`, `scale: float | None (gt 0)`. `source` defaults to the url's registrable domain, else `"import"`. `origin="import"`, `import_id=f"imp_{sha256(data)[:16]}"`. Reuse `social._domain` and `social.MAX_FILE_BYTES`. All-or-nothing: any invalid row raises and nothing is stored. An empty operator raises.
  - `SHORT_SOURCES = ("youtube.com", "google.com")`.
  - `prune_items(engine: Engine, days: int, short_days: int) -> int`: delete rows older than `days` by `retrieved_at`; for `source in SHORT_SOURCES`, older than `short_days`.

- [ ] **Step 1: Write the failing tests**

```python
def test_text_hash_ignores_case_and_spacing() -> None:
    assert text_hash("Great  tool\n") == text_hash("great tool")

@pytest.mark.db
def test_store_items_dedupes_across_origins(engine: Engine) -> None:
    d = f"dup-{uuid.uuid4().hex[:6]}.example"
    a = item(d, "Support never answers.", origin="search", snippet=True)
    b = item(d, "support never  answers.", origin="fetch")
    assert store_items(engine, [a, b]) == 1
    assert len(load_items(engine, [d], 50)[d]) == 1

@pytest.mark.db
def test_import_reviews_csv_drops_authors_and_is_idempotent(engine: Engine) -> None:
    data = b"domain,author,text,rating,scale,url\nacme.example,Jane Doe,Too pricey,2,5,https://www.g2.com/products/acme/reviews\n"
    got = import_reviews(engine, data, "g2.csv", "ops")
    assert got["reviews"] == 1 and got["added"] == 1
    assert import_reviews(engine, data, "g2.csv", "ops")["added"] == 0
    row = load_items(engine, ["acme.example"], 10)["acme.example"][0]
    assert row["source"] == "g2.com" and "Jane" not in json.dumps(row, default=str)

def test_import_reviews_rejects_bad_rows_whole(engine) -> None:
    # JSON list with one row missing text -> ReviewImportError, nothing stored
    # empty operator -> ReviewImportError

@pytest.mark.db
def test_prune_items_short_retention_for_api_sources(engine: Engine) -> None:
    # rows: g2.com 40 days old (kept at days=90), youtube.com 40 days old (removed at short_days=30),
    # g2.com 100 days old (removed); prune_items(engine, 90, 30) == 2
```

- [ ] **Step 2: Run them and see them fail.** Expected: ImportError.
- [ ] **Step 3: Implement** the `voice.py` functions above, the `--import-reviews` flag (print the result as JSON, exit 2 on `ReviewImportError`, mirroring `--import-posts` in `market/runner.py:257-273`), and the `prune` hook.
- [ ] **Step 4: Run and see them pass**, plus `tests/test_cli.py -q` (the prune output).
- [ ] **Step 5: Commit** `feat(voc): store, import and prune customer reviews`.

---

### Task 3: Search snippets and robots-allowed pages

**Files:**
- Modify: `gtm_crawler/voice.py`
- Test: `tests/test_voice.py`

**Interfaces:**
- Consumes: `reputation.REVIEW_SOURCES`, `reputation.about(url, title, name, domain)`, `reputation.from_text(text, url)`. Also `discovery._LoggedSearch` (`.search(query, n, include, family=...)`, `.contents(url)`), and `market.collect.Collector.collect(url, discovered_by)` → `.page: ParsedPage | None`, `.source.status: RetrievalStatus`.
- Produces:
  - `FORUMS = ("reddit.com", "quora.com", "news.ycombinator.com")`.
  - `queries(name: str) -> list[tuple[str, tuple[str, ...]]]`: `(f'"{name}" reviews', REVIEW_SOURCES)`, `(f'"{name}" complaints', REVIEW_SOURCES + FORUMS)`, `(f'"{name}"', FORUMS)`.
  - `passages(page: ParsedPage) -> list[str]`: text blocks 40–2000 chars long, not in a `nav`/`header`/`footer` region, with exact duplicates removed. A review site is third-party, so a block is kept as a candidate and the tagger's `neutral` filters the rest.
  - `async search_items(search: Any, collector: Any, name: str, domain: str, cfg: VocSettings) -> tuple[list[Item], list[str]]`: items plus notes.
    - For each query, `search.search(q, 10, include, family="voice")`. Keep results where `about(...)` holds and the host's registrable domain is not `domain`.
    - Each snippet becomes an item: `origin="search"`, `snippet=True`, with `rating`/`scale` from `from_text` when present.
    - For the first `cfg.max_pages` distinct result urls, call `collector.collect(url, "voice")`:
      - `FETCHED`: `passages(page)` become `origin="fetch"` items.
      - `FAILED`: `search.contents(url)` text, split on blank lines and run through the same length filter, becomes `origin="fetch"` items.
      - `BLOCKED` or otherwise: note `"{host}: robots.txt forbids reading it; snippet only"`.
    - `SearchError` gives the note `"search failed: ..."`. Search being `None` gives the note `"no search API key"`.
    - Items are capped at `cfg.max_items_per_party`.

- [ ] **Step 1: Write the failing tests** (fake search object and fake collector, no network)

```python
def test_search_items_never_keep_the_partys_own_pages() -> None:
    # results: https://acme.example/reviews (own), https://www.g2.com/products/acme/reviews,
    # https://www.g2.com/compare/acme-vs-globex (comparison) -> only the g2 product page kept

def test_blocked_page_gives_snippet_only_and_says_why() -> None:
    # collector returns BLOCKED for g2 url -> one item origin=search snippet=True,
    # search.contents never called, note contains "robots.txt forbids"

def test_failed_fetch_reads_provider_copy() -> None:
    # collector returns FAILED for trustpilot url -> contents() called once, its paragraphs
    # >= 40 chars become origin="fetch" items

def test_passages_skip_nav_and_short_blocks() -> None:
    # ParsedPage with nav block "Log in Sign up", a 20-char block, a 120-char review -> [the review]
```

- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement** `queries`, `passages`, `search_items`.
- [ ] **Step 4: Run them and see them pass.**
- [ ] **Step 5: Commit** `feat(voc): review snippets and robots-allowed review pages`.

---

### Task 4: Official feeds

**Files:**
- Modify: `gtm_crawler/voice.py`
- Test: `tests/test_voice.py`

**Interfaces:**
- Consumes: `marketing.youtube_videos(profile_url, settings.youtube, transport)` → a fact whose `value` holds video dicts with `url` `https://www.youtube.com/watch?v=ID`.
- Produces (each returns `(items, note | None)` and never raises for a network or HTTP error):
  - `app_id(urls: list[str]) -> str | None`: first `apps.apple.com/.../id(\d+)` in `urls`.
  - `async app_store_items(app: str, domain: str, cfg: VocSettings, transport) -> tuple[list[Item], str | None]`: GET `https://itunes.apple.com/rss/customerreviews/id={app}/sortby=mostrecent/json`. `feed.entry[]` gives `content.label` (text), `im:rating.label`, `updated.label`. Item fields: `source="apps.apple.com"`, `origin="feed"`, `scale=5`. The author is never read.
  - `async youtube_items(profile_url: str, domain: str, settings: Settings, transport) -> tuple[list[Item], str | None]`: for each video from `youtube_videos`, GET `{youtube.endpoint}/commentThreads` with params `part=snippet, videoId, maxResults=20, textFormat=plainText` and header `x-goog-api-key`. The text is `snippet.topLevelComment.snippet.textDisplay`, `posted_at` is `publishedAt`, `source="youtube.com"`, `origin="feed"`. Stop at `cfg.max_items_per_party`.
  - `async places_items(name: str, address: str, domain: str, cfg: VocSettings, transport) -> tuple[list[Item], str | None]`. No key gives `([], "no Places API key (GTM__VOC__PLACES_API_KEY)")`. Otherwise POST `{places_endpoint}/places:searchText` with body `{"textQuery": f"{name} {address}"}` and headers `X-Goog-Api-Key` and `X-Goog-FieldMask: places.reviews`. Take `places[0].reviews[]`: `text.text`, `rating`, `publishTime`, `scale=5`, `source="google.com"`, `origin="feed"`. Ignore `authorAttribution`.

- [ ] **Step 1: Write the failing tests** (httpx.MockTransport)

```python
def test_app_store_items_reads_rss_without_authors() -> None: ...
def test_youtube_items_reads_comment_threads_with_key_header() -> None: ...
def test_places_items_needs_key_and_never_keeps_author() -> None: ...
def test_feeds_say_why_on_http_error() -> None:  # 403 -> ([], "the ... answered 403")
```

- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them and see them pass.**
- [ ] **Step 5: Commit** `feat(voc): App Store, YouTube comment and Places review feeds`.

---

### Task 5: Aspect lists and tagging

**Files:**
- Create: `gtm_crawler/voc.py`
- Test: `tests/test_voc.py`

**Interfaces:**
- Consumes: `compare.theme_list(you)` and `compare.CONSUMER_THEMES`; `profile._json`; `PageReader.complete(system, user, max_tokens, reasoning_effort)`; `LlmPageResult` (cache rows `model="voice"`, `prompt_version=TAG_VERSION`); `voice.text_hash`.
- Produces:
  - `BUSINESS_ASPECTS: dict[str, str]` (name → hint) with keys exactly `price and value`, `ease of use`, `missing features`, `reliability and bugs`, `performance`, `support`, `onboarding and setup`, `integrations`, `security and compliance`, `billing and contract`, `quality`, `staff and service`.
  - `CONSUMER_ASPECTS: dict[str, str]` with keys exactly `price and value`, `quality`, `fit and size`, `delivery`, `returns and refunds`, `support`, `staff and service`, `ambience`, `ease of use`, `reliability and bugs`.
  - `aspect_list(you: dict[str, Any]) -> dict[str, str]`: `CONSUMER_ASPECTS` if `theme_list(you) is CONSUMER_THEMES`, else `BUSINESS_ASPECTS`.
  - `TAG_VERSION = "voice-tag-1"`; `TAG_SYSTEM` (format field `{aspects}`). The answer must be `{"tags": [{"e": "e1", "polarity": "pain|praise|neutral", "aspect": "...", "quote": "exact words"}]}`.
  - `tag(reader: PageReader, engine: Engine, items: list[Item], aspects: dict[str, str], max_tagged: int, settings: LlmSettings) -> dict[str, dict[str, str]]`, keyed by `text_hash(item["text"])`.
    - Cached answers are read first. The cache key is `sha256(text_hash + "|" + ",".join(aspects))`.
    - Uncached items go in batches of 20 lines `[e1] text[:240]`. On unusable JSON, retry once. On `LlmError`, return what was cached.
    - A tag is kept only if `polarity` is one of the three values, `aspect in aspects`, and `quote` is a case-insensitive substring of the item text. `neutral` needs no aspect or quote.
    - Valid answers are cached, and so are neutral ones.

- [ ] **Step 1: Write the failing tests**

```python
def test_aspect_list_follows_customer_type() -> None:
    b2c = {"business": {"customer_type": {"value": "b2c", "status": "found"}}}
    assert aspect_list(b2c) is CONSUMER_ASPECTS and aspect_list({}) is BUSINESS_ASPECTS
    assert {"price and value", "quality", "support", "staff and service"} <= set(CONSUMER_ASPECTS) & set(BUSINESS_ASPECTS)

@pytest.mark.db
def test_tag_drops_unfaithful_quotes_and_off_list_aspects(engine: Engine) -> None:
    # fake model: e1 pain/support/"never answers" (kept), e2 pain/support/"made up" (dropped),
    # e3 praise/"vibes" off-list (dropped)
    # second call with same items makes no model request (cache)
```

- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them and see them pass.**
- [ ] **Step 5: Commit** `feat(voc): closed aspect lists and cached pain/praise tagging`.

---

### Task 6: Aggregation, voice table, openings and risks

**Files:**
- Modify: `gtm_crawler/voc.py`
- Test: `tests/test_voc.py`

**Interfaces:**
- Produces (pure functions):
  - `party_voice(items: list[Item], tags: dict[str, dict[str, str]], aspects: dict[str, str], min_items: int, notes: list[str]) -> dict[str, Any]`, returning `{"aspects": fact|unavailable, "tagged": int, "items": int, "sources": list[str], "from": str|None, "to": str|None, "thin": bool, "notes": notes}`.
    - The `aspects` value: `{aspect: {"pain": n, "praise": n, "pain_share": float, "praise_share": float, "quotes": [{"quote", "polarity"}]}}`, sorted by `pain + praise` descending.
    - Shares are taken over tagged non-neutral items and rounded to 2 places.
    - Each aspect keeps up to 3 quotes, newest first. Citations are `cite(url or source, quote)`.
    - `thin` is `tagged < min_items`. Zero tagged items gives `aspects = unavailable("no customer reviews found: " + "; ".join(notes))`.
  - `OPEN_SHARE = 0.2`, `LOW_SHARE = 0.1`.
  - `openings_and_risks(parties: dict[str, dict[str, Any]], you: str = "you") -> tuple[list[dict], list[dict]]`.
    - An opening is `{"aspect", "rivals": [names], "why"}`: some rival's `pain_share >= OPEN_SHARE` while your `pain_share < LOW_SHARE`, or you are thin or unknown on that aspect.
    - A risk is `{"aspect", "rivals", "why"}`: your `pain_share >= OPEN_SHARE` while a rival's `praise_share >= OPEN_SHARE`.
    - A thin party's aspects count in openings and risks only with the label `"thin"` in `why`.
  - `voice_table(parties: dict[str, dict[str, Any]], aspects: dict[str, str]) -> dict[str, Any]` returns `{"columns": ["you", *rivals], "rows": {aspect: {party: fact|None}}}`, with the same column order as `compare.pricing_table`.

- [ ] **Step 1: Write the failing tests**

```python
def test_party_voice_counts_shares_and_quotes() -> None: ...
def test_party_voice_thin_and_empty() -> None:
    v = party_voice([], {}, BUSINESS_ASPECTS, 10, ["g2.com: robots.txt forbids reading it; snippet only"])
    assert v["thin"] and v["aspects"]["status"] == "unavailable" and "robots" in v["aspects"]["note"]
def test_openings_and_risks() -> None:
    # rival pain_share support 0.4, you 0.0 -> opening "support"; you pain price 0.3, rival praise price 0.25 -> risk "price and value"
def test_voice_table_columns_you_first() -> None: ...
```

- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them and see them pass.**
- [ ] **Step 5: Commit** `feat(voc): pains and praise per party, openings and risks`.

---

### Task 7: The voc job, routes, worker message

**Files:**
- Modify: `gtm_crawler/voc.py` (`run_voice`, `voice_view`), `gtm_crawler/pipeline.py` (dispatch next to `analysis` at :191; add `"voice"` to `job_result` keep at :126), `gtm_crawler/worker.py:239-240` (the failure text becomes `site crawl failed` only for `kind` crawl/refresh, otherwise `f"{job.kind} failed: {reason}"`), `gtm_crawler/api.py` (routes after `get_rival`)
- Test: `tests/test_voc.py`

**Interfaces:**
- Consumes: `analysis._latest`, `analysis._rows`, `analysis.you_pack`, `analysis._own_domain`, `analysis.approved_count`, `analysis.choose_rivals`, `discovery.competitors_view`, `discovery._LoggedSearch`, `discovery._LoggedCollector`, `search.make_search`, and everything from Tasks 2–6.
- Produces:
  - `async run_voice(engine, settings, job, owner, stage, stop=None, transport=None, search_transport=None) -> dict[str, Any]`. Stages: `parties → collect → tag → aggregate → done`, then `set_stage(..., FINALIZING)` as `run_analysis` does.
    - Parties: `"you"` (domain `_own_domain`, name from `you_pack` `business.name`, address from `business.headquarters`) plus each approved rival, with its name and domain. Channel profiles come from the latest completed analysis pack (`channels.profiles.value`) when one exists.
    - Collect, per party: `search_items`; `app_store_items` when `app_id` finds an id in that party's search result urls; `youtube_items` when the profiles have `YouTube`; `places_items` when `business.customer_type` is b2c and an address is known. Then `store_items`, then `load_items(..., cfg.max_items_per_party)`. That includes imported rows.
    - No model configured (`not settings.llm.model`): every party's `aspects` is `unavailable(NO_MODEL)`.
    - `out["voice"] = {"parties": {key: party_voice}, "names": {key: name}, "voice_table", "openings", "risks", "aspects": list(aspects)}`.
    - A stop mid-collect sets `out["job_status"] = PAUSED`, matching analysis.
  - `voice_view(engine, organization_id) -> dict[str, Any]` returns `{"company_id", "job": latest voc job {job_id, status, stage} | None, "voiced_by_job", **result["voice"] or {}}`.
  - Routes:
    - `POST /v1/companies/{company_id}/voice`: 202 `view(refresh(company_id, "voc").id)`; 409 `"approve at least one competitor first"` when `approved_count == 0`; tag `Competitors`.
    - `GET /v1/companies/{company_id}/voice`: `jsonable_encoder(voice_view(...))`.
    - Docstrings follow the `post_analyse` style, including that an unfinished job of any kind is returned instead.

- [ ] **Step 1: Write the failing tests** (reuse `tests/test_analysis.py` helpers `discovered`, `run`, and `disc.exa`. Add a fake search route returning a g2 snippet about Globex, a fake site where g2 robots disallows `/`, and a fake model answering the voice tag system)

```python
@pytest.mark.db
def test_voice_api_needs_approved_competitors(engine, tmp_path) -> None:
    # crawled company with no discovery -> POST .../voice == 409

@pytest.mark.db
def test_voc_job_collects_tags_and_serves_view(engine, tmp_path, monkeypatch) -> None:
    # discovered(...), POST .../voice 202 kind == "voc", run(...) == "COMPLETED"
    # GET .../voice: parties has "you" and "globex.example"; globex aspects support pain 1;
    # g2 page note says robots forbids; voice_table columns[0] == "you"; job result kept "voice"

def test_worker_failure_text_names_the_job_kind() -> None:
    # unit: the helper that builds the error text gives "voc failed: ..." for kind voc
```

- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.** Extract the worker error text into `failure_text(kind: str, out: dict) -> str` in `worker.py` so it can be tested.
- [ ] **Step 4: Run them and see them pass**, then `tests/test_analysis.py -q`.
- [ ] **Step 5: Commit** `feat(voc): voc job and /voice routes`.

---

### Task 8: Report section and README

**Files:**
- Modify: `scripts/competitor_analysis_report.py`, adding `voice(v: dict) -> str` and an `<h2>G · Voice of customer</h2>` after F in `render()`. `render(view, rivals, voice: dict | None = None)`; `main()` passes `data.get("voice")` from its input JSON (the caller saves the `GET …/voice` body under `"voice"`). Modify `README.md`, adding the VoC routes and `--import-reviews` beside the competitor-analysis routes.
- Test: `tests/test_competitor_analysis_report.py`.

**Interfaces:**
- Consumes: the `voice_view` shape from Task 7.
- Section content:
  - Per party, the top 5 aspects with pain/praise counts and one quote each, plus the source list and date range.
  - A thin badge, and the `unavailable` notes.
  - The openings and risks lists.
  - The disclosure line: "Reviews from public review sites, forums, official feeds and operator imports; robots-blocked sites contribute search snippets only."

- [ ] **Step 1: Write the failing test.** `render(view, rivals, voice)` contains `"G · Voice of customer"`, an opening's aspect, and `"snippet only"` when a note says so. With `voice=None` it renders `"not collected"`.
- [ ] **Step 2: Run and see it fail.**
- [ ] **Step 3: Implement.** Escape with the script's own `esc()`.
- [ ] **Step 4: Run and see it pass.**
- [ ] **Step 5: Commit** `feat(voc): voice of customer section in the competitor report`.

---

### Task 9: Whole-branch verification and review

- [ ] **Step 1:** Run the full suite alone. `GTM_TEST_DATABASE_URL=... PYTHONPATH=. $PY -m pytest -q`. Expected: all pass (the baseline was 1614 pass / 9 skip plus the new tests).
- [ ] **Step 2:** Run `ruff check gtm_crawler tests scripts` and `mypy gtm_crawler`. Expected: clean.
- [ ] **Step 3:** Dispatch one fresh code-review subagent on `git diff feat/social-intel...HEAD`. Fix the important findings with tests and commit.
- [ ] **Step 4:** Live eval, only if the user has added `GTM__SEARCH__TAVILY_API_KEY`. Run 5 companies (HubSpot, Allbirds, Tartine, iTechPanda, Hypelead) on `gtm_crawler_discovery_e2e`, starting from their latest analysis. Check Ollama is on GPU first. Write the reports to `reports/voc-eval-2026-11-27/`. Without the key, report that the eval is blocked.
- [ ] **Step 5:** Update the memory file `voc-strategy-engine.md` with the status. Ask the user before any push or PR.
