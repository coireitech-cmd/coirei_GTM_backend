"""What a competitor pack is made of (analysis.py and its readers): a fact, cited or
unavailable for a stated reason, and one of the competitor's pages as stored."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .parse import ParsedPage


def fact(value: Any, citations: list[dict[str, Any]], status: str = "found",
         note: str | None = None) -> dict[str, Any]:  # fmt: skip
    return {"value": value, "citations": citations, "status": status, "note": note}


def unavailable(note: str) -> dict[str, Any]:
    return fact(None, [], "unavailable", note)


def cite(url: str, quote: str) -> dict[str, Any]:
    return {"url": url, "quote": quote}


@dataclass(frozen=True)
class SitePage:
    """One of a competitor's own pages: parsed, its raw HTML, how long it took to fetch
    and how big it was, and its sitemap <lastmod> if it had one."""

    url: str
    page: ParsedPage
    html: bytes
    duration_ms: int | None
    size: int | None
    lastmod: datetime | None
