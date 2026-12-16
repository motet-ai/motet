"""
Motet - HTTP GET Tool

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Builtin HTTP GET tool for the Motet distributed framework.
    Provides a sync ``run`` that awaits ``httpx.AsyncClient`` on a Taskiq
    command portal so the worker loop is not stuck on the request.

    The body is read up to ``http_get_max_bytes`` (5,000,000 by default);
    past that the read stops and ``text`` ends by saying so. An HTML page
    comes back as its readable text in light Markdown (``format: text``,
    the default) or as served (``format: raw``); JSON, plain text and other
    text types come back as served. A body that is not text (an image, a
    PDF, an archive, an Office file) is named, not decoded. A status outside
    200-299 opens ``text`` with an ``HTTP <status>`` line.

    Every address fetched passes ``egress_destination`` first: the domain
    lists, and every address the host resolves to must be public unless the
    stack allows private ones (``http_tool_allow_private``). The request
    then connects to the addresses that were checked.

    A redirect is followed, up to ``MAX_REDIRECTS`` hops, each address
    checked the same way before it is fetched; ``url`` in the result is
    then the address the body came from. A redirect to another host than
    the call named must resolve to public addresses whatever the setting:
    the page chose that host, not the caller. A redirect that is not
    followed (a refused or non-public address, a loop, too many hops)
    comes back as the redirect, its ``Location:`` line saying why.

Dependencies:
    - motet.core.tools.portal_http: portal-aware HTTP with a byte cap
    - motet.core.tools.html_text: HTML to readable text
    - motet.core.security.egress: egress_destination, the domain lists and the public-address rule
    - pydantic: Data validation and model definitions
    - Tool registry and protocol system

Usage:
    from motet.core.tools.builtin.http_get import run

    # Get HTTP content (registered as core.http_get by register())
    result = run({
        "url": "https://example.com",
        "timeout": 30,
        "format": "text",
    })

Notes:
    - Tool ``run`` stays sync. The GET awaits on a command portal.
    - An error in the domain or address check refuses the request
    - ``timeout`` covers the whole call: each hop of a redirect gets what
      is left of it
    - The host is resolved once, by the check; ``portal_request`` connects
      to those addresses (``pinned_addresses``), so a name that answers
      differently a moment later cannot move the request.
    - The whole result is stored as a tool artifact when it is large, and
      the loop shows the model its head with the offset to read on from.
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, Field

from ...security.egress import egress_destination
from ...constants import HTTP_MAX_CONNECTIONS, HTTP_MAX_KEEPALIVE_CONNECTIONS
from ...workers.observers import EventPriority
from ..cache_control import attach_snapshot_cache_control
from ..html_text import html_to_text, looks_like_html
from ..protocol import err
from ..registry import ToolRegistry
from ..portal_http import portal_request

HTTP_LIMITS = httpx.Limits(max_connections=HTTP_MAX_CONNECTIONS, max_keepalive_connections=HTTP_MAX_KEEPALIVE_CONNECTIONS)

#: How many redirects one call follows.
MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class Params(BaseModel):
    """The URL to fetch and how long to wait."""

    url: str = Field(..., description="Absolute http(s) URL to fetch.")
    timeout: float = Field(default=10, ge=0.1, le=60, description="Seconds to wait for the response (0.1-60, default 10).")
    format: Literal["text", "raw"] = Field(
        default="text",
        description=(
            "How an HTML page comes back: text (default) is its readable text with headings, lists and "
            "absolute links; raw is the markup as served. Use raw when the answer is in the markup: tag "
            "attributes, meta and Open Graph tags, image addresses, forms, embedded data in script tags "
            "(JSON-LD, a framework's page data), or HTML a parser or selector will read. Other content types "
            "come back as served either way."
        ),
    )


#: Subtypes read as text besides text/*: structured data a model reads. A subtype matches whole
#: (``application/json``) or as a structured-syntax suffix (``application/ld+json``), never as a substring:
#: ``application/vnd.openxmlformats-officedocument...`` is a zip archive.
_TEXT_SUBTYPES = frozenset({"json", "xml", "javascript", "ecmascript", "yaml", "x-yaml", "toml", "csv",
                            "x-www-form-urlencoded", "x-ndjson", "graphql", "sql", "x-sh"})


def _is_text(content_type: str, body: bytes = b"") -> bool:
    """Whether the body is read as text: by its content type, or with none, by having no NUL byte at its start."""
    kind = content_type.split(";", 1)[0].strip().lower()
    if not kind:
        return b"\x00" not in body[:2048]
    if kind.startswith("text/"):
        return True
    subtype = kind.split("/", 1)[-1]
    return subtype in _TEXT_SUBTYPES or subtype.rsplit("+", 1)[-1] in _TEXT_SUBTYPES


def _max_bytes() -> int:
    from ...config import get_config

    return max(int(getattr(get_config(), "http_get_max_bytes", 5_000_000) or 5_000_000), 1)


def _redirect_target(response: Any, url: str) -> Optional[str]:
    """The absolute http(s) address a redirect response points to, or None when it is not one."""
    if response.status_code not in _REDIRECT_STATUSES:
        return None
    location = str(response.headers.get("location") or "").strip()
    if not location:
        return None
    target = urljoin(url, location)
    return target if urlsplit(target).scheme in ("http", "https") else None


def _same_host(target: str, named: str) -> bool:
    """Whether a redirect ``target`` is on the host the call ``named``."""
    return (urlsplit(target).hostname or "").lower() == (urlsplit(named).hostname or "").lower()


def _body(response: Any, *, url: str, fmt: str, max_bytes: int, not_followed: str = "") -> Dict[str, Any]:
    """``text`` and ``title`` for the response body, as the model reads it.

    ``not_followed`` is why a redirect response was returned instead of the page it points to.
    """
    content_type = str(response.headers.get("content-type") or "")
    body = bytes(response.content) if isinstance(response.content, (bytes, bytearray)) else b""
    out: Dict[str, Any] = {"content_type": content_type, "bytes": len(body)}
    if body and not _is_text(content_type, body):
        out["text"] = (f"[{content_type.split(';', 1)[0] or 'binary'} body of {len(body):,} bytes: not text, so it is not shown. "
                       "core.http_get reads text, JSON and web pages.]")
        return out
    text = response.text
    if fmt == "text" and looks_like_html(content_type, body):
        title, text = html_to_text(text, base_url=url)
        if title:
            out["title"] = title
            text = f"# {title}\n\n{text}" if not text.startswith(f"# {title}") else text
    status = response.status_code
    if not 200 <= status < 300:
        # A redirect returned as itself: the model reads where it points and why it was not followed.
        location = str(response.headers.get("location") or "").strip()
        moved = f"\nLocation: {urljoin(url, location)}" if 300 <= status < 400 and location else ""
        if moved and not_followed:
            moved += f" (not followed: {not_followed})"
        text = f"HTTP {status}{moved}\n\n{text}"
    if getattr(response, "truncated", False):
        text += f"\n\n[stopped reading at {max_bytes:,} bytes; the response is longer]"
        out["truncated"] = True
    out["text"] = text
    return out


def _fmt(res: Dict[str, Any]) -> str:
    status = res.get("status") if "status" in res else res.get("error", "unknown")
    return f"http_get(status={status})"


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """HTTP GET. Awaits the Taskiq loop when a command portal is open."""
    url = params.get("url")
    timeout = float(params.get("timeout", 10))
    fmt = "raw" if params.get("format") == "raw" else "text"
    if not url:
        return err("url is required")
    refusal, addresses = egress_destination(url, tool_name="core.http_get")
    if refusal:
        return err(refusal)
    headers = {"User-Agent": "imf-bot/0.1"}
    try:
        from structlog.contextvars import get_contextvars  # type: ignore
        ctx = get_contextvars() or {}
        trace_id = ctx.get("trace_id")
    except Exception:
        trace_id = None
    if trace_id:
        headers["X-Trace-Id"] = str(trace_id)
    import time as _t
    _t0 = _t.perf_counter()
    try:
        max_bytes = _max_bytes()
        visited: List[str] = [url]
        not_followed = ""
        while True:
            # One timeout for the whole call: each hop gets what is left of it.
            left = max(timeout - (_t.perf_counter() - _t0), 0.1)
            r = portal_request(
                "GET",
                visited[-1],
                headers=headers,
                timeout=left,
                limits=HTTP_LIMITS,
                max_bytes=max_bytes,
                pinned_addresses=addresses or None,
            )
            target = _redirect_target(r, visited[-1])
            if target is None:
                break
            if target in visited:
                not_followed = "it leads back to an address already fetched"
            elif len(visited) > MAX_REDIRECTS:
                not_followed = f"more than {MAX_REDIRECTS} redirects"
            else:
                # The caller chose the host it named; another host is the page's choice, so it must be
                # public whatever the stack allows.
                refused, addresses = egress_destination(target, tool_name="core.http_get",
                                                        public_only=None if _same_host(target, url) else True)
                not_followed = refused or ""
            if not_followed:
                break
            visited.append(target)
        final_url = visited[-1]
        _dur = round((_t.perf_counter() - _t0) * 1000, 2)
        try:
            import structlog
            structlog.get_logger().info("http_get_done", url=url, status=r.status_code, ms=_dur,
                                        bytes=len(r.content or b""), truncated=getattr(r, "truncated", False),
                                        redirects=len(visited) - 1, redirect_not_followed=not_followed or None)
        except Exception:
            pass  # best-effort: logging must not fail
        result: Dict[str, Any] = {"status": r.status_code}
        if final_url != url:
            result["url"] = final_url
        result.update({"headers": r.headers,
                       **_body(r, url=final_url, fmt=fmt, max_bytes=max_bytes, not_followed=not_followed)})
        return attach_snapshot_cache_control("core.http_get", result)
    except Exception as e:
        _dur = round((_t.perf_counter() - _t0) * 1000, 2)
        try:
            import structlog
            structlog.get_logger().error("http_get_failed", url=url, error=str(e), ms=_dur)
        except Exception:
            pass  # best-effort: logging must not fail
        return err(f"HTTP request failed: {e}")


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.http_get",
        description=(
            "Send a plain HTTP GET to a URL, without running JavaScript. Use for "
            "REST/JSON APIs, raw files and simple static pages where speed "
            "matters. Do not use for JavaScript-heavy or bot-protected sites; "
            "core.http_get_browser renders those. Follows redirects. Returns "
            "the status code and the body: a web page as its readable text, "
            "other text as served, and url when a redirect led to another "
            "address. A long body shows its start, and where to read on with "
            "core.artifact_read."
        ),
        func=run,
        tool_schema=Params,
        triggers=["http_get:"],
        priority=EventPriority.LOW,
        estimate_tokens=lambda _: 100,
        observation_formatter=_fmt,
        breaker_failure_threshold=3,
        breaker_reset_timeout_seconds=20.0,
        max_retries=1,
        retry_backoff_seconds=0.5,
        category="http",
        data_types=["api", "web", "github", "rest", "json", "xml", "html"],
        keywords=["api", "github", "user", "profile", "repository", "http", "url", "fetch", "get", "request"],
        presentation={"activity": "Fetching a web address", "observation_clip": "head"},
    )


__all__ = ["register"]


