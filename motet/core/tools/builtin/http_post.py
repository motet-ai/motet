"""
Motet - HTTP POST Tool

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-02

Description:
    HTTP POST tool for the Motet distributed framework.
    Provides a sync ``run`` that awaits ``httpx.AsyncClient`` on a Taskiq
    command portal so the worker loop is not stuck on the request.

Dependencies:
    - motet.core.tools.portal_http: portal-aware HTTP
    - pydantic: Data validation and model definitions
    - typing: Type hints and annotations
    - Tool registry and protocol system

Usage:
    from motet.core.tools.builtin.http_post import run_http_post

    # POST data
    result = run_http_post({
        "url": "https://api.example.com/data",
        "data": {"key": "value"},
        "timeout": 30
    })

Notes:
    - Tool ``run`` stays sync. The POST awaits on a command portal.
    - Integrates with tool registry and protocol system
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import httpx
from pydantic import BaseModel, Field

from ...config import Config
from ...constants import HTTP_MAX_CONNECTIONS, HTTP_MAX_KEEPALIVE_CONNECTIONS
from ..protocol import err
from ..registry import ToolRegistry
from ..portal_http import portal_request


HTTP_LIMITS = httpx.Limits(max_connections=HTTP_MAX_CONNECTIONS, max_keepalive_connections=HTTP_MAX_KEEPALIVE_CONNECTIONS)


class Params(BaseModel):
    url: str
    data: Optional[Dict[str, Any]] = None
    json_body: Optional[Dict[str, Any]] = None
    timeout: float = Field(default=10, ge=0.1, le=60)


def _parse(ln: str, trig: str) -> Dict[str, Any]:
    return {"url": ln[len(trig):].strip()}


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """HTTP POST. Awaits the Taskiq loop when a command portal is open."""
    url = params.get("url")
    data = params.get("data")
    json_body = params.get("json") or params.get("json_body")
    timeout = float(params.get("timeout", 10))
    if not url:
        return err("url is required")
    try:
        cfg = Config()
        from ...security import is_host_allowed
        if not is_host_allowed(url, cfg.http_tool_allow_domains, cfg.http_tool_deny_domains):
            return err("domain not allowed" if cfg.http_tool_allow_domains else "domain denied")
    except Exception:
        pass  # fail-open: proceed if config unavailable
    headers = {"User-Agent": "imf-bot/0.1"}
    try:
        from structlog.contextvars import get_contextvars  # type: ignore
        ctx = get_contextvars() or {}
        trace_id = ctx.get("trace_id")
    except Exception:
        trace_id = None
    if trace_id:
        headers["X-Trace-Id"] = str(trace_id)
    r = portal_request(
        "POST",
        url,
        headers=headers,
        timeout=timeout,
        limits=HTTP_LIMITS,
        data=data,
        json=json_body,
    )
    return {"status": r.status_code, "headers": r.headers, "text": r.text[:5000]}


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.http_post",
        description="POST to a URL with optional form or JSON body",
        func=run,
        tool_schema=Params,
        triggers=["http_post:"],
        priority=4,
        estimate_tokens=lambda _: 100,
        parse_params=_parse,
        category="http",
        # and do not include in system context unless explicitly enabled
        contextualize_observation=False,
    )


__all__ = ["register"]


