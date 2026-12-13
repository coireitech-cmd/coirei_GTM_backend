# Strategy plays: an actionable plan with ready-to-send drafts

Amends Project 2 of `2026-11-27-voc-strategy-design.md` (the strategy engine, `feat/strategy-engine`).

## Intent

User, 2026-11-28: "the GTM strategy should be an actionable strategy for the user so that we can drive up their revenue and outreach."

Live eval 1 (5 companies, `strategy-2`) fell short of that:
- Most items described the market ("HubSpot maintains a professional presence") instead of saying what to do.
- Positioning restated the company's own profile.
- The 30/60/90 plan had 0–1 steps per company. The model set invented targets in every step, and the validator dropped them.

The user asked for all three of these:
- A. ranked plays;
- B. ready-to-send drafts;
- C. named prospects.

C is its own project, with a new search source and its own privacy rules, and is brainstormed after this one. This doc covers A and B. The user handed the "how" to me ("pick the best one"); the calls below are mine.

## Goals

- The plan part becomes **the offer plus up to 3 ranked plays**. A play is one motion the customer can start this week. It has:
  - **who**: a segment from the company's own facts;
  - **pain**: the customer pain to lead with, with `whose` customers said it, as lead_pains has;
  - **message**: what to say;
  - **channel**: where to say it;
  - **first_step**: one concrete action for this week;
  - **days_30, days_60, days_90**: one step each;
  - **kpi + measure (+ baseline when a cited fact states one)**;
  - **draft**: copy ready to send on that channel.
- **Draft formats**, chosen by the play's channel:
  - email: `subject` + `body`, at most about 120 words;
  - LinkedIn, X, Instagram or Facebook post: `body`;
  - website or landing page: `headline` + `subhead`;
  - WhatsApp or DM: a short `body`.
- **Placeholders:** a draft may use only `{first_name}` and `{company}`. They are filled by whoever sends it.
- **Report:** "Your plays" leads, before positioning. Each play shows its draft in a copy box. Positioning, ICP and channels stay, as the analysis the plays rest on.

## Non-goals

- Named prospects (project C, next).
- Sending anything: we write drafts, and the customer sends them.
- A/B variants and translations.
- Numeric goals (unchanged: the customer sets targets).

## Anti-goals (a failure even if it works)

- A draft that claims what no cited fact says. That includes a number, a rival, a proof point, a guarantee, a discount, a testimonial or a customer name.
- A draft that could be sent by any company: generic copy.
- A play that is an observation ("Competitors are active on YouTube") instead of an action.
- Any person's name, email or phone in a draft or a play. The placeholders are the only names allowed.
- Ad spend, reach or performance language (`ads.FORBIDDEN`, unchanged).

## Constraints

- The model is local Qwen3-8B. Large JSON answers lose most items to the validator, so each call must stay small.
- A run now takes 1.7–3.4 minutes per company. Plays may add about 1–2 minutes.
- All eval-1 validator rules stay and apply to plays and drafts:
  - every item cites facts it was given;
  - an id written in the text counts as cited and is taken out;
  - no number its cited facts lack;
  - a named rival must be a cited competitor;
  - what speaks for the company rests on a fact of its own;
  - nothing rests on thin voice alone;
  - FORBIDDEN words are dropped.

## Approaches

1. **One plan call writes the offer, the plays and the drafts.** This is the fewest calls. But the answer is large (3 plays × about 12 fields), and eval 1 showed the 8B model loses whole steps in big answers. One bad field drops a whole play.
2. **Two stages (picked).**
   - Call 1 writes the offer and up to 3 play outlines: who, pain, message, channel, kpi, measure, baseline.
   - Then one call per kept outline writes its first_step, days_30/60/90 and draft, from the outline plus the outline's cited facts and the company's own positioning facts.
   - Each answer is small. A dropped draft or step leaves the play standing, with a note. The ranking comes from call 1.
   - Cost: 3 more calls, about 1 minute.
3. **Code builds the outlines** (each top ICP segment paired with the top channel), and the model writes only steps and drafts. This is predictable, but no fact links a segment to a channel, so the pairing would be a guess made by code. It also puts the 8B model's judgment where it adds the least.

## Design

**Data.** `parts.plan` becomes:
```
{status, note, dropped,
 offer: [item],
 plays: [{rank, segment, pain, whose, message, channel, kpi, measure, baseline?,
          first_step, days_30, days_60, days_90,
          draft: {format, subject?, headline?, subhead?, body?},
          facts, status: "inferred", note?}]}
```
- The part-level `days_30/60/90` lists go away.
- `rank` is the outline order, from 1 to 3.
- `whose` is computed by code from the pain's voice facts, as lead_pains does.

**Validation.**
- **Outline:** it is kept only if:
  - its `segment` rests on a fact of the company's own;
  - its `pain` rests on customer voice that is not thin alone;
  - its message, kpi and measure pass the number and forbidden checks.

  An outline that fails is dropped and counted.
- **Steps and draft:** each step and each draft field is checked against the facts cited across the play. Numbers, rivals, forbidden words, placeholders and the person-data rule all apply.
  - A failed draft field is removed.
  - With no draft left, the play keeps `note: "no draft was backed by the facts"`.
  - Likewise for steps: a failed step is removed, and the play stays if it keeps first_step.
- **Placeholders and person data:** any other `{…}` in a draft drops that field. So does an email, phone or URL that no cited fact holds.
- **Observation shape:** a step is dropped when its text opens with a party name or with "Competitors" and has no verb in the imperative. This is my call: a short opener check, not a grammar parser. Its exact form is the builder's.
- **Plan note:** with no play kept, `note` says why. "No play was backed by the facts" replaces eval-1's NO_STEP.

**Prompts.**
- Rewrite TASKS["plan"] for outlines. Add one per-play prompt: "write the steps and the draft for this play". It gets the play outline, the outline's cited facts and the company's own positioning facts.
- Every step must start with what to do ("Email…", "Publish…", "Add…").
- Version: `strategy-4`. Answers are cached per call as now, and a call is cached only if it keeps something.

**Report.** "Your plays" comes first. Each play shows:
- rank, who, pain (with whose customers), message, channel;
- the first step marked "this week", then the 30/60/90 steps;
- the KPI;
- the draft in a monospace copy box;
- footnotes to the facts.

**API.** `GET …/strategy` returns the new plan shape. Its docstring is updated. The other routes are unchanged.

**Tests.**
- The outline validator, the play validator, the draft rules (placeholders, person data, numbers, rival) and the observation check.
- A plan whose plays all fail.
- The e2e mock model answers the outline call, then the per-play calls.
- The report renders plays first.

**Eval.** Rerun the 5 companies into `reports/strategy-eval-2026-11-28/run2/`. For each play, judge by hand: "could the customer do this on Monday, and is every claim in the draft true?"

## Settled after the builder check (my calls)

1. **Unbacked claims are caught in code, cheaply.**
   - These offer and proof words count as claims: free, trial, guarantee, guaranteed, discount, "% off", refund, money-back, award, certified, rated, "#1", best, cheapest, fastest.
   - If a draft or step uses one, a cited fact's text must hold that word, or the field drops.
   - A quoted testimonial in a draft must appear word for word in a cited fact.
   - That is one regex and one quote check. No sentence-overlap scoring.
2. **The outline picks from what parts 1–3 kept; it does not write afresh.**
   - `segment` must equal (casefolded) a kept `icp.segments` or `icp.personas` item. The play takes that item's facts.
   - `pain` must equal a kept `icp.lead_pains` item's text or aspect. `whose` is copied from it.
   - `channel` must equal a kept `channels.channels` or `channels.content` channel. When the channels part is unavailable, it must be a channel a cited fact names.
   - The outline call is shown those kept items, numbered, plus the plan's own facts (prices, offers, sales motion).
   - The per-play call gets the play's facts plus every positioning fact of the company's own (party you, not a signal).
3. **A play may have no pain.**
   - With no voice job, or only thin voice, `pain` and `whose` are null. The play leads with the segment's need, from its kept item's text.
   - The report says "no customer voice yet" on that play.
   - Plays are not dropped for want of voice, which is the common case for a young company.
4. **Caching:** each call (the outline call, and each play call) is cached by its prompt when at least one field of its answer survives. A regenerate re-asks only the calls not cached.
5. **No compatibility shim.**
   - The strategy API is new on this unpushed branch, and no client reads `plan.days_*` yet; the Kuberan frontend does not call it.
   - Stored `strategy-3` results exist only in the eval DB and are regenerated.
   - The report reads only the new shape.
6. **Observation check:** it applies to `first_step` and `days_30/60/90`. A step is dropped when it opens with a party's name or "Competitors"/"Rivals". There is no verb whitelist; the prompt asks for "start with what to do", and the eval judges the rest.
7. **URLs, emails and phones:** any found in a draft by regex must occur in a cited fact's text or in its citations' `url`. The company's own domain (party-you citations) is always allowed.
8. **Play survival:**
   - A play without a `first_step` after validation is dropped. It does not count toward the 3.
   - A play with a first_step but no draft is kept, with its note.
   - `rank` is renumbered 1..n after drops.

## Left to the builder

- The exact prompt wording.
- The observation-check form.
- The draft word limits per format.
- The channel → format mapping for channels not listed above. The default is a post `body`.
