"""One way to call Meta's Graph API for anything that changes a company's ads: every
call is timed (``steps``), and every write (any method but GET) leaves a ``meta_write``
row (who asked, what, the object's state before when the caller knows it, Meta's
answer). The token is sent as a header only, so it is in no row."""

from __future__ import annotations

import time
from typing import Any

import httpx
from sqlalchemy import Engine, insert
from starlette.concurrency import run_in_threadpool

from .db.models import MetaWrite

# Request fields too big or too private for the audit row: kept as their length.
UNLOGGED = ("bytes",)


class PublishError(Exception):
    pass


def _audit(engine: Engine, row: dict[str, Any]) -> None:
    with engine.begin() as c:
        c.execute(insert(MetaWrite).values(**row))


class Meta:
    def __init__(self, client: httpx.AsyncClient, base: str, token: str,
                 engine: Engine | None = None, organization_id: int = 0,
                 connection_id: int = 0, actor: str = "",
                 recommendation_id: int | None = None) -> None:  # fmt: skip
        self.client, self.base, self.token = client, base, token
        self.engine, self.actor = engine, actor
        self.who = {"organization_id": organization_id, "connection_id": connection_id,
                    "recommendation_id": recommendation_id}  # fmt: skip
        self.steps: list[dict[str, Any]] = []

    async def call(self, method: str, path: str, label: str,
                   data: dict[str, Any] | None = None, token: str | None = None,
                   params: dict[str, Any] | None = None,
                   before: dict[str, Any] | None = None) -> Any:  # fmt: skip
        """Meta's JSON answer; PublishError naming ``label`` when Meta refuses. ``token``:
        another token for this call (a Page's)."""
        t0 = time.monotonic()
        body: Any = None
        error: str | None = None
        try:
            got = await self.client.request(
                method, f"{self.base}/{path}", data=data, params=params,
                headers={"Authorization": f"Bearer {token or self.token}"})  # fmt: skip
            body = got.json()
            if got.status_code != 200:
                err = (body.get("error") or {}) if isinstance(body, dict) else {}
                detail = err.get("error_user_msg") or err.get("message") or got.status_code
                error = f"Meta refused the {label}: {detail}"
        except (httpx.HTTPError, ValueError) as exc:
            error = f"Meta could not be reached for the {label}: {exc}"
        self.steps.append({"object": label, "ms": round((time.monotonic() - t0) * 1000)})
        if method != "GET" and self.engine is not None:
            request = {k: (f"<{len(str(v))} chars>" if k in UNLOGGED else v)
                       for k, v in (data or {}).items()}  # fmt: skip
            await run_in_threadpool(_audit, self.engine, {
                **self.who, "actor": self.actor, "method": method, "object_path": path,
                "before": before, "request": request,
                "response": body if isinstance(body, dict) else None,
                "ok": error is None, "error": error})  # fmt: skip
        if error:
            raise PublishError(error)
        return body
