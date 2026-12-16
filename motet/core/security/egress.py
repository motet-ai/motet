"""
Motet - Egress Security

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    Host allow/deny checks for the builtin outbound HTTP tools
    (``core.http_get``, ``core.http_post``, ``core.http_get_browser``).
    ``is_host_allowed`` evaluates a
    URL's host against comma-separated allow and deny lists.
    ``egress_refusal`` is the domain check: it reads
    ``http_tool_allow_domains`` / ``http_tool_deny_domains`` from the
    settings. ``address_refusal`` is the address rule: every address the
    host resolves to must be public (not loopback, link-local, private or
    reserved), and it answers the addresses it checked. ``egress_destination``
    is the one check those tools call before sending a request: the domain
    lists, then the address rule unless the stack allows private addresses
    (``http_tool_allow_private``). Each fails closed, so an error in a
    check refuses the request instead of letting it through.

Dependencies:
    - urllib.parse: URL parsing and hostname extraction
    - socket: the resolver the address rule asks
    - structlog: error log when a check itself fails
    - motet.core.config: the allow and deny lists and the private-address setting (imported on call)
    - motet_sdk.process.egress_proxy: refused_address, what a public address is

Usage:
    from motet.core.security.egress import egress_destination, is_host_allowed

    refusal, addresses = egress_destination(url, tool_name="core.http_get")
    if refusal:
        return err(refusal)
    response = portal_request("GET", url, pinned_addresses=addresses)

    allowed = is_host_allowed(
        url="https://example.com/api",
        allow_csv="example.com,api.example.com",
        deny_csv="malicious.com,blocked.com",
    )

Notes:
    - Deny wins over allow; an empty allow list allows every host not denied.
    - ``egress_refusal`` returns ``None`` when the request may go, else the
      reason string the tool returns to the model. A check that raises is
      logged (``egress_domain_check_failed`` with tool, host, error,
      error_type, exc_info) and refuses with a reason naming the domain check.
    - ``egress_destination`` answers ``(refusal, addresses)``. The addresses
      are the ones the rule checked, in the resolver's order: the caller
      connects to those and not to the name again, so a name that answers
      differently a moment later cannot move the request. With no rule
      applied (a stack that allows private addresses) the list is empty and
      the caller connects by name.
    - A refusal names the kind of address, not the address: a model asking
      for an internal name does not learn where it resolves.
"""

from __future__ import annotations

import socket
from typing import Any, Callable, List, Optional, Tuple
from urllib.parse import urlparse, urlsplit

import structlog

logger = structlog.get_logger(__name__)


def is_host_allowed(url: str, allow_csv: Optional[str], deny_csv: Optional[str]) -> bool:
    host = urlparse(url).hostname or ""
    if deny_csv:
        deny = {h.strip().lower() for h in deny_csv.split(',') if h.strip()}
        if host.lower() in deny:
            return False
    if allow_csv:
        allow = {h.strip().lower() for h in allow_csv.split(',') if h.strip()}
        if host.lower() not in allow:
            return False
    return True


def _host_for_log(url: str) -> str:
    try:
        return urlparse(url).hostname or url
    except ValueError:
        return url


def egress_refusal(url: str, *, tool_name: str) -> Optional[str]:
    """Return why ``tool_name`` must not fetch ``url``, or ``None`` when it may.

    Fails closed: any error while reading the lists or evaluating the host
    refuses the request.
    """
    try:
        from motet.core.config import get_config

        cfg = get_config()
        if is_host_allowed(url, cfg.http_tool_allow_domains, cfg.http_tool_deny_domains):
            return None
        return "domain not allowed" if cfg.http_tool_allow_domains else "domain denied"
    except Exception as e:
        host = _host_for_log(url)
        logger.error(
            "egress_domain_check_failed",
            tool=tool_name,
            host=host,
            error=str(e),
            error_type=type(e).__name__,
            exc_info=True,
        )
        return f"request refused: the domain check for {host} failed ({type(e).__name__})"


def private_addresses_allowed() -> bool:
    """Whether this stack's HTTP tools may fetch private, loopback and link-local addresses."""
    from motet.core.config import get_config

    return bool(getattr(get_config(), "http_tool_allow_private", False))


def address_refusal(url: str, *, tool_name: str,
                    resolve: Optional[Callable[..., Any]] = None) -> Tuple[Optional[str], List[str]]:
    """(why ``url``'s host is not a public destination or None, the addresses checked in the resolver's order).

    Every address the host resolves to must be public, so a name that
    answers both kinds is refused. Fails closed: an error in the check
    refuses the request.
    """
    host = _host_for_log(url)
    try:
        from motet_sdk.process.egress_proxy import refused_address

        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            return "only http and https addresses are fetched", []
        host = parts.hostname or ""
        if not host:
            return "the address names no host", []
        port = parts.port or (80 if parts.scheme == "http" else 443)
        try:
            infos = (resolve or socket.getaddrinfo)(host, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError):
            return f"{host} does not resolve", []
        addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
        if not addresses:
            return f"{host} does not resolve", []
        for address in addresses:
            try:
                why = refused_address(address)
            except ValueError:
                why = "not a public address"
            if why:
                kind = why if why.startswith("a ") else "an address that is not public"
                verb = "is" if address == host.strip("[]") else "resolves to"
                return f"{host} {verb} {kind}; only public addresses are fetched", []
        return None, addresses
    except Exception as e:
        logger.error(
            "egress_address_check_failed",
            tool=tool_name,
            host=host,
            error=str(e),
            error_type=type(e).__name__,
            exc_info=True,
        )
        return f"request refused: the address check for {host} failed ({type(e).__name__})", []


def egress_destination(url: str, *, tool_name: str, public_only: Optional[bool] = None,
                       resolve: Optional[Callable[..., Any]] = None) -> Tuple[Optional[str], List[str]]:
    """(why ``tool_name`` must not fetch ``url`` or None, the addresses to connect to).

    The domain lists, then the address rule. ``public_only`` forces the
    address rule on (a redirect to a host the caller did not name) or off;
    left out, the stack's setting decides. An empty address list with no
    refusal means no address rule applied: connect by name.
    """
    refusal = egress_refusal(url, tool_name=tool_name)
    if refusal:
        return refusal, []
    try:
        if public_only is None:
            public_only = not private_addresses_allowed()
    except Exception as e:
        host = _host_for_log(url)
        logger.error("egress_address_check_failed", tool=tool_name, host=host, error=str(e),
                     error_type=type(e).__name__, exc_info=True)
        return f"request refused: the address check for {host} failed ({type(e).__name__})", []
    if not public_only:
        return None, []
    return address_refusal(url, tool_name=tool_name, resolve=resolve)


__all__ = ["address_refusal", "egress_destination", "egress_refusal", "is_host_allowed", "private_addresses_allowed"]
