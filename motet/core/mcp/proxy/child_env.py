"""
Motet - MCP child environment: what an MCP server process may see

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Builds the environment an MCP server starts with, on every exec
    backend that runs it in its seat: a plain subprocess, or a child
    in an image's root (an exported root, or an MCP server seat's own). An MCP server is
    third-party code, so it gets an allowlist and never the seat runtime's own
    environment, which holds platform secrets (the vault master key,
    database and cache URLs, provider API keys, the host agent token).

    The environment is three layers, later ones winning:

    1. A small base read from the seat runtime's environment: process basics
       (``PATH``, ``HOME``, locale, ``TZ``, ``TMPDIR``), proxy and CA
       bundle settings, and the non-secret runtime-tooling settings the
       images set for Node, Python, Chromium and Playwright.
    2. Names an operator lists in ``MOTET_MCP_CHILD_ENV_PASSTHROUGH``
       (comma-separated), copied from the seat runtime's environment. A
       ``MOTET_*`` name is refused there: platform settings never reach
       an MCP server.
    3. The service's own environment: the catalog ``env`` (with ``${VAR}``
       values already resolved) and the credentials injected for the
       instance. This is how a server receives what it needs.

Dependencies:
    - os: the seat runtime's environment and the passthrough setting
    - structlog: a warning when a passthrough name is refused

Usage:
    from motet.core.mcp.proxy.child_env import mcp_child_env

    env = mcp_child_env(server_config.env)
    proc = await asyncio.create_subprocess_exec(*cmd, env=env, ...)

Notes:
    - Callers: ``MotetMCPProxy._start_mcp_server`` (stdio) and
      ``HTTPMCPTransport._start_http_server``. A child in an image's root
      drops ``PATH`` so the image's own wins (``container_env_for_image``).
    - The MCP server seat backend sends only the service's environment
      across the seat link and does not use this module.
"""

from __future__ import annotations

import os
from typing import Dict, Mapping, Optional

import structlog

logger = structlog.get_logger(__name__)

PASSTHROUGH_SETTING = "MOTET_MCP_CHILD_ENV_PASSTHROUGH"

# Read from the seat runtime's environment when set. None of these carries a
# credential; each is something a runtime or a tool looks up to work.
BASE_KEYS = frozenset(
    {
        # process basics
        "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "LANG", "LANGUAGE", "TZ", "TMPDIR",
        # proxies and CA bundles
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
        # runtime tooling the images set
        "NODE_PATH", "NODE_ENV", "PYTHONPATH", "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE",
        "VIRTUAL_ENV", "PLAYWRIGHT_BROWSERS_PATH", "PLAYWRIGHT_HEADLESS", "CHROME_BIN", "CHROME_PATH",
        "DISPLAY",
    }
)
BASE_PREFIXES = ("LC_", "XDG_")
REFUSED_PASSTHROUGH_PREFIX = "MOTET_"


def passthrough_names(source: Optional[Mapping[str, str]] = None) -> frozenset:
    """The operator's extra names, minus any ``MOTET_*`` name (refused with a warning)."""
    env = os.environ if source is None else source
    raw = str(env.get(PASSTHROUGH_SETTING) or "")
    names = {n.strip() for n in raw.split(",") if n.strip()}
    refused = sorted(n for n in names if n.upper().startswith(REFUSED_PASSTHROUGH_PREFIX))
    if refused:
        logger.warning("mcp_child_env_passthrough_refused", names=refused, setting=PASSTHROUGH_SETTING)
    return frozenset(names.difference(refused))


def mcp_child_env(
    service_env: Optional[Mapping[str, str]] = None, *, source: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """The environment an MCP server starts with: base, operator passthrough, then the service's own."""
    env_in = os.environ if source is None else source
    allowed = BASE_KEYS | passthrough_names(env_in)
    env: Dict[str, str] = {
        key: str(value)
        for key, value in env_in.items()
        if key in allowed or key.startswith(BASE_PREFIXES)
    }
    for key, value in (service_env or {}).items():
        if value is not None:
            env[str(key)] = str(value)
    return env


def container_env_for_image(env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """``env`` without ``PATH``, for a child that runs in an image's root.

    The allowlisted child environment carries the seat runtime's ``PATH``, which
    would override the image's ``ENV`` and break images that prepend their
    own (a venv's ``/app/.venv/bin``); without it the image's ``PATH`` wins.
    """
    return {k: v for k, v in (env or {}).items() if k != "PATH"}


__all__ = ["BASE_KEYS", "BASE_PREFIXES", "PASSTHROUGH_SETTING", "container_env_for_image", "mcp_child_env",
           "passthrough_names"]
