"""GPU benchmark of every existing LLM caller's real maximum prompt and output (Step 1).

Prompts are built by the callers' own prompt builders from stored real inputs (no
model call is made while building). Calls go to native Ollama ``/api/chat`` with
``options.num_ctx`` / ``num_predict``, strictly one at a time. Run once per context
size, restarting Ollama in between with OLLAMA_NUM_PARALLEL=1 and
OLLAMA_MAX_LOADED_MODELS=1:

    python scripts/llm_bench.py build  --out DIR            # prompts.json, read-only
    python scripts/llm_bench.py count  --out DIR            # exact prompt tokens (num_predict 1)
    python scripts/llm_bench.py run    --out DIR --ctx 4096 # the matrix at one size
    python scripts/llm_bench.py summary --out DIR           # matrix.md over every size run

A workload whose prompt tokens plus maximum output exceed the size is recorded
``does_not_fit`` and not sent: sending it would truncate.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx

OLLAMA = "http://localhost:11434"
MODEL = "qwen3:8b"
E2E_DB = "postgresql+psycopg://gtm:gtm@127.0.0.1:5432/gtm_crawler_discovery_e2e"
DEMO_DB = "postgresql+psycopg://gtm:gtm@127.0.0.1:5432/gtm_crawler_demo"
VRAM_LIMIT_MIB = 7600
_THINK = re.compile(r"<think>.*?</think>", re.S)


# --- build: the real maximum prompt of each caller -----------------------------------


def build(org: int) -> list[dict[str, Any]]:
    from sqlalchemy import create_engine, select, text

    from gtm_crawler import discovery, profile, questions, strategy, strategy_plays
    from gtm_crawler.business_profile import build_business_profile
    from gtm_crawler.config import Settings
    from gtm_crawler.db.models import Organization
    from gtm_crawler.extract import llm as page_llm
    from gtm_crawler.market import llm as market_llm
    from gtm_crawler.market.models import EvidenceRecord
    from gtm_crawler.strategy_facts import PARTS, for_part, gather

    settings = Settings()
    settings = replace(settings, llm=replace(settings.llm, model=MODEL,
                                                   base_url=OLLAMA + "/v1"))
    s = settings.llm
    engine = create_engine(E2E_DB)
    out: list[dict[str, Any]] = []

    def add(name: str, caller: str, system: str, user: str, max_tokens: int,
            thinking: tuple[bool, ...], timeout: float) -> None:  # fmt: skip
        out.append({"name": name, "caller": caller, "system": system, "user": user,
                    "max_tokens": max_tokens, "thinking": list(thinking),
                    "timeout": timeout})  # fmt: skip

    with engine.connect() as conn:
        domain = conn.execute(select(Organization.registrable_domain)
                              .where(Organization.id == org)).scalar_one()  # fmt: skip
        # The longest own page, cut where PageReader.read cuts it.
        row = conn.execute(text(
            "select u.url, p.title, p.cleaned_text from page p "
            "join \"fetch\" f on f.id = p.fetch_id join url u on u.id = f.url_id "
            "where u.url like :d and p.cleaned_text is not null "
            "order by length(p.cleaned_text) desc limit 1"),
            {"d": f"%{domain}%"}).one()  # fmt: skip
    page = row.cleaned_text[: s.max_chars].replace("<", "‹").replace(">", "›")
    add("page_read", "extract/llm", page_llm.SYSTEM,
        f"URL: {row.url}\nTitle: {row.title or ''}\n<page>\n{page}\n</page>",
        s.max_tokens, (False,), s.timeout)  # fmt: skip

    bip = build_business_profile(engine, settings, org)
    asked = questions.generate(bip)["questions"]
    payload = [{k: q[k] for k in ("id", "text", "type", "choices")} for q in asked]
    add("questions", "questions", questions.SYSTEM,
        f"Company:\n{questions._context(bip)}\nQuestions: {json.dumps(payload)}",
        2000, (False,), s.timeout)  # fmt: skip

    chunks = discovery._chunks(row.cleaned_text[:8000], 500)
    listing, _ = discovery._numbered([f"page {row.url}: {x}" for x in chunks])
    add("discovery_listing", "discovery", discovery.LIST_SYSTEM,
        f"Evidence:\nThe company: {bip.get('name') or domain}\n{listing}",
        3000, (False,), s.profile_timeout)  # fmt: skip

    # Profile: the part whose system + evidence is longest (all read up to profile_max_chars).
    inputs = profile._inputs(engine, settings, org)
    version, system = max(((v, sy) for v, sy, _, _ in profile.PARTS),
                          key=lambda p: len(p[1]) + len(inputs[p[0]][0]))  # fmt: skip
    add(f"profile[{version}]", "profile/compare/marketing/voc", system,
        f"Evidence:\n{inputs[version][0]}", s.profile_max_tokens, (False, True),
        s.profile_timeout)  # fmt: skip

    loaded = strategy.load_inputs(engine, settings, org)
    facts = gather(loaded["bip"], loaded["you"], loaded["rivals"], loaded["analysis"],
                   loaded["voice"])["facts"]  # fmt: skip
    part = max(PARTS, key=lambda p: len(strategy._system(p))
               + len(strategy._user(for_part(facts, p))))  # fmt: skip
    add(f"strategy[{part}]", "strategy", strategy._system(part),
        strategy._user(for_part(facts, part)), s.profile_max_tokens, (False, True),
        s.profile_timeout)  # fmt: skip

    # The plays outline: the plan's facts and the choices of the last stored strategy run.
    view = strategy.strategy_view(engine, org)
    if parts := view.get("parts"):
        facts = view["facts"]  # the ids its parts cite
        given = strategy._plan_facts(facts, parts)
        ch = strategy_plays.choices(parts)
        if not ch["who"] and (fallback := strategy_plays.profile_who(facts)):
            ch["who"] = fallback
            used = {i for w in fallback for i in w["facts"]}
            given += [f for f in facts if f["id"] in used and f not in given]
        system, user = strategy_plays.outline_prompt(ch, given)
        add("strategy_plays[outline]", "strategy_plays", system, user, s.profile_max_tokens,
            (False, True), s.profile_timeout)  # fmt: skip

    demo = create_engine(DEMO_DB)
    with demo.connect() as conn:
        ev = conn.execute(text(
            "select e from market_research r, jsonb_array_elements(r.report->'evidence') e "
            "order by length(e->>'excerpt') desc limit :n"),
            {"n": settings.market.llm_max_evidence}).scalars().all()  # fmt: skip
    records = [EvidenceRecord.model_validate(e) for e in ev]
    add("market_narrative", "market/llm", market_llm.SYSTEM,
        f"Question: What is the market size?\n\nEvidence:\n{market_llm._evidence_block(records)}",
        800, (False,), settings.market.llm_timeout)  # fmt: skip
    return out


# --- calls ----------------------------------------------------------------------------


class Sampler(threading.Thread):
    """nvidia-smi memory, temperature and SM clock every 0.5 s until stopped."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.samples: list[tuple[int, int, int]] = []
        self.done = threading.Event()

    def run(self) -> None:
        while not self.done.is_set():
            got = subprocess.run(  # noqa: S603 - fixed arguments
                ["nvidia-smi", "--query-gpu=memory.used,temperature.gpu,clocks.sm",  # noqa: S607
                 "--format=csv,noheader,nounits"], capture_output=True, text=True)  # fmt: skip
            try:
                mem, temp, clock = (round(float(x)) for x in got.stdout.strip().split(", "))
                self.samples.append((mem, temp, clock))
            except ValueError:
                pass
            self.done.wait(0.5)


def processor() -> dict[str, Any]:
    """``ollama ps`` for the model: 100% GPU when all of it is in VRAM."""
    for m in httpx.get(f"{OLLAMA}/api/ps", timeout=10).json().get("models", []):
        if m["name"].startswith(MODEL):
            return {"size": m["size"], "size_vram": m["size_vram"],
                    "gpu_pct": round(100 * m["size_vram"] / m["size"], 1),
                    "context_length": m.get("context_length")}  # fmt: skip
    return {"gpu_pct": None}


def call(w: dict[str, Any], ctx: int, think: bool, num_predict: int | None = None,
         timeout: float | None = None) -> dict[str, Any]:  # fmt: skip
    body = {"model": MODEL, "stream": True, "think": think, "format": "json",
            "messages": [{"role": "system", "content": w["system"]},
                         {"role": "user", "content": w["user"]}],
            "options": {"num_ctx": ctx, "num_predict": num_predict or w["max_tokens"],
                        # The callers' sampling: greedy, or Qwen3's thinking-mode settings.
                        **({"temperature": 0.6, "top_p": 0.95} if think
                           else {"temperature": 0})}}  # fmt: skip
    sampler = Sampler()
    sampler.start()
    start, first, content, final = time.monotonic(), None, [], {}
    rec: dict[str, Any] = {"workload": w["name"], "ctx": ctx, "think": think}
    limit = timeout or w["timeout"]
    try:
        with httpx.stream("POST", f"{OLLAMA}/api/chat", json=body,
                          timeout=httpx.Timeout(limit, connect=10)) as r:  # fmt: skip
            if r.status_code != 200:
                rec["error"] = f"HTTP {r.status_code}: {r.read()[:200]!r}"
            for line in r.iter_lines() if r.status_code == 200 else ():
                chunk = json.loads(line)
                msg = chunk.get("message") or {}
                if first is None and (msg.get("content") or msg.get("thinking")):
                    first = time.monotonic() - start
                content.append(msg.get("content") or "")
                if chunk.get("done"):
                    final = chunk
                if time.monotonic() - start > limit:
                    raise httpx.ReadTimeout("caller timeout")
            rec["ps"] = processor()
    except httpx.TimeoutException:
        rec["error"] = "timeout"
    except httpx.HTTPError as exc:
        rec["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        sampler.done.set()
        sampler.join()
    latency = time.monotonic() - start
    text = _THINK.sub("", "".join(content)).strip()
    try:
        json.loads(text)
        valid = True
    except ValueError:
        valid = False
    evals = final.get("eval_count") or 0
    rec.update(latency_s=round(latency, 2), ttft_s=first and round(first, 2),
               prompt_eval_count=final.get("prompt_eval_count"), eval_count=evals,
               done_reason=final.get("done_reason"),
               tok_per_s=round(evals / (final.get("eval_duration") or 1) * 1e9, 1),
               peak_vram_mib=max((m for m, _, _ in sampler.samples), default=None),
               max_temp_c=max((t for _, t, _ in sampler.samples), default=None),
               min_clock_mhz=min((c for _, _, c in sampler.samples), default=None),
               json_valid=valid, timeout_s=limit)  # fmt: skip
    return rec


def passed(rec: dict[str, Any], prompt_tokens: int) -> list[str]:
    """Why ``rec`` fails the Step 1 rule (empty: it passes)."""
    why = []
    if rec.get("error"):
        why.append(rec["error"])
    if (rec.get("ps") or {}).get("gpu_pct") != 100.0:
        why.append(f"gpu {(rec.get('ps') or {}).get('gpu_pct')}%")
    if rec.get("peak_vram_mib") is None:
        why.append("no VRAM sample")
    elif rec["peak_vram_mib"] > VRAM_LIMIT_MIB:
        why.append(f"vram {rec['peak_vram_mib']} MiB")
    # Counted with thinking off; with it on the chat template is a few tokens shorter.
    if rec.get("prompt_eval_count") is not None and rec["prompt_eval_count"] < prompt_tokens - 32:
        why.append("prompt truncated")
    if rec.get("done_reason") != "stop":
        why.append(f"done_reason {rec.get('done_reason')}")
    if rec["latency_s"] > rec["timeout_s"]:
        why.append("over caller timeout")
    if not rec["json_valid"]:
        why.append("invalid JSON")
    return why


# --- commands -------------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("build", "count", "run", "summary"))
    ap.add_argument("--out", type=Path, required=True)
    # The 5 eval companies in the e2e DB: HubSpot, Allbirds, Tartine, iTechPanda, Hypelead.
    ap.add_argument("--orgs", type=int, nargs="+", default=[910, 562, 690, 555, 879])
    ap.add_argument("--ctx", type=int)
    ap.add_argument("--calls", type=int, default=5)
    # The server's KV cache type for this run (set in its environment): f16 or q8_0.
    ap.add_argument("--kv", default="f16")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    prompts = a.out / "prompts.json"
    if a.cmd == "build":
        # Per caller, the longest prompt over every company: the real maximum.
        best: dict[str, dict[str, Any]] = {}
        for org in a.orgs:
            for w in build(org):
                size = len(w["system"]) + len(w["user"])
                if size > best.get(w["caller"], {}).get("chars", -1):
                    best[w["caller"]] = {**w, "chars": size, "org": org}
        prompts.write_text(json.dumps(list(best.values()), indent=1, ensure_ascii=False), "utf-8")
        for w in best.values():
            print(w["name"], w["org"], w["chars"], "chars", w["max_tokens"], "out")
        return
    work = json.loads(prompts.read_text("utf-8"))
    tokens_file = a.out / "tokens.json"
    if a.cmd == "count":
        # One token of output at a context large enough for every prompt: exact prompt size.
        tokens = {w["name"]: call(w, 16384, False, num_predict=1, timeout=600)["prompt_eval_count"]
                  for w in work}  # fmt: skip
        tokens_file.write_text(json.dumps(tokens, indent=1), "utf-8")
        print(tokens)
        return
    tokens = json.loads(tokens_file.read_text("utf-8"))
    if a.cmd == "run":
        assert a.ctx, "--ctx is required"
        log = a.out / f"ctx-{a.ctx}-{a.kv}.jsonl"
        with log.open("a", encoding="utf-8") as f:
            def write(rec: dict[str, Any]) -> None:
                f.write(json.dumps(rec) + "\n")
                f.flush()
                print(rec["workload"], rec["think"], rec.get("fails", ""), rec.get("latency_s"))

            fit = []
            for w in work:
                need = tokens[w["name"]] + w["max_tokens"]
                if need > a.ctx:
                    write({"workload": w["name"], "ctx": a.ctx, "think": None,
                           "does_not_fit": need, "fails": ["does not fit"]})  # fmt: skip
                    continue
                fit.append(w)
                for think in w["thinking"]:
                    for _ in range(a.calls):
                        rec = call(w, a.ctx, think)
                        write({**rec, "fails": passed(rec, tokens[w["name"]])})
            if fit:  # sustained: 3 back-to-back calls of the largest workload that fits
                w = max(fit, key=lambda w: tokens[w["name"]] + w["max_tokens"])
                for _ in range(3):
                    rec = call(w, a.ctx, w["thinking"][-1])
                    write({**rec, "sustained": True, "fails": passed(rec, tokens[w["name"]])})
        return
    summary(a.out, work, tokens)


def summary(out: Path, work: list[dict[str, Any]], tokens: dict[str, int]) -> None:
    sizes = sorted((p.stem.split("-", 1)[1] for p in out.glob("ctx-*.jsonl")),
                   key=lambda r: (int(r.split("-")[0]), r))  # "4096-f16"
    lines = ["| Workload | Prompt tok | Max out | " + " | ".join(map(str, sizes)) + " |",
             "| --- | --- | --- | " + " | ".join("---" for _ in sizes) + " |"]  # fmt: skip
    recs = {n: [json.loads(x) for x in (out / f"ctx-{n}.jsonl").read_text("utf-8").splitlines()]
            for n in sizes}  # fmt: skip
    for w in work:
        cells = []
        for n in sizes:
            mine = [r for r in recs[n] if r["workload"] == w["name"] and not r.get("sustained")]
            if any(r.get("does_not_fit") for r in mine):
                cells.append("does not fit")
            elif not mine:
                cells.append("not run")
            else:
                bad = [r for r in mine if r["fails"]]
                p95 = sorted(r["latency_s"] for r in mine)[int(0.95 * (len(mine) - 1))]
                vram = max(r.get("peak_vram_mib") or 0 for r in mine)
                cells.append(("PASS" if not bad else f"FAIL {len(bad)}/{len(mine)}: "
                              + "; ".join(sorted({f for r in bad for f in r["fails"]})))
                             + f" (p95 {p95}s, {vram} MiB)")  # fmt: skip
        lines.append(f"| {w['name']} | {tokens[w['name']]} | {w['max_tokens']} | "
                     + " | ".join(cells) + " |")  # fmt: skip
    (out / "matrix.md").write_text("\n".join(lines) + "\n", "utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
