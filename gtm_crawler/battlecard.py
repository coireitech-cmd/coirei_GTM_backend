"""The two views of a competitor analysis (analysis.py): the founder grid across the
company and its competitors (rules only, from the packs), and per competitor a sales
battlecard plus one positioning map (the model, citing the packs' evidence lines; a
sentence or item that cites nothing, or a figure no line has, is dropped by
``profile.clean``). Where-you-win, talk tracks and open angles are inferences: they
say so."""

from __future__ import annotations

from typing import Any

from .config import Settings
from .extract.llm import PageReader
from .profile import _M, _R, _S, _V, _call

GRID_ROWS = ("identity", "offering", "customers", "pricing", "positioning", "funnel",
             "reputation", "content", "overlap")  # fmt: skip
MAX_LINES = 150
MAX_LINE_CHARS = 300
CITES_PER_FACT = 3
CUSTOMER_KEYS = (("business", "target_market"), ("business", "industries"),
                 ("business", "target_customers"), ("business", "named_customers"))  # fmt: skip

BATTLECARD_SCHEMA: dict[str, Any] = {
    "reasoning": _R, "their_pitch": _V, "strengths_claimed": [_S], "where_you_differ": [_S],
    "where_you_win": [_S], "landmines": [_S], "talk_tracks": [_S],
}  # fmt: skip
POSITIONING_SCHEMA: dict[str, Any] = {
    "reasoning": _R, "rivals": [{"name": _M, "label": _S}], "open_angles": [_S],
}  # fmt: skip
# A seller's judgement, not what a page says: where you win, what to raise, what to say.
INFERRED = frozenset({"where_you_win", "landmines", "talk_tracks", "open_angles"})

_RULES = """Use only the numbered evidence lines; each says whose fact it is ("you" is the
company the seller works for). Give every value as {"value": text, "evidence": ["e3"]}
citing the lines it rests on. Write no price, number or claim that is not in the
evidence. Leave out anything the evidence does not support. Answer with JSON only."""
BATTLE_SYSTEM = f"""You write a sales battlecard: how a seller at "you" wins deals against
one competitor. Keys: reasoning (sentences, each ending with its [eN] ids), their_pitch
(how the competitor sells itself), strengths_claimed (what it claims to be good at),
where_you_differ (facts on which you and it differ), where_you_win (where you are likely
stronger, inferred from the evidence), landmines (facts or questions a seller should
raise about it), talk_tracks (short lines a seller can say).
{_RULES}"""
POSITIONING_SYSTEM = f"""You map how competitors position themselves against "you". Keys:
reasoning (sentences, each ending with its [eN] ids), rivals (each competitor's "name"
and a short positioning "label", e.g. affordable, enterprise-grade, automation,
industry-specific), open_angles (positions none of them claims that you could own).
{_RULES}"""


def _value(pack: dict[str, Any], facet: str, key: str) -> Any:
    f = (pack.get(facet) or {}).get(key)
    return f["value"] if f and f.get("status") in ("found", "inferred") else None


def _text(value: Any, limit: int = 3) -> str | None:
    if value is None or value == [] or value == "":
        return None
    if isinstance(value, list):
        return ", ".join(str(v) for v in value[:limit])
    return str(value)


def _first(pack: dict[str, Any], *keys: tuple[str, str]) -> str | None:
    return next((t for facet, key in keys if (t := _text(_value(pack, facet, key)))), None)


def _cell(row: str, pack: dict[str, Any], overlap: dict[str, Any] | None) -> str | None:
    if row == "identity":
        parts = [_text(_value(pack, "business", "name")),
                 f"founded {y}" if (y := _value(pack, "business", "founded_year")) else None,
                 _text(_value(pack, "business", "headquarters"))]  # fmt: skip
        return " · ".join(p for p in parts if p) or None
    if row == "offering":
        return _first(pack, ("business", "offerings"))
    if row == "customers":
        return _first(pack, *CUSTOMER_KEYS)
    if row == "pricing":
        return _first(pack, ("pricing", "pricing_summary"), ("pricing", "price_range"),
                      ("pricing", "plans"))  # fmt: skip
    if row == "positioning":
        return _first(pack, ("positioning", "tagline"), ("positioning", "positioning_statement"),
                      ("positioning", "value_proposition"))  # fmt: skip
    if row == "funnel":
        offers: list[str] = [name for key, name in (("free_trial", "free trial"),
                                                    ("demo", "demo"))
                             if _value(pack, "funnel", key) is True]  # fmt: skip
        offers += _value(pack, "funnel", "booking_tools") or []
        return " · ".join(offers) or None
    if row == "reputation":
        ratings = _value(pack, "reputation", "ratings") or []
        own = [] if ratings else _value(pack, "reputation", "self_published") or []
        return "; ".join(f"{r['rating']:g}/{r['scale']:g}"
                         + (f" ({r['count']})" if r.get("count") is not None else "")
                         + (" self-published" if own else f" {r['source']}")
                         for r in ratings or own) or None  # fmt: skip
    if row == "content":
        recent = _value(pack, "content", "published_90d")
        types = _value(pack, "content", "by_type") or {}
        parts = [f"{recent} in 90 days" if recent is not None else None,
                 ", ".join(sorted(types, key=lambda t: -types[t])[:3]) or None]  # fmt: skip
        return "; ".join(p for p in parts if p) or None
    if row == "overlap":
        return " · ".join(f"{k} {v}" for k, v in (overlap or {}).items() if v) or None
    raise ValueError(row)


def grid(you: dict[str, Any], rivals: list[dict[str, Any]]) -> dict[str, Any]:
    """The founder grid: one column for the company, one per competitor (``rivals``:
    domain, pack, overlap), a short cell per row; None where nothing is known. Pure."""
    columns = ["you", *(r["domain"] for r in rivals)]
    rows = {row: {"you": None if row == "overlap" else _cell(row, you, None),
                  **{r["domain"]: _cell(row, r["pack"], r.get("overlap")) for r in rivals}}
            for row in GRID_ROWS}  # fmt: skip
    return {"columns": columns, "rows": rows}


def _lines(who: str, pack: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    out = []
    for facet, facts in pack.items():
        if not isinstance(facts, dict) or facet == "battlecard":
            continue
        for key, f in facts.items():
            if not isinstance(f, dict) or f.get("status") not in ("found", "inferred"):
                continue
            for c in (f.get("citations") or [])[:CITES_PER_FACT]:
                text = f"({who}) {facet}.{key}: {f['value']} — {c.get('quote') or ''}"
                out.append((text[:MAX_LINE_CHARS], c))
    return out


def pack_lines(you: dict[str, Any], pack: dict[str, Any], name: str
               ) -> tuple[str, dict[str, dict[str, Any]]]:  # fmt: skip
    """The company's and one competitor's cited facts as numbered evidence lines, and
    what each id stands for (``text``, ``url``, ``quote``). The company gets at most half
    the lines when the competitor needs them, so its own facts cannot crowd out the
    competitor's."""
    mine, theirs = _lines("you", you), _lines(name, pack)
    mine = mine[: max(MAX_LINES // 2, MAX_LINES - len(theirs))]
    return _numbered(mine + theirs[: MAX_LINES - len(mine)])


def _numbered(lines: list[tuple[str, dict[str, Any]]]) -> tuple[str, dict[str, dict[str, Any]]]:
    refs: dict[str, dict[str, Any]] = {}
    out = []
    for i, (text, c) in enumerate(lines[:MAX_LINES], start=1):
        key = f"e{i}"
        refs[key] = {"text": text, "url": c.get("url"), "quote": c.get("quote")}
        out.append(f"[{key}] {text}")
    return "\n".join(out), refs


def _labelled(built: dict[str, Any]) -> dict[str, Any]:
    """Each value marked found, or inferred for the keys that are inferences."""
    out: dict[str, Any] = {}
    for key, value in built.items():
        status = "inferred" if key in INFERRED else "found"
        if isinstance(value, list):
            out[key] = [{**v, "status": status} if "value" in v else v for v in value]
        elif isinstance(value, dict) and "value" in value:
            out[key] = {**value, "status": status}
        else:
            out[key] = value
    return out


def _answer(reader: PageReader, settings: Settings, system: str, schema: dict[str, Any],
            text: str, refs: dict[str, dict[str, Any]]) -> dict[str, Any]:  # fmt: skip
    if not refs:
        return {"status": "unavailable", "note": "no cited facts to work from"}
    result = _call(reader, settings.llm, system, schema, text, refs)
    if result.get("error") == "no usable answer":  # a small model's slip: once more
        result = _call(reader, settings.llm, system, schema, text, refs)
    if "error" in result:
        return {"status": "unavailable", "note": result["error"]}
    return {"status": "ready", **_labelled(result["profile"])}


def battlecard(reader: PageReader, settings: Settings, you: dict[str, Any],
               pack: dict[str, Any], name: str) -> dict[str, Any]:  # fmt: skip
    """A sales battlecard against one competitor, from both packs' cited facts."""
    if not _lines(name, pack):  # else its pitch could only cite the company's own lines
        return {"status": "unavailable", "note": "no cited facts about the competitor"}
    text, refs = pack_lines(you, pack, name)
    return _answer(reader, settings, BATTLE_SYSTEM, BATTLECARD_SCHEMA, text, refs)


def positioning_map(reader: PageReader, settings: Settings, you: dict[str, Any],
                    rivals: list[dict[str, Any]]) -> dict[str, Any]:  # fmt: skip
    """How the competitors (``rivals``: name, pack) position themselves against the
    company; each party gets an equal share of the evidence lines."""
    parties = [lines for r in rivals if (lines := _lines(r["name"], r["pack"]))]
    if not parties:
        return {"status": "unavailable", "note": "no competitor's facts were read"}
    share = MAX_LINES // (1 + len(parties))
    text, refs = _numbered([x for lines in [_lines("you", you), *parties] for x in lines[:share]])
    return _answer(reader, settings, POSITIONING_SYSTEM, POSITIONING_SCHEMA, text, refs)
