"""Checks for the plays in a strategy: what a ready-to-send draft may say, and which steps
describe a rival instead of telling the customer what to do. Pure functions over numbered
facts; the model's text is kept only when every check passes."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import Engine

from .adcopy import promises
from .analysis import NO_MODEL
from .config import LlmSettings
from .extract.llm import LlmError, PageReader
from .market.ads import FORBIDDEN
from .strategy import (
    _IDS,
    ALL_DROPPED,
    KPI_RULE,
    MODEL_DOWN,
    NO_ANSWER,
    RULES,
    TASKS,
    UNCONFIRMED,
    WORDS,
    Fact,
    _ask,
    _cached,
    _plan_facts,
    _store,
    _unavailable,
    _unquote,
    _user,
    cache_key,
    numbers,
    validate,
)
from .strategy_facts import YOU, _signal

MAX_PLAYS = 3
OFFER_TASK = "Write the offer against rivals' plans and trials."
NO_PLAY = "no play was backed by the facts"
PROFILE_WHO = "no segment was kept: the plays aim at the customers the profile names"
MAX_WHO = 5
# The company's own customer fields, the most specific first, for when part 1 keeps no segment.
_WHO_KEYS = ("target_segments", "valuable_customers", "icp_hypotheses", "marketing.segments",
             "positioning.for_whom", "business_types", "business.target_market",
             "target_industries", "business.industries", "buyer_roles", "business.buyer_roles",
             "company_sizes", "business.company_sizes", "customer_type",
             "business.customer_type")  # fmt: skip

FORMATS: dict[str, tuple[str, ...]] = {
    "email": ("subject", "body"), "post": ("body",),
    "landing": ("headline", "subhead"), "message": ("body",),
}  # fmt: skip
LIMITS: dict[str, int] = {  # words per field, "format.field"
    "email.body": 150, "post.body": 120, "message.body": 60,
    "email.subject": 12, "landing.headline": 15, "landing.subhead": 30,
}  # fmt: skip
_CHANNELS = (  # first match wins, so "Instagram DM" is a message, not a post
    ("message", ("whatsapp", "dm", "sms", "messenger")),
    ("email", ("email", "outbound", "cold")),
    ("landing", ("website", "landing", "blog", "seo")),
)  # fmt: skip
_CLAIM = re.compile(
    r"(?<!\w)(?:\w+-)*(?:free|trial|guarantee|guaranteed|discount|refund|money-back|award|"
    r"certified|rated|best|cheapest|fastest)(?:-\w+)*(?!\w)|%\s*off\b|#1", re.I)  # fmt: skip
_QUOTE = re.compile(r'"([^"]+)"|“([^”]+)”')
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_URL = re.compile(r"(?:https?://|www\.)[^\s)>\]\"']+")
_PHONE = re.compile(r"\+?\d[\d\s().-]{7,}\d")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_BRACES = re.compile(r"\{[^{}]*\}")
_STRAY = re.compile(r"\[[^\]]*\]|<[A-Za-z_ ]+>|\{\{|\}\}")  # [Name], <name>, {{x}}
PLACEHOLDERS = {"{first_name}", "{company}"}
_CITES = re.compile(r"\s*[(\[]\s*(?:facts?\s*:?\s*)?f\d+(?:\s*[,;]\s*f\d+)*\s*[)\]]", re.I)
PERSONAL = ("email", "message")  # formats sent to one reader: the only ones with placeholders


def draft_format(channel: str) -> str:
    """The draft format for a channel name; anything unknown is a post."""
    c = channel.casefold()
    for fmt, words in _CHANNELS:
        if any(re.search(rf"\b{w}\b", c) for w in words):
            return fmt
    return "post"


def _norm(s: str) -> str:
    """``s`` casefolded, one space between words, curly quotes made straight."""
    s = s.translate(str.maketrans("“”‘’", "\"\"''"))
    return " ".join(s.casefold().split())


def _texts(facts: list[Fact]) -> list[str]:
    return [_norm(str(f["text"])) for f in facts]


def claims_ok(text: str, facts: list[Fact]) -> bool:
    """Every claim word in ``text`` is said by some fact."""
    held = {_norm(m.group(0)) for t in _texts(facts) for m in _CLAIM.finditer(t)}
    return all(_norm(m.group(0)) in held for m in _CLAIM.finditer(text))


def quotes_ok(text: str, facts: list[Fact]) -> bool:
    """Every quoted passage of 4 or more words is word for word in some fact."""
    held = _texts(facts)
    spans = (_norm(_norm(a or b).strip(".,;:!? ")) for a, b in _QUOTE.findall(_norm(text)))
    return all(any(s in t for t in held) for s in spans if len(s.split()) >= 4)


def contacts_ok(text: str, facts: list[Fact], own_hosts: set[str]) -> bool:
    """Every email, URL and phone number is in a fact; a URL on an own host is fine too."""
    held = _texts(facts)
    urls = held + [str(c.get("url", "")).casefold() for f in facts for c in f["citations"]]
    for u in (m.rstrip(".,;:!?") for m in _URL.findall(text)):
        host = (urlparse(u if "//" in u else f"//{u}").hostname or "").removeprefix("www.")
        if host not in own_hosts and not any(u.casefold() in x for x in urls):
            return False
    rest = _DATE.sub(" ", _URL.sub(" ", text))
    phones = [p for p in _PHONE.findall(rest) if sum(c.isdigit() for c in p) >= 9]
    return all(any(_norm(c) in t for t in held) for c in _EMAIL.findall(rest) + phones)


def placeholders_ok(text: str) -> bool:
    """The only ``{...}`` in ``text`` are ``{first_name}`` and ``{company}``."""
    return all(b in PLACEHOLDERS for b in _BRACES.findall(text))


def _name(name: str) -> re.Pattern[str]:
    """A whole-word pattern for a party's name; a name of 3 letters or fewer ("On") matches
    only as written, so the word "on" is no rival."""
    return re.compile(rf"(?<!\w){re.escape(name)}(?!\w)", 0 if len(name) <= 3 else re.I)


def observation(text: str, names: set[str]) -> bool:
    """True when a step opens with a party's name or "Competitors"/"Rivals"."""
    head = text.lstrip()
    return any(_name(n).match(head) for n in names | {"competitors", "rivals"})


def outside_rivals(facts: list[Fact], shown: list[Fact]) -> set[str]:
    """The rivals' names that no shown fact is about or names (a signal names the rivals it
    counts): the names a play's text may not use."""
    inside = {f["party"] for f in shown}
    said = " ".join(str(f["text"]) for f in shown)
    return {str(f["name"]) for f in facts if f["party"] != YOU and f["party"] not in inside
            and not _name(str(f["name"])).search(said)}  # fmt: skip


def field_ok(text: str, facts: list[Fact], rivals: set[str], own_hosts: set[str]) -> bool:
    """A draft field that says nothing the facts do not, and names no outside rival."""
    allowed: set[str] = set().union(*(numbers(str(f["text"])) for f in facts))
    return (
        numbers(text) <= allowed
        and not FORBIDDEN.search(text)
        and claims_ok(text, facts)
        and quotes_ok(text, facts)
        and contacts_ok(text, facts, own_hosts)
        and placeholders_ok(text)
        and not any(_name(r).search(text) for r in rivals)
    )


def choices(parts: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """The kept who, pain and channel items of parts 1-3, each with its ``label``."""

    def items(part: str, name: str, label: str) -> list[dict[str, Any]]:
        got = parts.get(part, {}).get(name)  # an unavailable part has no lists
        return [{**i, "label": i[label]} for i in got or []]

    return {
        "who": items("icp", "segments", "segment") + items("icp", "personas", "role"),
        "pains": items("icp", "lead_pains", "aspect"),
        "channels": items("channels", "channels", "channel")
        + items("channels", "content", "channel"),
    }  # fmt: skip


def profile_who(facts: list[Fact]) -> list[dict[str, Any]]:
    """Who items from the company's own customer fields, one per listed value, at most
    ``MAX_WHO``: the fallback when part 1 keeps no segment."""
    own = {str(f["key"]): f for f in facts if f["party"] == YOU and not _signal(f)}
    out: list[dict[str, Any]] = []
    for f in (own[k] for k in _WHO_KEYS if k in own):
        value = str(f["text"]).split(f"{f['label']}: ", 1)[-1]
        out += [{"label": v.strip(), "text": str(f["text"]), "facts": [f["id"]]}
                for v in value.split(";") if v.strip()]  # fmt: skip
    return out[:MAX_WHO]


def outline_prompt(choices: dict[str, list[dict[str, Any]]], facts: list[Fact]
                   ) -> tuple[str, str]:  # fmt: skip
    """System and user prompts for the outline call; with no kept who, the offer only."""
    shape: dict[str, Any] = {"offer": [{"text": "...", "facts": ["f?"]}]}
    if not choices["who"]:  # no play without a segment of the company's own
        system = "\n".join([OFFER_TASK, RULES, WORDS, UNCONFIRMED, "Answer " + json.dumps(shape)])
        return system, _user(facts)
    shape["plays"] = [{"segment": "a label from the who list, copied exactly",
                       "pain": "a label from the pain list, copied exactly, or null",
                       "message": "...",
                       "channel": "a label from the channel list, copied exactly",
                       "kpi": "...", "measure": "...",
                       "baseline": "only when a cited fact states it, else null",
                       "facts": ["f?"]}]  # fmt: skip
    system = "\n".join([TASKS["plan"], RULES, WORDS, UNCONFIRMED, KPI_RULE,
                        "Answer " + json.dumps(shape)])  # fmt: skip
    text = _user(facts)
    for key, name in (("who", "who"), ("pains", "pain"), ("channels", "channel")):
        text += "\n\n" + "\n".join(f'{name}: "{i["label"]}" ({i["text"]})' for i in choices[key])
    return system, text.rstrip()


def _full(s: str) -> str:
    """``s`` casefolded, spaces collapsed, quotes stripped."""
    return " ".join(s.casefold().strip(" \"'").split())


def _key(s: str) -> str:
    """``_full`` cut at " (" ("X (formerly Twitter)" is "x"), each word without a plural
    "s" ("Small business owners" is the listed "Small business owner")."""
    return " ".join(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w
                    for w in _full(s).split(" (")[0].split())  # fmt: skip


# What a model writes for "no pain" when it does not write null.
NO_PAIN = frozenset({"", "none", "null", "n/a", "na", "-", "no pain", "nil"})


def _pick(label: Any, pool: list[dict[str, Any]], *fields: str) -> dict[str, Any] | None:
    """The item whose label (or other field) is ``label`` once normalised; an answer that
    copied the listed line ("SMB shops - Small shops") counts by the part before " - "."""
    if not isinstance(label, str):
        return None
    fields = ("label", *fields)
    for i in pool:  # the exact label first
        if any(_full(str(i[f])) == _full(label) for f in fields):
            return i
    want = {_key(label), _key(label.split(" - ")[0])}  # else a shortened one, if only one fits
    hits = [i for i in pool if any(_key(str(i[f])) in want for f in fields)]
    return hits[0] if len(hits) == 1 else None


def _outline(raw: Any, ch: dict[str, list[dict[str, Any]]], allowed: dict[str, Fact]
             ) -> dict[str, Any] | None:  # fmt: skip
    """The outline with its picks resolved, or None."""
    if not isinstance(raw, dict):
        return None
    texts = {k: raw.get(k) for k in ("message", "kpi", "measure")}
    if not all(isinstance(v, str) and v.strip() for v in texts.values()):
        return None
    cited = raw.get("facts")
    cited = [i for i in cited if isinstance(i, str)] if isinstance(cited, list) else []
    cited += [i for v in texts.values() for i in _IDS.findall(str(v))]
    who = _pick(raw.get("segment"), ch["who"])
    if who is None:
        return None
    pain = None
    # a pain not on the list (made up, or none to pick from) is left out, not the play:
    # a play may lead with no pain
    if ch["pains"] and str(raw.get("pain") or "").strip().casefold() not in NO_PAIN:
        pain = _pick(raw["pain"], ch["pains"], "text")
    ids = [i for i in dict.fromkeys(cited) if i in allowed]  # an unknown id is dropped
    ids = list(dict.fromkeys([*ids, *who["facts"], *(pain["facts"] if pain else [])]))
    ids = [i for i in ids if i in allowed]
    known = set().union(*(numbers(str(allowed[i]["text"])) for i in ids))
    c = raw.get("channel")
    if ch["channels"]:
        pick = _pick(c, ch["channels"])
        channel = pick["label"] if pick else None
    else:  # no kept channels: one a cited fact names
        named = (
            isinstance(c, str)
            and c.strip()
            and any(c.casefold().strip() in str(allowed[i]["text"]).casefold() for i in ids)
        )
        channel = str(c).strip() if named else None
    if channel is None:
        return None
    out = {k: _unquote(str(v)) for k, v in texts.items()}
    if any(numbers(v) - known or FORBIDDEN.search(v) for v in out.values()):
        return None
    base = raw.get("baseline")
    if isinstance(base, str):  # a bad baseline is dropped on its own
        b = _unquote(base)
        if numbers(b) and not numbers(b) - known and not FORBIDDEN.search(b):
            out["baseline"] = b
    return {"segment": who["label"], "pain": pain["label"] if pain else None,
            "whose": list(pain.get("whose") or []) if pain else None,
            "channel": channel, **out, "facts": ids}  # fmt: skip


def validate_outlines(answer: Any, choices: dict[str, list[dict[str, Any]]],
                      allowed: dict[str, Fact]) -> tuple[list[dict[str, Any]], int]:  # fmt: skip
    """The outlines whose picks are kept items and whose text the facts back, one per
    (segment, channel), at most ``MAX_PLAYS``, and how many were dropped."""
    raw = answer.get("plays") if isinstance(answer, dict) else None
    raw = list(raw.values()) if isinstance(raw, dict) else raw if isinstance(raw, list) else []
    once: dict[tuple[str, str], dict[str, Any]] = {}
    for r in raw:
        o = _outline(r, choices, allowed)
        if o:
            once.setdefault((o["segment"].casefold(), o["channel"].casefold()), o)
    kept = list(once.values())[:MAX_PLAYS]
    return kept, len(raw) - len(kept)


STEPS = ("first_step", "days_30", "days_60", "days_90")
NO_DRAFT = "no draft was backed by the facts"


def play_prompt(outline: dict[str, Any], facts: list[Fact]) -> tuple[str, str]:
    """System and user prompts for one play's steps and draft."""
    fmt = draft_format(outline["channel"])
    fields = FORMATS[fmt]
    marks = (
        "use only {first_name} (the reader's first name) and {company} (the reader's "
        "company, never the sender) as placeholders"
        if fmt in PERSONAL
        else "everyone reads it, so use no placeholders"
    )
    shape = {"first_step": "...", "days_30": "...", "days_60": "...", "days_90": "...",
             "facts": ["f?"], "draft": {f: "..." for f in fields}}  # fmt: skip
    limits = ", ".join(f"{f} at most {LIMITS[f'{fmt}.{f}']} words" for f in fields
                       if f"{fmt}.{f}" in LIMITS)  # fmt: skip
    task = (
        "Write the steps of this play and its draft. Each step starts with what to do "
        "(Email…, Publish…, Add…). first_step is for this week. The draft is ready to send "
        f"on the channel ({fmt}); {marks}; claim only what a fact says the company does "
        "today, not what this play proposes; name no rival and put no review or complaint "
        "share in the draft; list the ids of the facts the steps and draft use in "
        '"facts" and never write a fact id in a step or the draft. Use no brackets or '
        "sender name in the draft. Steps name the "
        f"company, not a placeholder. Word limits: {limits}."
    )
    system = "\n".join([task, RULES, WORDS, UNCONFIRMED, "Answer " + json.dumps(shape)])
    play = {k: outline.get(k) for k in ("segment", "pain", "message", "channel", "kpi")}
    return system, _user(facts) + "\n\nPlay: " + json.dumps(play)


def validate_play(answer: Any, outline: dict[str, Any], allowed: dict[str, Fact],
                  rivals: set[str], own_hosts: set[str], names: set[str]
                  ) -> tuple[dict[str, Any] | None, int]:  # fmt: skip
    """The play: its outline, the steps and draft the facts back, and how many fields
    were dropped; None when no first step survives. A field over its limit is dropped."""
    raw = answer if isinstance(answer, dict) else {}
    listed = raw.get("facts")
    listed = [i for i in listed if isinstance(i, str)] if isinstance(listed, list) else []
    ids = list(dict.fromkeys([*outline["facts"], *(i for i in listed if i in allowed)]))
    cited: list[str] = []  # ids of the fields kept
    fmt = draft_format(outline["channel"])
    own = next((str(f["name"]) for f in allowed.values()
                if f["party"] == YOU and not _signal(f)), None)  # fmt: skip
    # sent copy names no rival at all: a comparison the model writes is not a fact
    anyone = rivals | (names - {str(f["name"]) for f in allowed.values() if f["party"] == YOU})

    def keep(text: Any, limit: int | None, step: bool) -> str | None:
        """The field's text, ids stripped, when every check passes; else None."""
        if not isinstance(text, str) or not text.strip():
            return None
        mine = _IDS.findall(text)
        if not all(i in allowed for i in mine):
            return None
        pool = [allowed[i] for i in dict.fromkeys([*ids, *mine])]
        text = _CITES.sub("", text)  # "(f5, f14)", "(facts f1, f2)"
        said = [str(allowed[i]["name"]) for i in _IDS.findall(text)]
        if YOU in said:  # "f12's channel data" where f12 is a signal: no name to put in
            return None
        text = _IDS.sub(lambda m: str(allowed[m.group(0)]["name"]), text)
        for n in set(said):  # "citing f1, f2 and f3" names Acme once
            e = re.escape(n)
            text = re.sub(rf"{e}(?:(?:\s*,\s*|\s+and\s+){e})+", n.replace("\\", r"\\"), text)
        out = _unquote(text)
        if step and own:  # a step is the company's to-do: "{company}" is the company
            out = out.replace("{company}", own)
        if limit and len(out.split()) > limit:
            return None
        if step and observation(out, names) or not step and (_STRAY.search(out)
                                                             or promises(out)):  # fmt: skip
            return None  # sent copy promises no outcome (a job, a visa, a placement rate)
        if _BRACES.search(out) and (step or fmt not in PERSONAL):  # nobody fills it in
            return None
        if not step:  # sent copy says what the company publishes, not review shares
            pool = [f for f in pool if not _signal(f)
                    and not str(f.get("key", "")).startswith("voice.")]  # fmt: skip
        if not out or not field_ok(out, pool, rivals if step else anyone, own_hosts):
            return None
        cited.extend(mine)
        return out

    dropped = 0
    play: dict[str, Any] = {**outline}
    for k in STEPS:
        play[k] = keep(raw.get(k), None, True)
        dropped += play[k] is None
    if play["first_step"] is None:
        return None, dropped
    steps_cited = len(cited)
    src = raw.get("draft")
    src = src if isinstance(src, dict) else {}
    draft = {f: keep(src.get(f), LIMITS.get(f"{fmt}.{f}"), False) for f in FORMATS[fmt]}
    ok = all(draft.values())
    if not ok:
        del cited[steps_cited:]  # a draft that fell cites nothing
    dropped += sum(v is None for v in draft.values()) if src else 1
    play["draft"] = {"format": fmt, **draft} if ok else None
    play["note"] = None if ok else NO_DRAFT
    play["facts"] = list(dict.fromkeys([*ids, *cited]))
    play["status"] = "inferred"
    return play, dropped


def write_plan(reader: PageReader | None, engine: Engine, facts: list[Fact],
               parts: dict[str, Any], settings: LlmSettings) -> dict[str, Any]:  # fmt: skip
    """The plan from every fact (``facts``) and parts 1-3: one call writes the offer and the
    play outlines from the plan's facts, then one call per outline its steps and draft from
    the outline's facts and the company's own positioning facts. Each call is cached by its
    prompt when something of its answer is kept; after the model fails, nothing more is
    asked. Plays are ranked in the outline's order."""
    if reader is None:
        return _unavailable(NO_MODEL)

    def ask(system: str, user: str, lists: tuple[str, ...]) -> tuple[str, Any, bool]:
        """The prompt's cache key, the answer, and whether it came from the cache."""
        key = cache_key(reader, system, user)
        hit = _cached(engine, key)
        if hit is not None:
            return key, hit, True
        return key, _ask(reader, "plan", system, user, settings, lists), False

    given = _plan_facts(facts, parts)
    ch = choices(parts)
    fallback = not ch["who"] and profile_who(facts)
    if fallback:
        ch["who"] = fallback
        used = {i for w in fallback for i in w["facts"]}
        given += [f for f in facts if f["id"] in used and f not in given]
    allowed = {f["id"]: f for f in given}
    try:
        key, answer, hit = ask(*outline_prompt(ch, given), ("offer", "plays"))
    except LlmError:
        return _unavailable(MODEL_DOWN)
    if answer is None:
        return _unavailable(NO_ANSWER)
    offer, dropped = validate("plan", answer, allowed)
    outlines, lost = validate_outlines(answer, ch, allowed)
    dropped += lost
    if not hit and (offer["offer"] or outlines):
        _store(engine, key, answer)

    own = [f for f in facts if f["party"] == YOU and "positioning" in f["parts"]
           and not _signal(f)]  # fmt: skip
    hosts = {(urlparse(str(c.get("url", ""))).hostname or "").removeprefix("www.")
             for f in facts if f["party"] == YOU and not _signal(f)  # a signal cites rivals
             for c in f["citations"]} - {""}  # fmt: skip
    names = {str(f["name"]) for f in facts} - {YOU}  # signals are named "you"
    plays: list[dict[str, Any]] = []
    note = None
    for o in outlines:
        shown = {f["id"]: f for f in [*(allowed[i] for i in o["facts"]), *own]}
        rivals = outside_rivals(facts, list(shown.values()))
        try:
            key, answer, hit = ask(*play_prompt(o, list(shown.values())), ("draft", "facts"))
        except LlmError:
            note = MODEL_DOWN  # each try may time out: ask nothing more
            break
        play, lost = validate_play(answer, o, shown, rivals, hosts, names)
        dropped += lost
        if play is not None:
            if not hit:
                _store(engine, key, answer)
            plays.append(play)
    if not offer["offer"] and not plays:
        return _unavailable(note or ALL_DROPPED, dropped)
    said = (PROFILE_WHO if fallback else None) if plays else NO_PLAY
    return {"status": "inferred", "note": note or said,
            "dropped": dropped, **offer,
            "plays": [{"rank": n, **p} for n, p in enumerate(plays, 1)]}  # fmt: skip
