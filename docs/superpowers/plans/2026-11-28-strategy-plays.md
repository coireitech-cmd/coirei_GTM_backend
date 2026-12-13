# Strategy Plays Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The strategy's plan part becomes the offer plus up to 3 ranked, actionable plays, each with a draft ready to send on its channel.

**Architecture:**
- New module `gtm_crawler/strategy_plays.py`, which holds the pure checks, outline and play validation, prompts and `write_plan`.
- `strategy.run_strategy` calls `write_plan` for the plan part, imported lazily inside the function to avoid a circular import.
- Two stages:
  1. One outline call writes the offer and play outlines. Each outline picks who, pain and channel from what parts 1–3 kept.
  2. One call per kept outline writes its steps and draft.

**Tech Stack:** Python 3.11, SQLAlchemy, httpx, pytest; the local Qwen3-8B model through `extract.llm.PageReader`.

**Spec:** `docs/superpowers/specs/2026-11-28-strategy-plays-design.md`. It amends Project 2 of `docs/superpowers/specs/2026-11-27-voc-strategy-design.md`.

## Global Constraints

- At most 3 plays, ranked by outline order; `rank` is renumbered 1..n after drops.
- Play fields: `rank, segment, pain, whose, message, channel, kpi, measure, baseline?, first_step, days_30, days_60, days_90, draft, facts, status: "inferred", note`.
- Draft formats by channel:
  - `email` (`subject`, `body`): email, outbound, cold.
  - `post` (`body`): LinkedIn, X/Twitter, Instagram, Facebook, TikTok, YouTube, and the default.
  - `landing` (`headline`, `subhead`): website, landing, blog, SEO.
  - `message` (`body`): WhatsApp, DM, SMS, Messenger.
- Word limits:
  - email body 150, post body 120, message body 60;
  - subject 12, headline 15, subhead 30.
  - A field over its limit is dropped, never truncated.
- Placeholders: only `{first_name}` and `{company}`. Any other `{…}` drops the field.
- Claim words: free, trial, guarantee, guaranteed, discount, `% off`, refund, money-back, award, certified, rated, `#1`, best, cheapest, fastest. A field using one needs a cited fact whose text holds it.
- A quoted passage of 4 or more words in a draft must appear word for word in a cited fact.
- An email, URL or phone number in a draft must occur in a cited fact's text or citation `url`. The company's own citation hosts are always allowed.
- Observation check: a step is dropped when it opens with a party's name or "Competitors"/"Rivals".
- All eval-1 rules stay on every play field:
  - an id written in the text counts as cited and is taken out (`_unquote`);
  - no number the play's facts lack (`numbers`);
  - no `FORBIDDEN` word;
  - a rival named in a draft must be among the play's facts' parties.
- A play without a `first_step` after validation is dropped. A play with no draft keeps `note: "no draft was backed by the facts"`.
- Plan note when no play is kept: `"no play was backed by the facts"`.
- `PROMPT_VERSION = "strategy-4"`. Each call is cached by its prompt only when at least one field of its answer survives.
- KPIs carry no numeric goal. Nothing on ad spend, reach or performance.
- Never add a Co-Authored-By trailer or any Claude/Anthropic mention to commits.
- Run one pytest command at a time. Never run a test file while the full suite runs. Interpreter: `/c/Users/rajde/Desktop/coireigtm/gtm-crawler/.venv/Scripts/python.exe`, run from the worktree's `gtm-crawler/`.
- Lint gate: `ruff check`, `ruff format --check` on changed files, and `mypy gtm_crawler scripts/strategy_report.py`. The codebase uses `# fmt: skip` on hand-wrapped statements; keep that style.

## Review Focus

1. **A company with no customer voice, or only thin voice.** Plays still come, with `pain`/`whose` null; they are not dropped. (Task 2 test.)
2. **The ICP part unavailable** (no own target customer). No play, the offer kept, and the plan note says why. (Task 4 test.)
3. **A draft that names a rival not in the play's facts, or states a price the facts lack.** That field drops; the play stays. (Task 3 test.)
4. **The model returns `plays` as a dict, `pain: "none"`, or the same segment twice.** Shapes are tolerated, `"none"`/empty pain counts as null, and duplicates are kept once. (Task 2 test.)
5. **A draft over its word limit, or with `{name}`.** That field drops, never truncated. (Task 3 test.)

---

### Task 1: Pure draft and step checks

**Files:**
- Create: `gtm_crawler/strategy_plays.py`
- Test: `tests/test_strategy_plays.py`

**Interfaces:**
- Consumes: `strategy.numbers`, `strategy._unquote`, `market.ads.FORBIDDEN`.
- Produces:
  - `FORMATS: dict[str, tuple[str, ...]]` = `{"email": ("subject","body"), "post": ("body",), "landing": ("headline","subhead"), "message": ("body",)}`
  - `LIMITS: dict[str, int]`
  - `draft_format(channel: str) -> str`
  - `claims_ok(text: str, facts: list[Fact]) -> bool`
  - `quotes_ok(text: str, facts: list[Fact]) -> bool`
  - `contacts_ok(text: str, facts: list[Fact], own_hosts: set[str]) -> bool`
  - `placeholders_ok(text: str) -> bool`
  - `observation(text: str, names: set[str]) -> bool`
  - `field_ok(text: str, facts: list[Fact], rivals: set[str], own_hosts: set[str]) -> bool`: the number, forbidden, claim, quote, contact, placeholder and rival-name checks together. `rivals` holds the casefolded names of competitors not among `facts`' parties.

- [ ] **Step 1: Write the failing tests** in `tests/test_strategy_plays.py`. Build facts with the `fact()` helper from `tests/test_strategy_write.py`.

```python
def test_draft_format_by_channel() -> None:
    assert [draft_format(c) for c in ("Cold email", "LinkedIn", "X (formerly Twitter)",
            "Landing page", "Website", "WhatsApp", "Instagram DM", "Podcast")] == [
        "email", "post", "post", "landing", "landing", "message", "message", "post"]

def test_claims_need_a_fact_that_says_them() -> None:
    facts = [fact("f1", "Acme · pricing: free plan; 14-day trial")]
    assert claims_ok("Start on the free plan", facts)
    assert claims_ok("Try the 14-day trial", facts)
    assert not claims_ok("Money-back guarantee", facts)
    assert not claims_ok("The best CRM for shops", facts)
    assert not claims_ok("20% off this month", facts)

def test_quotes_contacts_and_placeholders() -> None:
    facts = [fact("f1", 'Acme · testimonial: "saved us ten hours a week" — mail hi@acme.io')]
    assert quotes_ok('As one shop said, "saved us ten hours a week".', facts)
    assert not quotes_ok('"Doubled our sales in a month" says a shop.', facts)
    assert contacts_ok("Write to hi@acme.io", facts, set())
    assert not contacts_ok("Call +1 415 555 0100", facts, set())
    assert contacts_ok("See https://acme.io/pricing", facts, {"acme.io"})
    assert not contacts_ok("See https://other.example", facts, {"acme.io"})
    assert placeholders_ok("Hi {first_name}, {company} sells shoes")
    assert not placeholders_ok("Hi {name}")

def test_a_step_that_describes_a_rival_is_an_observation() -> None:
    names = {"nike", "acme"}
    assert observation("Nike posts films weekly", names)
    assert observation("Competitors are active on YouTube", names)
    assert not observation("Publish a fitting guide on YouTube", names)
```

- [ ] **Step 2: Run them and see them fail.** `python -m pytest tests/test_strategy_plays.py -q`. Expected: ImportError (no module).

- [ ] **Step 3: Implement the functions in `gtm_crawler/strategy_plays.py`.**
  - Matching is casefolded throughout.
  - `claims_ok`: each claim word found in `text` must occur in some fact's text.
  - `quotes_ok`: each `"…"` or `“…”` span of 4 or more words must be a substring of some fact's text.
  - `contacts_ok`: covers emails (`\S+@\S+\.\w+`), URLs (`https?://` or `www.`) and phones (`\+?\d[\d\s().-]{7,}\d`).
    - A URL's host passes when it is in `own_hosts` or the URL occurs in a fact's text or citation urls.
    - An email or phone passes when it occurs in a fact's text.
  - `observation`: the first word(s) match a name in `names`, or "competitors"/"rivals".

- [ ] **Step 4: Run the tests and see them pass.**

- [ ] **Step 5: Commit** with message `feat(strategy): checks for play steps and drafts`.

---

### Task 2: Play outlines picked from parts 1–3

**Files:**
- Modify: `gtm_crawler/strategy_plays.py`
- Test: `tests/test_strategy_plays.py`

**Interfaces:**
- Consumes:
  - Task 1's checks;
  - `strategy.validate` (for `offer`) and `strategy.SCHEMA`, where `SCHEMA["plan"]` becomes `{"offer": ()}` in Task 4;
  - kept parts as `run_strategy` builds them: `parts["icp"]["segments"|"personas"|"lead_pains"]` and `parts["channels"]["channels"|"content"]`, each a list of items with `facts`.
- Produces:
  - `MAX_PLAYS = 3`
  - `choices(parts: dict[str, Any]) -> dict[str, list[dict[str, Any]]]`: the kept `who` items (segments, then personas), `pains` (lead_pains) and `channels` (channels, then content), each item once. Every item has `label` (the segment, role, aspect or channel string) plus the original item.
  - `outline_prompt(choices, facts) -> tuple[str, str]`: system and user. The user lists the facts as `[fN] text` and then the choices as `who: …`, `pain: …`, `channel: …`, with each item's text.
  - `validate_outlines(answer: Any, choices, allowed: dict[str, Fact]) -> tuple[list[dict[str, Any]], int]`: the kept outlines and how many dropped.
    - Each outline is `{segment, pain, whose, message, channel, kpi, measure, baseline?, facts}`.
    - `segment` must equal (casefolded) a `who` label. `pain` is a `pains` label (aspect or text) or null; `"none"`, `""` and `"n/a"` count as null. `channel` is a `channels` label; when `choices["channels"]` is empty, any channel a cited fact's text names.
    - `whose` is copied from the pain item. `facts` is the outline's cited ids plus the picked items' facts, in order, once each.
    - `message`, `kpi`, `measure` and `baseline` pass `strategy.numbers` and `FORBIDDEN`. A bad baseline is dropped on its own.
    - Duplicate (segment, channel) pairs are kept once. At most `MAX_PLAYS`.

- [ ] **Step 1: Write the failing tests.**

```python
def test_outlines_pick_who_pain_and_channel_from_the_kept_parts() -> None:
    # who must be a kept segment; pain a kept lead pain (whose copied); channel a kept channel
    ...
    plays, dropped = validate_outlines({"plays": [
        {"segment": "SMB shops", "pain": "support", "channel": "LinkedIn",
         "message": "Setup in a day", "kpi": "demo requests", "measure": "requests a week",
         "facts": ["f1"]},
        {"segment": "Enterprises", "pain": None, "channel": "LinkedIn", ...},  # not kept: drop
        {"segment": "SMB shops", "pain": "price", ...},                         # not kept pain: drop
    ]}, ch, allowed)
    assert [(p["segment"], p["pain"], p["whose"]) for p in plays] == [("SMB shops", "support", ["On"])]
    assert dropped == 2 and set(plays[0]["facts"]) >= {"f1", *segment_item["facts"]}

def test_a_play_needs_no_customer_voice() -> None:
    # no lead pains kept: pain "none" and null both give pain None, whose None
    ...

def test_outline_shapes_dedupe_and_cap() -> None:
    # plays given as a dict {"1": {...}}; the same segment+channel twice kept once; 5 outlines capped at 3
    ...
```

The implementer fills in the elided setup with `fact()`, building kept-part items as `{"segment": "SMB shops", "text": "…", "facts": ["f2"], "status": "inferred"}`.

- [ ] **Step 2: Run them; they fail.**
- [ ] **Step 3: Implement `choices`, `outline_prompt` and `validate_outlines`.**
  - The outline prompt's task reads: `"Write the offer against rivals' plans and trials, and up to 3 plays, the strongest first. A play is one motion to start this week: who (one of the listed who), the pain to lead with (one of the listed pains, or null), the message, the channel (one of the listed channels), a KPI and how to measure it."`
  - It is followed by `strategy.RULES`, `strategy.WORDS`, `strategy.UNCONFIRMED`, `strategy.KPI_RULE` and the JSON shape.
- [ ] **Step 4: Run the tests; they pass.**
- [ ] **Step 5: Commit** with message `feat(strategy): play outlines picked from the kept segments, pains and channels`.

---

### Task 3: A play's steps and draft

**Files:**
- Modify: `gtm_crawler/strategy_plays.py`
- Test: `tests/test_strategy_plays.py`

**Interfaces:**
- Consumes: Tasks 1–2.
- Produces:
  - `play_prompt(outline: dict[str, Any], facts: list[Fact]) -> tuple[str, str]`
    - `facts` are the outline's facts plus every positioning fact of the company's own (party `you`, `"positioning"` in parts, not a signal).
    - The system asks for `{"first_step","days_30","days_60","days_90","draft":{fields of draft_format(channel)}}`, with these rules:
      - "Each step starts with what to do (Email…, Publish…, Add…)."
      - "first_step is for this week."
      - "The draft is ready to send on the channel; use only {first_name} and {company} as placeholders; claim only what a fact says."
      - plus `strategy.RULES`, `strategy.WORDS`, `strategy.UNCONFIRMED` and the format's word limits.
  - `validate_play(answer: Any, outline: dict[str, Any], allowed: dict[str, Fact], rivals: set[str], own_hosts: set[str], names: set[str]) -> tuple[dict[str, Any] | None, int]`
    - It returns the full play (outline fields plus steps, `draft`, `status: "inferred"`, `note`) or None when no `first_step` survives, and the number of dropped fields.
    - Steps are checked with `field_ok` and `observation`. A dropped step becomes null.
    - Draft fields are checked with `field_ok`, plus the word limit and a non-empty string. A draft missing any required field of its format becomes `None`, with `note = "no draft was backed by the facts"`.
    - Ids the model cites in the answer (a `facts` list, or inline ids) must be in `allowed`; they are added to the play's `facts`, otherwise that field drops.

- [ ] **Step 1: Write the failing tests.**

```python
def test_a_play_keeps_good_steps_and_drops_bad_fields() -> None:
    # first_step ok; days_30 opens "Nike posts…" (observation) -> null;
    # days_60 sets "Sign 50 shops" (50 in no fact) -> null; draft email ok
    play, dropped = validate_play(answer, outline, allowed, set(), {"acme.io"}, {"nike", "acme"})
    assert play["first_step"].startswith("Email") and play["days_30"] is None and play["days_60"] is None
    assert play["draft"]["format"] == "email" and set(play["draft"]) == {"format", "subject", "body"}
    assert dropped == 2 and play["note"] is None

def test_a_draft_that_claims_too_much_is_dropped_not_cut() -> None:
    # body names Zoho (a rival not in the play's facts), or "{name}", or is 200 words, or "best"
    # -> draft None, note "no draft was backed by the facts"; the play stays
    ...

def test_a_play_without_a_first_step_is_dropped() -> None:
    assert validate_play({"first_step": "Rivals post daily", ...}, ...)[0] is None
```

- [ ] **Step 2: Run them; they fail.**
- [ ] **Step 3: Implement `play_prompt` and `validate_play`.**
- [ ] **Step 4: Run the tests; they pass.**
- [ ] **Step 5: Commit** with message `feat(strategy): a play's steps and its ready-to-send draft`.

---

### Task 4: `write_plan` wired into the strategy job

**Files:**
- Modify: `gtm_crawler/strategy_plays.py`, `gtm_crawler/strategy.py`, `gtm_crawler/api.py` (the `get_strategy` docstring)
- Test: `tests/test_strategy_plays.py`, `tests/test_strategy.py` (the `strategy_model` mock and e2e assertions), `tests/test_strategy_write.py` (plan-shape tests)

**Interfaces:**
- Consumes: Tasks 1–3; `strategy._cached`, `strategy._store`, `strategy._ask`, `strategy._plan_facts`, `strategy._unavailable`, `strategy.MODEL_DOWN`, `strategy.NO_MODEL`, `strategy.NO_ANSWER`.
- Produces:
  - `write_plan(reader: PageReader | None, engine: Engine, facts: list[Fact], parts: dict[str, Any], settings: LlmSettings) -> dict[str, Any]`, returning `{status, note, dropped, offer, plays}`.
  - `strategy.SCHEMA["plan"] = {"offer": ()}`.
  - `PROMPT_VERSION = "strategy-4"`.
  - `NO_STEP` is removed, and `NO_PLAY = "no play was backed by the facts"` is added in `strategy_plays`.
  - `_ask` takes an optional `lists: tuple[str, ...]`, defaulting to `tuple(SCHEMA[part])`; the outline call passes `("offer", "plays")`.

- [ ] **Step 1: Write the failing tests.**
  - `test_write_plan_outlines_then_one_call_per_play` (db). A `FakeModel` answers the outline (2 plays), then play 1 and play 2.
    - Expect 3 requests, `[p["rank"] for p in got["plays"]] == [1, 2]`, and a 4th `write_plan` with a fresh `FakeModel()` asking nothing (cached).
  - `test_write_plan_without_segments_keeps_the_offer_and_says_why` (db). With the icp part unavailable:
    - the outline is not asked for plays;
    - the plan has `offer` and `plays == []`, and `note == "no play was backed by the facts"`.
  - `test_write_plan_stops_asking_after_the_model_fails` (db). The outline answers; the first play call returns 400.
    - No further play call is made, and `note == "the model was unavailable"`.
  - In `tests/test_strategy.py`, `strategy_model` answers the outline call (its system holds the outline task) with one play that picks the kept labels it finds in the user text, and the play call with a valid email draft.
    - The e2e assertion for `plan` checks `body["parts"]["plan"]["plays"][0]["draft"]["format"]`.
- [ ] **Step 2: Run them; they fail.**
- [ ] **Step 3: Implement `write_plan`, and replace the plan branch in `run_strategy`** with `from .strategy_plays import write_plan` called lazily.
  - Cache each call as `write_part` does: only if something survives.
  - After the first `LlmError`, ask nothing more.
  - `rivals` is the names of every non-you party in `facts`. `own_hosts` is the hosts of party-you citation urls (`urllib.parse.urlsplit`). `names` is every party's name, casefolded.
  - Update the `get_strategy` docstring: `plan` holds `offer` and `plays`, and describe a play's fields.
- [ ] **Step 4: Run `tests/test_strategy_plays.py`, then `tests/test_strategy.py`, then `tests/test_strategy_write.py`, one at a time; all pass.**
- [ ] **Step 5: Commit** with message `feat(strategy): the plan is the offer and up to three plays`.

---

### Task 5: Report leads with the plays

**Files:**
- Modify: `scripts/strategy_report.py`
- Test: `tests/test_strategy_report.py`

**Interfaces:**
- Consumes: the plan shape from Task 4.
- Produces: `render(body)` with a "Your plays" section first.
  - Each play shows: rank, who, pain with "customers of …" (or "no customer voice yet"), message, channel, "This week: first_step", days 30/60/90 (skipping nulls), the KPI line (as `kpi()`), the draft in `<pre class=draft>` (subject or headline first), footnotes and chips.
  - Then the Offer, Positioning, Ideal customer and Channels, then the Facts. `PARTS["plan"]` keeps only `offer`.

- [ ] **Step 1: Write the failing tests:**
  - `test_render_leads_with_plays_and_their_drafts`: "Your plays" is before "Positioning", the subject and body are inside `<pre class=draft>`, "This week:" is present, and a null step is not rendered.
  - `test_a_play_without_voice_says_so`.
  - Update `BODY["parts"]["plan"]` to the new shape.
- [ ] **Step 2: Run; they fail.**
- [ ] **Step 3: Implement**, escaping every field.
- [ ] **Step 4: Run; they pass.**
- [ ] **Step 5: Commit** with message `feat(strategy): the report leads with the plays and their drafts`.

---

### Task 6: Verify and live eval (controller)

- [ ] Run the lint gate, then the full suite, alone. Expected: all pass.
- [ ] With Ollama up and nothing else running, run the eval harness (scratchpad `strategy_eval.py`) with `EVAL_RUN=run2` for 910 562 690 555 879.
- [ ] Review each play by hand with `review.py run2/<domain>`: could the customer do it on Monday, and is every claim in its draft true? Record the findings in the workspace `eval-findings.md` under "run 2".
