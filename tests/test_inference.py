"""The one inference gate (inference.py): sync and async callers never overlap, waiting
is bounded, a cancelled waiter leaks nothing, an oversize prompt is never sent, and
every call is logged under its job."""

import asyncio
import json
import threading
import time
from dataclasses import replace

import httpx
import pytest
from sqlalchemy import Engine, delete, insert, select, text

from gtm_crawler import inference
from gtm_crawler.config import LlmSettings, MarketSettings
from gtm_crawler.db.models import InferenceCall, Organization
from gtm_crawler.extract.llm import PageReader
from gtm_crawler.inference import Gate, LlmBusy, LlmContextError, LlmError
from gtm_crawler.market.llm import ChatModel

LLM = LlmSettings(base_url="http://localhost:11434/v1", model="qwen3:8b", context_tokens=4096)
MARKET = MarketSettings(llm_base_url="http://localhost:11434/v1", llm_model="qwen3:8b")


def reply(content: str = "{}", prompt_tokens: int = 10) -> httpx.Response:
    return httpx.Response(200, json={
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 3}})  # fmt: skip


class Spans:
    """When each request was being answered: overlapping spans mean two calls at once."""

    def __init__(self) -> None:
        self.spans: list[tuple[float, float]] = []
        self.lock = threading.Lock()

    def add(self, start: float) -> None:
        with self.lock:
            self.spans.append((start, time.monotonic()))

    def overlap(self) -> bool:
        s = sorted(self.spans)
        return any(b[0] < a[1] for a, b in zip(s, s[1:], strict=False))


def test_two_threads_never_call_at_once() -> None:
    spans = Spans()

    def handler(request: httpx.Request) -> httpx.Response:
        start = time.monotonic()
        time.sleep(0.15)
        spans.add(start)
        return reply()

    readers = [PageReader(LLM, httpx.MockTransport(handler)) for _ in range(2)]
    threads = [threading.Thread(target=r.complete, args=("s", "u", 10)) for r in readers * 2]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(spans.spans) == 4
    assert not spans.overlap()


def test_sync_and_async_callers_share_the_gate() -> None:
    spans = Spans()

    def handler(request: httpx.Request) -> httpx.Response:
        start = time.monotonic()
        time.sleep(0.15)
        spans.add(start)
        return reply("The figure is stated [ev_0123456789ab].")

    async def ahandler(request: httpx.Request) -> httpx.Response:
        start = time.monotonic()
        await asyncio.sleep(0.15)
        spans.add(start)
        return reply("x")

    reader = PageReader(LLM, httpx.MockTransport(handler))
    model = ChatModel(MARKET, httpx.MockTransport(ahandler), LLM)

    async def run() -> None:
        await asyncio.gather(model.complete("u", 10), model.complete("u", 10),
                             asyncio.to_thread(reader.complete, "s", "u", 10),
                             asyncio.to_thread(reader.complete, "s", "u", 10))  # fmt: skip
        await model.aclose()

    asyncio.run(run())
    assert len(spans.spans) == 4
    assert not spans.overlap()


def test_a_cancelled_async_waiter_leaves_the_gate_free() -> None:
    gate = Gate()
    s = replace(LLM, wait_timeout=5)

    async def run() -> None:
        gate.acquire(1, 4)  # someone else holds the slot
        waiter = asyncio.ensure_future(gate.aslot(s).__aenter__())
        await asyncio.sleep(0.1)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        gate.release()  # the holder finishes: the cancelled waiter's thread takes the slot
        await asyncio.sleep(0.2)  # ... and gives it straight back

    asyncio.run(run())
    t0 = time.monotonic()
    gate.acquire(0.5, 4)  # free at once, not after the wait timeout
    assert time.monotonic() - t0 < 0.1
    gate.release()


def test_one_caller_more_than_may_wait_is_refused_at_once() -> None:
    gate = Gate()
    gate.acquire(1, 2)
    def wait() -> None:
        gate.acquire(2, 2)
        gate.release()

    waiting = [threading.Thread(target=wait) for _ in range(2)]
    for t in waiting:
        t.start()
    time.sleep(0.1)
    t0 = time.monotonic()
    with pytest.raises(LlmBusy, match="already waiting"):
        gate.acquire(5, 2)
    assert time.monotonic() - t0 < 0.05
    gate.release()
    for t in waiting:
        t.join()


def test_a_wait_past_the_timeout_is_busy() -> None:
    gate = Gate()
    gate.acquire(1, 4)
    t0 = time.monotonic()
    with pytest.raises(LlmBusy, match="no slot within"):
        gate.acquire(0.3, 4)
    assert 0.3 <= time.monotonic() - t0 < 0.8
    gate.release()


def test_busy_is_an_llm_error_so_callers_fall_back() -> None:
    assert issubclass(LlmBusy, LlmError) and issubclass(LlmContextError, LlmError)
    from gtm_crawler.extract import llm as page_llm
    from gtm_crawler.market import llm as market_llm

    assert page_llm.LlmError is LlmError and market_llm.LlmError is LlmError


def test_an_oversize_prompt_is_never_sent() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return reply()

    reader = PageReader(replace(LLM, context_tokens=4096), httpx.MockTransport(handler))
    with pytest.raises(LlmContextError, match="exceed the context of 4096"):
        reader.complete("s", "x" * 3000, 8000)
    with pytest.raises(LlmContextError):
        reader.complete("s", "x" * 12_000, 100)
    assert sent == []
    reader.complete("s", "x" * 3000, 600)  # fits
    assert len(sent) == 1


def test_a_reply_cut_to_fit_the_context_fails() -> None:
    reader = PageReader(replace(LLM, context_tokens=4096),
                        httpx.MockTransport(lambda r: reply(prompt_tokens=4000)))  # fmt: skip
    with pytest.raises(LlmContextError, match="cut"):
        reader.complete("s", "short", 600)


def test_every_call_is_logged_under_its_job(engine: Engine) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3:8b",
                                                         "digest": "abc123"}]})  # fmt: skip
        assert json.loads(request.content)["model"] == "qwen3:8b"
        return reply()

    with engine.begin() as c:
        org = c.execute(insert(Organization).values(
            name="Gate Co", registrable_domain="gate-co.example").returning(Organization.id)
        ).scalar_one()  # fmt: skip
        c.execute(delete(InferenceCall))
    inference._DIGESTS[(LLM.base_url, LLM.model)] = "abc123"  # read once per process
    reader = PageReader(LLM, httpx.MockTransport(handler))
    with inference.bind(engine, org, 77, "strategy"):
        reader.complete("s", "u", 10)
        with pytest.raises(LlmContextError):
            reader.complete("s", "x" * 20_000, 10)
    reader.complete("s", "u", 10)  # unbound: not logged
    with engine.connect() as c:
        rows = c.execute(select(InferenceCall).order_by(InferenceCall.id)).all()
    assert [(r.organization_id, r.job_id, r.workflow, r.status, r.model_digest)
            for r in rows] == [(org, 77, "strategy", "answered", "abc123"),
                               (org, 77, "strategy", "too_long", "abc123")]  # fmt: skip
    assert rows[0].prompt_tokens == 10 and rows[0].started_at <= rows[0].finished_at
    assert rows[1].started_at is None  # never held the gate


def test_postgres_mode_serializes_processes_and_frees_a_dead_holder(engine: Engine) -> None:
    s = replace(LLM, coordination="postgres", wait_timeout=0.6)
    gate = Gate()  # a second process's gate: only the database lock is shared
    other = engine.connect()  # another process holding the lock
    assert other.execute(text("SELECT pg_try_advisory_lock(:k)"),
                         {"k": inference._PG_LOCK_KEY}).scalar()  # fmt: skip
    with inference.bind(engine), pytest.raises(LlmBusy, match="another process"):
        with gate.slot(s):
            pass
    other.invalidate()  # the holder dies: Postgres drops its session and the lock
    other.close()
    with inference.bind(engine), gate.slot(s):
        with engine.connect() as c:  # held now by this call
            assert not c.execute(text("SELECT pg_try_advisory_lock(:k)"),
                                 {"k": inference._PG_LOCK_KEY}).scalar()  # fmt: skip
    with engine.connect() as c:  # and released after it
        assert c.execute(text("SELECT pg_try_advisory_lock(:k)"),
                         {"k": inference._PG_LOCK_KEY}).scalar()  # fmt: skip
        c.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": inference._PG_LOCK_KEY})


def test_postgres_mode_needs_a_database() -> None:
    with pytest.raises(LlmError, match="bound database"), Gate().slot(
            replace(LLM, coordination="postgres")):  # fmt: skip
        pass


def test_prune_drops_calls_past_ninety_days(engine: Engine) -> None:
    row = {"model": "m", "input_sha256": "h", "status": "answered", "latency_ms": 1,
           "finished_at": text("now()")}  # fmt: skip
    with engine.begin() as c:
        c.execute(delete(InferenceCall))
        c.execute(insert(InferenceCall).values(**row))
        old = text("now() - interval '91 days'")
        c.execute(insert(InferenceCall).values(**row, created_at=old))
    assert inference.prune_calls(engine) == 1
    with engine.connect() as c:
        assert c.execute(select(InferenceCall.id)).all() != []


def test_a_read_timeout_is_sent_once_and_is_a_timeout() -> None:
    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(1)
        raise httpx.ReadTimeout("slow", request=request)

    reader = PageReader(LLM, httpx.MockTransport(handler))
    with pytest.raises(inference.LlmTimeout):
        reader.complete("s", "u", 10)
    assert sent == [1]


def test_a_connect_error_or_server_error_is_sent_once_more_but_not_a_refusal() -> None:
    for status, expected in ((503, 2), (500, 2), (429, 1), (400, 1)):
        sent: list[int] = []

        def handler(request: httpx.Request, status: int = status,
                    sent: list[int] = sent) -> httpx.Response:  # fmt: skip
            sent.append(1)
            return httpx.Response(status)

        with pytest.raises(LlmError):
            PageReader(LLM, httpx.MockTransport(handler)).complete("s", "u", 10)
        assert len(sent) == expected, status


def test_failures_are_typed() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(inference.LlmModelDown):
        PageReader(LLM, httpx.MockTransport(down)).complete("s", "u", 10)
    with pytest.raises(inference.LlmModelDown):
        asyncio.run(ChatModel(MARKET, httpx.MockTransport(down)).complete("u", 10))
    for status, kind in ((503, inference.LlmModelDown), (400, LlmError)):
        def handler(request: httpx.Request, status: int = status) -> httpx.Response:
            return httpx.Response(status)

        with pytest.raises(kind) as got:
            PageReader(LLM, httpx.MockTransport(handler)).complete("s", "u", 10)
        assert (type(got.value) is inference.LlmModelDown) == (status == 503)
    reader = PageReader(LLM, httpx.MockTransport(lambda r: reply('{"x": 1}')))
    with pytest.raises(inference.LlmInvalidOutput):
        reader.complete("s", "u", 10, check=lambda text: (None, False, 1))
    assert reader.complete("s", "u", 10, check=lambda text: ({"x": 1}, True, 0)) == '{"x": 1}'
    assert issubclass(inference.LlmModelDown, LlmError)  # callers that catch LlmError hold
    assert issubclass(inference.LlmInvalidOutput, LlmError)


def test_calls_get_only_the_time_left_and_none_once_it_is_spent() -> None:
    timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"]["read"])
        time.sleep(0.6)
        return reply()

    reader = PageReader(replace(LLM, timeout=120), httpx.MockTransport(handler))
    t0 = time.monotonic()
    with inference.bind(None, inference_seconds=1.0):
        reader.complete("s", "u", 10)
        reader.complete("s", "u", 10)  # starts with ~0.4 s left: its timeout is cut to that
        with pytest.raises(inference.LlmTimeout, match="spent"):
            reader.complete("s", "u", 10)  # nothing left: not sent
    assert len(timeouts) == 2
    assert timeouts[0] <= 1.0 and timeouts[1] <= 0.45
    assert time.monotonic() - t0 < 1.0 + 0.6 + 0.3  # the deadline plus one call at most


def test_a_cache_entry_is_reused_until_model_prompt_schema_or_context_change(
        engine: Engine) -> None:  # fmt: skip
    key = inference.workflow_key("performance", "p1", "s1", "digest-a", {"facts": [1, 2]})
    assert key == inference.workflow_key("performance", "p1", "s1", "digest-a",
                                         {"facts": [1, 2]})  # fmt: skip
    for other in (("performance", "p1", "s1", "digest-b", {"facts": [1, 2]}),
                  ("performance", "p2", "s1", "digest-a", {"facts": [1, 2]}),
                  ("performance", "p1", "s2", "digest-a", {"facts": [1, 2]}),
                  ("performance", "p1", "s1", "digest-a", {"facts": [1, 3]}),
                  ("funnel", "p1", "s1", "digest-a", {"facts": [1, 2]})):  # fmt: skip
        assert inference.workflow_key(*other) != key
    with engine.begin() as c:
        org = c.execute(insert(Organization).values(name="Cache Co").returning(
            Organization.id)).scalar_one()  # fmt: skip
        row = {"model": "m", "status": "valid", "latency_ms": 1, "finished_at": text("now()"),
               "organization_id": org, "input_sha256": key}  # fmt: skip
        c.execute(insert(InferenceCall).values(**row, job_id=5, output={"a": 1}))
        c.execute(insert(InferenceCall).values(**{**row, "status": "invalid"}, job_id=6,
                                               output={"a": 2}))  # fmt: skip
    assert inference.reuse(engine, org, key) == ({"a": 1}, 5)
    assert inference.reuse(engine, org + 1, key) is None  # another company's is not reused
    assert inference.reuse(engine, org, "other") is None


def test_strategy_and_voc_caches_are_keyed_by_the_real_model() -> None:
    from gtm_crawler.strategy import cache_key
    from gtm_crawler.voc import _key

    a = PageReader(LLM)
    b = PageReader(replace(LLM, model="qwen3:14b"))
    assert cache_key(a, "s", "u") != cache_key(b, "s", "u")
    assert _key("text", {"price": "x"}, inference.model_tag(a.s)) != _key(
        "text", {"price": "x"}, inference.model_tag(b.s))  # fmt: skip
    inference._DIGESTS[(LLM.base_url, LLM.model)] = "build-1"
    try:
        with inference.bind(object()):  # type: ignore[arg-type]  # bound: the build counts
            one = cache_key(a, "s", "u")
            inference._DIGESTS[(LLM.base_url, LLM.model)] = "build-2"
            assert cache_key(a, "s", "u") != one
    finally:
        inference._DIGESTS.pop((LLM.base_url, LLM.model))
