"""One gate for every model call, the context guard, and the call log.

The laptop GPU holds one model and serves one call at a time well; two at once
spill it out of VRAM. So every model call in the process (``PageReader.complete``,
sync, from threads; ``ChatModel.complete``, async) takes the single slot of
``GATE`` first:

* At most ``llm.max_waiting`` callers wait; one more gets ``LlmBusy`` at once,
  and a caller that waits ``llm.wait_timeout`` seconds gets ``LlmBusy`` too.
* An async caller cancelled while it waits never leaks the slot: the slot it
  is handed afterwards is released at once.
* ``llm.coordination = "postgres"``: after the process slot the call also takes
  a session advisory lock on a connection of its own, polled until the wait
  deadline, so several worker processes stay sequential. The lock is released
  after the call, or by Postgres when the holder's connection dies.

``check_context`` refuses a prompt whose estimated tokens plus the answer's budget
exceed ``llm.context_tokens`` before any request: the server would truncate it.
A reply whose prompt token count shows it was truncated anyway counts as failed.

``bind`` sets who a call is for (company, job, workflow) and where it is logged;
inside it every call writes one ``inference_call`` row (model, digest, input hash,
status, latency, tokens) whose start and end times show the gate held.

Every error here subclasses ``LlmError``, which ``extract.llm`` and ``market.llm``
re-export, so each caller's existing fallback for a failed call applies unchanged.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import math
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import Engine, delete, func, insert, select, text

from .config import LlmSettings

# Measured on the benchmark prompts (reports/llm-bench-2026-12-01/tokens.json): the
# callers' real prompts run 3.5-4.5 characters a token for Qwen3. 3 over-counts, so the
# guard refuses a little early rather than let the server truncate.
# ponytail: a character estimate; use the model's tokenizer if it ever lets one through.
CHARS_PER_TOKEN = 3.0
RETENTION_DAYS = 90  # the call log, and the reasoning workflows' cache in it
_PG_LOCK_KEY = 0x67746D69  # "gtmi": the one inference lock
_PG_POLL_SECONDS = 0.2


class LlmError(Exception):
    pass


class LlmBusy(LlmError):
    """No slot within the wait limits; nothing was sent."""


class LlmTimeout(LlmError):
    """The call (or the job's inference time) ran out."""


class LlmContextError(LlmError):
    """The prompt and answer budget do not fit the model's context; nothing was sent."""


class LlmModelDown(LlmError):
    """The endpoint could not be reached, or answered with a server error, after its one
    retry."""


class LlmInvalidOutput(LlmError):
    """The model answered, but the answer failed its workflow's checks."""


def estimate_tokens(*texts: str) -> int:
    return math.ceil(sum(len(t) for t in texts) / CHARS_PER_TOKEN)


def check_context(s: LlmSettings, system: str, user: str, max_tokens: int) -> int:
    """The prompt's estimated tokens; ``LlmContextError`` when it and ``max_tokens``
    exceed ``s.context_tokens``."""
    prompt = estimate_tokens(system, user)
    if prompt + max_tokens > s.context_tokens:
        raise LlmContextError(f"prompt ~{prompt} + answer {max_tokens} tokens exceed the "
                              f"context of {s.context_tokens}")  # fmt: skip
    return prompt


def truncated(prompt_tokens: Any, max_tokens: int, s: LlmSettings) -> bool:
    """Whether a reply's prompt token count shows the server cut the prompt: the prompt
    and the answer budget could not both have fit its context."""
    return isinstance(prompt_tokens, int) and prompt_tokens + max_tokens > s.context_tokens


# --- the gate ---------------------------------------------------------------------------


class Gate:
    """``capacity`` slots, shared by threads and event loops of one process."""

    def __init__(self, capacity: int = 1) -> None:
        self._cond = threading.Condition()
        self._free = capacity
        self._waiting = 0

    def acquire(self, wait_timeout: float, max_waiting: int) -> None:
        with self._cond:
            if self._free == 0 and self._waiting >= max_waiting:
                raise LlmBusy(f"{self._waiting} calls already waiting")
            self._waiting += 1
            try:
                if not self._cond.wait_for(lambda: self._free > 0, timeout=wait_timeout):
                    raise LlmBusy(f"no slot within {wait_timeout:g} s")
                self._free -= 1
            finally:
                self._waiting -= 1

    def release(self) -> None:
        with self._cond:
            self._free += 1
            self._cond.notify()

    @contextmanager
    def slot(self, s: LlmSettings, wait: float | None = None) -> Iterator[None]:
        wait = s.wait_timeout if wait is None else wait
        deadline = time.monotonic() + wait
        self.acquire(wait, s.max_waiting)
        try:
            with _pg_lock(s, deadline):
                yield
        finally:
            self.release()

    @asynccontextmanager
    async def aslot(self, s: LlmSettings, wait: float | None = None) -> AsyncIterator[None]:
        wait = s.wait_timeout if wait is None else wait
        deadline = time.monotonic() + wait
        waiter = asyncio.ensure_future(asyncio.to_thread(self.acquire, wait,
                                                         s.max_waiting))  # fmt: skip
        try:
            await asyncio.shield(waiter)
        except asyncio.CancelledError:
            # The thread may still be handed the slot: give it back the moment it is.
            waiter.add_done_callback(
                lambda w: None if w.cancelled() or w.exception() else self.release())
            raise
        try:
            async with _apg_lock(s, deadline):
                yield
        finally:
            self.release()


GATE = Gate()


def _pg_try(conn: Any) -> bool:
    return bool(conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": _PG_LOCK_KEY})
                .scalar())  # fmt: skip


@contextmanager
def _pg_lock(s: LlmSettings, deadline: float) -> Iterator[None]:
    """The cross-process lock in ``postgres`` mode (nothing in ``process`` mode)."""
    if s.coordination != "postgres":
        yield
        return
    engine = current().engine
    if engine is None:
        raise LlmError("llm.coordination = postgres needs a bound database (inference.bind)")
    with engine.connect() as conn:  # held for the call: the lock lives on this session
        while not _pg_try(conn):
            if time.monotonic() >= deadline:
                raise LlmBusy("another process holds the inference lock")
            time.sleep(_PG_POLL_SECONDS)
        try:
            yield
        finally:
            conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _PG_LOCK_KEY})
            conn.commit()


@asynccontextmanager
async def _apg_lock(s: LlmSettings, deadline: float) -> AsyncIterator[None]:
    if s.coordination != "postgres":
        yield
        return
    lock = _pg_lock(s, deadline)
    await asyncio.to_thread(lock.__enter__)
    try:
        yield
    finally:
        await asyncio.to_thread(lock.__exit__, None, None, None)


# --- who a call is for, and its log -----------------------------------------------------


@dataclass(frozen=True)
class CallContext:
    engine: Engine | None = None
    organization_id: int | None = None
    job_id: int | None = None
    workflow: str | None = None
    # time.monotonic() after which no call starts (the job's inference budget).
    deadline: float | None = None


_CALL: contextvars.ContextVar[CallContext] = contextvars.ContextVar("inference_call")
_UNBOUND = CallContext()


@contextmanager
def bind(engine: Engine | None, organization_id: int | None = None, job_id: int | None = None,
         workflow: str | None = None, inference_seconds: float | None = None
         ) -> Iterator[None]:  # fmt: skip
    """Model calls inside are for this company, job and workflow, and logged to
    ``engine``'s ``inference_call``. Threads started by ``asyncio.to_thread`` inherit it.
    ``inference_seconds``: the time all of them may take, waiting included; a call
    gets only what is left (``LlmTimeout`` once it is spent)."""
    deadline = None if inference_seconds is None else time.monotonic() + inference_seconds
    token = _CALL.set(CallContext(engine, organization_id, job_id, workflow, deadline))
    try:
        yield
    finally:
        _CALL.reset(token)


def current() -> CallContext:
    return _CALL.get(_UNBOUND)


def left(limit: float) -> float:
    """``limit`` seconds, or less when the bound inference deadline is nearer;
    ``LlmTimeout`` when it has passed."""
    deadline = current().deadline
    if deadline is None:
        return limit
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LlmTimeout("the job's inference time is spent")
    return min(limit, remaining)


_DIGESTS: dict[tuple[str, str], str] = {}


def model_digest(s: LlmSettings, client: httpx.Client | None = None) -> str:
    """The served model's digest (Ollama ``/api/tags``), read once per process; "" when
    the endpoint does not say (not Ollama, or down)."""
    key = (s.base_url, s.model)
    if key not in _DIGESTS:
        root = s.base_url.rstrip("/").removesuffix("/v1")
        try:
            get = client.get if client is not None else httpx.get
            models = get(f"{root}/api/tags", timeout=5).json().get("models", [])
            _DIGESTS[key] = next((str(m.get("digest", "")) for m in models
                                  if s.model in (m.get("name"), m.get("model"))), "")  # fmt: skip
        except (httpx.HTTPError, ValueError, AttributeError):
            _DIGESTS[key] = ""
    return _DIGESTS[key]


def model_tag(s: LlmSettings) -> str:
    """The model a cached answer came from, with its build when the call is bound (the
    worker's): a cache keyed by it misses once the model or its weights change."""
    return f"{s.model}@{model_digest(s) if current().engine is not None else ''}"


@dataclass
class Call:
    """One model call being made: filled in as it goes, logged when it ends."""

    model: str
    input_sha256: str
    prompt_version: str | None = None
    digest: str = ""
    status: str = "error"
    started_at: datetime | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    error: str | None = None
    # Seconds the request may take: the timeout, cut to the inference deadline.
    timeout: float = 0.0
    # A workflow's validated answer, what it cited, and how many items it dropped.
    output: Any = None
    context_refs: Any = None
    dropped: int = 0
    t0: float = field(default_factory=time.monotonic)

    def row(self, ctx: CallContext) -> dict[str, Any]:
        return {"organization_id": ctx.organization_id, "job_id": ctx.job_id,
                "workflow": ctx.workflow, "model": self.model, "model_digest": self.digest,
                "prompt_version": self.prompt_version, "input_sha256": self.input_sha256,
                "status": self.status, "error": self.error, "output": self.output,
                "context_refs": self.context_refs, "dropped": self.dropped,
                "latency_ms": int((time.monotonic() - self.t0) * 1000),
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "started_at": self.started_at, "finished_at": datetime.now(UTC)}  # fmt: skip


def input_hash(system: str, user: str) -> str:
    return hashlib.sha256(f"{system}\n\x00{user}".encode()).hexdigest()


def log_call(call: Call) -> None:
    """Write ``call`` to the bound ``inference_call`` (nothing when unbound)."""
    ctx = current()
    if ctx.engine is None:
        return
    from .db.models import InferenceCall

    with ctx.engine.begin() as conn:
        conn.execute(insert(InferenceCall).values(call.row(ctx)))


_STATUS = ((LlmBusy, "busy"), (LlmTimeout, "timeout"), (LlmContextError, "too_long"),
           (LlmInvalidOutput, "invalid"), (LlmError, "error"))  # fmt: skip


def _failed(call: Call, exc: LlmError) -> None:
    call.status = next(name for kind, name in _STATUS if isinstance(exc, kind))
    call.error = call.error or str(exc)


def _start(s: LlmSettings, call: Call, system: str, user: str, max_tokens: int) -> None:
    if current().engine is not None:
        call.digest = model_digest(s)
    check_context(s, system, user, max_tokens)


@contextmanager
def guarded(s: LlmSettings, system: str, user: str, max_tokens: int,
            prompt_version: str | None = None, key: str | None = None
            ) -> Iterator[Call]:  # fmt: skip
    """One sync model call: refused when it does not fit the context, made inside the
    gate within the inference deadline, logged however it ends. The body sends with
    ``call.timeout`` and sets ``status`` ("answered") and tokens. ``key``: the logged
    input hash (a workflow's cache key) instead of the prompt's."""
    call = Call(s.model, key or input_hash(system, user), prompt_version)
    try:
        _start(s, call, system, user, max_tokens)
        with GATE.slot(s, left(s.wait_timeout)):
            call.started_at, call.t0 = datetime.now(UTC), time.monotonic()
            call.timeout = left(s.timeout)
            yield call
    except LlmError as exc:
        _failed(call, exc)
        raise
    finally:
        log_call(call)


@asynccontextmanager
async def aguarded(s: LlmSettings, system: str, user: str, max_tokens: int,
                   prompt_version: str | None = None) -> AsyncIterator[Call]:  # fmt: skip
    """``guarded`` for an async caller."""
    call = Call(s.model, input_hash(system, user), prompt_version)
    try:
        await asyncio.to_thread(_start, s, call, system, user, max_tokens)
        async with GATE.aslot(s, left(s.wait_timeout)):
            call.started_at, call.t0 = datetime.now(UTC), time.monotonic()
            call.timeout = left(s.timeout)
            yield call
    except LlmError as exc:
        _failed(call, exc)
        raise
    finally:
        await asyncio.to_thread(log_call, call)


def prune_calls(engine: Engine, days: int = RETENTION_DAYS) -> int:
    """Delete call log rows older than ``days`` (``gtm-crawl --prune``)."""
    from .db.models import InferenceCall

    with engine.begin() as conn:
        result = conn.execute(delete(InferenceCall).where(
            InferenceCall.created_at < func.now() - func.make_interval(0, 0, 0, days)))  # fmt: skip
    return int(result.rowcount or 0)


def send_error(exc: httpx.HTTPError) -> tuple[LlmError, bool]:
    """What a failed request is, and whether to send it once more: only when it never
    reached the model (a connect error). A read timeout is not resent, so one call is
    capped at its timeout, not double it."""
    if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
        return LlmModelDown(f"{type(exc).__name__}: {exc}"), True
    if isinstance(exc, httpx.TimeoutException):
        return LlmTimeout(f"{type(exc).__name__}: no answer in time"), False
    return LlmError(f"{type(exc).__name__}: {exc}"), False


RETRY_STATUSES = (500, 502, 503, 504)  # the server's own error: sent once more


def status_error(code: int) -> LlmError:
    """A non-200 reply: a server error (after its retry) means the model is down."""
    kind = LlmModelDown if code in RETRY_STATUSES else LlmError
    return kind(f"HTTP {code}")  # never the body: it may echo the prompt


def workflow_key(workflow: str, prompt_version: str, schema_version: str, digest: str,
                 context: Any) -> str:  # fmt: skip
    """A workflow call's cache key: the same workflow, prompt, schema, model build and
    context (canonical JSON) give the same answer, so it is asked once."""
    canon = json.dumps([workflow, prompt_version, schema_version, digest, context],
                       sort_keys=True, separators=(",", ":"), default=str)  # fmt: skip
    return hashlib.sha256(canon.encode()).hexdigest()


def reuse(engine: Engine, organization_id: int, key: str) -> tuple[Any, int | None] | None:
    """The validated output and job of the company's last call under ``key``; None when
    there is none (the inputs changed, or the model, prompt or schema did)."""
    from .db.models import InferenceCall

    with engine.connect() as conn:
        row = conn.execute(
            select(InferenceCall.output, InferenceCall.job_id)
            .where(InferenceCall.organization_id == organization_id,
                   InferenceCall.input_sha256 == key, InferenceCall.status == "valid")
            .order_by(InferenceCall.id.desc()).limit(1)
        ).one_or_none()  # fmt: skip
    return (row.output, row.job_id) if row is not None else None
