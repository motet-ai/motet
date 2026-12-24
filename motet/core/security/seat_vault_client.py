"""
Motet - Seat Vault Client

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    The vault client of a leased seat (lease mode): resolves credentials via
    the cloud vault HTTPS endpoint (POST /api/v1/vault/resolve) and stores
    and deletes them through its siblings (POST /api/v1/vault/store,
    POST /api/v1/vault/delete). Uses a direct HTTP call over HTTPS.

    The vault master key stays cloud-side. A seat sends credential
    resolution requests authenticated with its lease.

Dependencies:
    - motet.core.tools.portal_http: portal_request — the resolve call awaits
      httpx on a command portal instead of blocking the worker loop
    - os: Environment variable configuration
    - motet.core.security.vault_service: Credential enum types

Usage:
    from motet.core.security.seat_vault_client import HttpVaultClient
    client = HttpVaultClient()
    data = client.get_credential("openai_api_key", context)

Notes:
    - MOTET_VAULT_RESOLVE_URL must point to the cloud API (e.g. https://api.motet.dev/api/v1/vault/resolve)
    - MOTET_VAULT_AUTH_TOKEN is the seat's lease; it is the only environment
      variable read for the token
    - A 401 on a seat lease (``sl_`` token) marks this worker unhealthy once
      per lease, so routing stops sending work to a seat that cannot seal
      results
    - A read whose context metadata names a server (``LOCKBOX_CONSUMER``,
      set by the organization's lockbox) sends it as ``consumer``: the API
      serves a service principal's read of the organization's entry only
      for that server's use. Its hit is cached for that server only
    - A resolve whose connection the peer already closed (``ReadError``,
      ``RemoteProtocolError`` on a reused keep-alive) is sent once more on
      a fresh connection before it counts as a failure
    - A store or delete goes to the resolve URL's siblings (``/store``,
      ``/delete``) for the same principal a resolve would name, with the
      running command's user grant, and drops this process's cached reads
      of that key; it answers False when the API refused or failed
    - ``refresh_oauth`` asks the API to refresh the running command's
      user's OAuth token for one server (``POST /api/v1/vault/oauth-refresh``,
      with the user grant): the seat cannot reach a token endpoint, and the
      client a refresh needs stays with the API. It drops the cached read
      of that token row
    - ``check_entry`` asks the API to check the running command's user's
      lockbox token entry with its provider (``POST /api/v1/vault/entry-check``,
      with the user grant): the seat reaches no provider and writes no
      entry. The answer says how the check ended and carries no token. It
      drops the cached reads of that entry's rows
    - ``entry_use`` asks the API for the value of the running command's
      user's lockbox entry for this bundle seat's bundle (``POST
      /api/v1/vault/entry-use``, with the user grant): the state, and the
      value only when it is connected. Never cached; 403 is a
      ``PermissionError`` with the API's words.
    - ``entry_state`` asks the API whether a consumer could use the
      running command's user's lockbox entry now (``POST
      /api/v1/vault/entry-state``, with the user grant) and gets the state
      and nothing secret: how a worker seat decides to prompt. The
      answer carries the ``access`` level a workspace's or a skills
      bundle's use is at, which is what the agent is told. A
      ``connected`` answer is kept for ``ENTRY_STATE_TTL_SECONDS`` under
      the entry's row ids, so a change to either row drops it; a change
      to a use's level does not, so the level the agent is told can be
      that old, while what a workspace's proxy enforces is read with
      each request. Any other answer is asked for again. A request the API refused or that failed
      raises ``VaultUnavailable``
    - ``entry_reach`` asks the API where an app's sign-in reaches and where
      the app is installed (``POST /api/v1/vault/entry-reach``), account
      names and no value. Its answer is kept for
      ``ENTRY_REACH_TTL_SECONDS`` under the entry's row ids, and so is a
      failure, so a provider that is down does not slow every call.
    - ``describe_entry`` asks the API what a list shows for the running
      command's user's lockbox entry (``POST /api/v1/vault/entry-describe``,
      with the user grant): its state, kind, the account it acts as and a
      token's stored last four, never a value. ``remove_entry`` asks the
      API to remove the entry that user's project uses (``POST
      /api/v1/vault/entry-remove``) and drops the cached reads of its
      rows. Both are a worker seat's; a request the API refused or that
      failed raises ``VaultUnavailable`` (a removal the lockbox refused
      raises ``LockboxError``)
    - ``evict_credential`` drops every cached read of one key; the vault
      cache observer calls it on ``vault.credential_changed``
    - ``read_as_runtime`` resolves as the seat itself (a provider
      key the model commands use) and answers why a read failed apart
      from a row that is absent
    - Each answered resolve logs ``http_vault_resolved`` with the round trip
      and the API's own time (``Server-Timing`` total); the difference is
      the path to the API and any wait before it was served
    - Every value a resolve returns is registered with the seat's tenant
      log (``motet.core.seat.tenant_log``), which masks it in any line a
      tenant can read
    - A resolve the API answers 500 ``record_unreadable`` (the row is there
      and does not decrypt) raises ``RecordUnreadable``: never "not found"
    - A resolve the API refuses (403) answers None with ``last_failure``
      naming the refusal and the API's reason, so a caller can tell it from
      a credential that is not there; one on a person's behalf refused for
      its user grant (``user grant refused: ...``) raises
      ``UserGrantRefused`` instead: the read could not be made, which must
      never read as the person having no such entry
    - A resolve that does not get an answer (a timeout, a connection error,
      a refused lease (401), any other HTTP error, ``ok`` false) raises
      ``VaultUnavailable`` from ``get_credential`` and its helpers: an outage
      is never "no credential". ``read_as_runtime`` answers the same cases as
      its failure reason
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

import httpx
import structlog

from motet.core.security.vault_service import (
    CredentialScope,
    CredentialType,
)
from motet.core.security.record_errors import RecordUnreadable, UserGrantRefused, VaultUnavailable
from motet.core.utils.env import env_float

logger = structlog.get_logger(__name__)

_DEFAULT_TIMEOUT_SECONDS = 15.0
#: The key of a read's context metadata that names the MCP server the read is for (``mcp:{server}``): sent to the
#: resolve route as ``consumer``, where a service principal's read of the organization's entry is judged by it.
LOCKBOX_CONSUMER = "lockbox_consumer"
#: How long a seat keeps a ``connected`` answer about a lockbox entry's state.
ENTRY_STATE_TTL_SECONDS = 60.0

#: How long where an app's sign-in reaches is kept, a failure to learn it included. Short: a person who was just
#: told the app is not installed installs it and asks again.
ENTRY_REACH_TTL_SECONDS = 20.0

#: How long a seat keeps an organization's or the operator's model endpoints, "none" included. Short: an admin
#: calls the endpoint they have just saved, and nothing tells a seat it changed.
ENDPOINT_ROW_TTL_SECONDS = 20.0

#: The longest a tool call waits to learn it.
ENTRY_REACH_TIMEOUT_SECONDS = 5.0


# Hits are shared by every HttpVaultClient in the process: callers build a
# client per command or per MCP instance, so a per-instance cache would
# never hit. Keyed by the token's hash, never the token. A seat scrubs this
# before a warm snapshot (motet.core.seat.entry).
_CACHE: Dict[str, tuple] = {}
_CACHE_LOCK = threading.Lock()


def _server_total_ms(header: Optional[str]) -> Optional[float]:
    """The ``total`` duration from the API's ``Server-Timing`` header, if it sent one."""
    for part in (header or "").split(","):
        name, _, params = part.strip().partition(";")
        if name == "total" and params.startswith("dur="):
            try:
                return float(params[4:])
            except ValueError:
                return None
    return None


def _cache_ttl_seconds() -> float:
    return max(0.0, env_float("MOTET_VAULT_HTTP_CACHE_TTL_SECONDS", 300.0))


def _cache_key(
    resolve_url: str, token: str, credential_key: str, project_id: Optional[str], principal_id: Optional[str], grant_scope: str = ""
) -> str:
    who = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    return "|".join((resolve_url, who, credential_key, project_id or "", principal_id or "", grant_scope))


def _calling_grant() -> Any:
    """The running command's user grant (bound by the worker)."""
    from motet.core.workers.invoker_context import get_current_user_grant

    return get_current_user_grant()


def _grant_scope(principal_id: Optional[str]) -> Optional[str]:
    """What a cached credential read on a user's behalf is keyed by: "" when grants play no part,
    the grant's jti when they do, None when they do and no grant is bound (never cached then)."""
    if not principal_id:
        return ""
    from motet.core.security.user_grant_dispatch import user_grant_mode

    if user_grant_mode() == "off":
        return ""
    grant = _calling_grant()
    if grant is None:
        return None
    from motet.core.security.user_grant_token import unverified_claims

    return str(unverified_claims(grant).get("jti") or "") or None


def _cache_get(key: str) -> Optional[Dict[str, Any]]:
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if item is None:
            return None
        if time.time() >= item[0]:
            _CACHE.pop(key, None)
            return None
        return dict(item[1])


def _cache_put(key: str, data: Dict[str, Any], ttl_seconds: Optional[float] = None) -> None:
    ttl = _cache_ttl_seconds()
    if ttl <= 0:
        return
    if ttl_seconds is not None:
        ttl = min(ttl, ttl_seconds)
    with _CACHE_LOCK:
        _CACHE[key] = (time.time() + ttl, dict(data))


def _evict_cached_key(credential_key: str) -> int:
    """Drop every cached read of ``credential_key``; returns how many were held."""
    with _CACHE_LOCK:
        stale = [k for k in _CACHE if k.split("|")[2:3] == [credential_key]]
        for k in stale:
            _CACHE.pop(k, None)
    return len(stale)


def reset_http_vault_cache() -> int:
    """Drop every cached credential; returns how many were held."""
    with _CACHE_LOCK:
        held = len(_CACHE)
        _CACHE.clear()
    return held


_lease_rejected_lock = threading.Lock()
_lease_rejected_reported: set = set()


def _report_lease_rejected(token: str) -> None:
    """Mark this worker unhealthy once per rejected seat lease.

    A seat whose lease is refused cannot fetch its tenant key, so it can run
    commands but not seal their results: callers would wait out their
    timeouts on a seat that still looks ready. Unhealthy takes it out of the
    ready set; the idle sweep then cycles the tenant for fresh leases, and a
    fresh start sets it ready again. Keyed by the token's hash, so a seat
    restored with a new lease reports again if that one is refused too.
    """
    digest = hashlib.sha256(token.encode()).hexdigest()
    with _lease_rejected_lock:
        if digest in _lease_rejected_reported:
            return
        _lease_rejected_reported.add(digest)
    try:
        from motet.core.distributed.worker_readiness import WorkerState, get_readiness_service
        from motet.core.workers.worker_utils import get_worker_id

        worker_id = get_worker_id()
        get_readiness_service().update_worker_state(worker_id, WorkerState.UNHEALTHY)
        logger.error("seat_lease_rejected_worker_unhealthy", worker_id=worker_id)
    except Exception as exc:  # the 401 is still returned to the caller
        logger.warning("seat_lease_rejected_report_failed", error=str(exc), error_type=type(exc).__name__)


def _refusal_detail(resp: Any) -> str:
    """The API's reason for a refused resolve (its ``detail``), else the start of the body."""
    try:
        detail = json.loads(resp.text).get("detail")
    except (ValueError, AttributeError):
        detail = None
    return str(detail or resp.text or "")[:200]


def _raise_if_unreadable(resp: Any, credential_key: str) -> None:
    """Raise ``RecordUnreadable`` when the vault answered that the row is there but does not decrypt."""
    if resp.status_code < 500:
        return
    try:
        code = (json.loads(resp.text) or {}).get("code")
    except (ValueError, AttributeError):
        return
    if code == "record_unreadable":
        logger.error("http_vault_record_unreadable", credential_key=credential_key, status_code=resp.status_code)
        raise RecordUnreadable("vault", credential_key, None, "the vault could not decrypt the row (HTTP 500)")


def _secrets_in(credential_key: str, data: Any) -> Any:
    """The part of a row a tenant's log must not hold: an endpoint row's sign-ins, not its addresses and models."""
    from motet.core.models.endpoint_store import OPERATOR_ROW, ORGANIZATION_ROW

    if credential_key not in (ORGANIZATION_ROW, OPERATOR_ROW) or not isinstance(data, dict):
        return data
    return [entry.get("sign_in") for entry in data.get("endpoints") or [] if isinstance(entry, dict)]


class HttpVaultClient:
    """A leased seat's vault client: resolves, stores and deletes credentials over the API with its lease."""

    def __init__(
        self,
        *,
        resolve_url: Optional[str] = None,
        auth_token: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
    ) -> None:
        self.resolve_url = (
            resolve_url
            or os.getenv("MOTET_VAULT_RESOLVE_URL", "").strip()
        )
        if not self.resolve_url:
            raise RuntimeError(
                "HttpVaultClient requires MOTET_VAULT_RESOLVE_URL "
                "(e.g. https://api.motet.dev/api/v1/vault/resolve)"
            )
        self.auth_token = (
            auth_token
            or os.getenv("MOTET_VAULT_AUTH_TOKEN", "").strip()
        )
        if not self.auth_token:
            raise RuntimeError(
                "HttpVaultClient requires MOTET_VAULT_AUTH_TOKEN (the seat lease)"
            )
        self.timeout_seconds = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else env_float("MOTET_VAULT_TIMEOUT_SECONDS", _DEFAULT_TIMEOUT_SECONDS)
        )
        # Why the last miss was not a plain "not found" (unreachable API, dead lease).
        self.last_failure = ""

    def _resolve(
        self,
        credential_key: str,
        project_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        consumer: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Call POST /api/v1/vault/resolve and return credential_data, or None when absent or refused (403).

        ``principal_id`` asks the API to resolve on behalf of that principal;
        it honours that only for a seat lease, inside the lease's tenant.
        Hits are cached process-wide for a few minutes (the in-process vault
        does the same); ``last_failure`` names a refusal. A resolve that
        gets no answer raises ``VaultUnavailable``.
        """
        from motet.core.tools.portal_http import portal_request

        scope = _grant_scope(principal_id)
        if scope is None:
            # A user's credential without a grant: always asked, so the vault checks it.
            return self._resolve_uncached(portal_request, credential_key, project_id, principal_id, consumer)
        # A read for one server is cached for that server only: the vault judges each server's use on its own.
        cache_key = _cache_key(self.resolve_url, self.auth_token, credential_key, project_id, principal_id,
                               scope + (f"|{consumer}" if consumer else ""))
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached
        data = self._resolve_uncached(portal_request, credential_key, project_id, principal_id, consumer)
        if data is not None:
            _cache_put(cache_key, data)
        return data

    def _resolve_uncached(
        self, portal_request: Any, credential_key: str, project_id: Optional[str], principal_id: Optional[str],
        consumer: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        self.last_failure = ""
        body: Dict[str, Any] = {"credential_key": credential_key, "project_id": project_id}
        if consumer:
            body["consumer"] = consumer
        headers = {"Authorization": f"Bearer {self.auth_token}", "Content-Type": "application/json"}
        if principal_id:
            body["principal_id"] = principal_id
            # On a user's behalf: present the running command's user grant.
            from motet.core.security.user_grant_token import USER_GRANT_HEADER

            grant = _calling_grant()
            if grant is not None:
                headers[USER_GRANT_HEADER] = grant.reveal()
        started = time.perf_counter()
        try:
            try:
                resp = portal_request(
                    "POST", self.resolve_url, json=body, headers=headers, timeout=self.timeout_seconds,
                )
            except (httpx.ReadError, httpx.RemoteProtocolError) as stale:
                # A pooled connection the API side already closed; the retry dials fresh.
                logger.info("http_vault_resolve_retry", credential_key=credential_key, error=type(stale).__name__)
                resp = portal_request(
                    "POST", self.resolve_url, json=body, headers=headers, timeout=self.timeout_seconds,
                )
            if resp.status_code == 401:
                self.last_failure = "unauthorized (HTTP 401): the seat lease is invalid, expired or revoked"
                logger.warning(
                    "http_vault_auth_failed",
                    credential_key=credential_key,
                    status_code=resp.status_code,
                )
                if self.auth_token.startswith("sl_"):
                    _report_lease_rejected(self.auth_token)
                raise VaultUnavailable(credential_key, None, self.last_failure)
            if resp.status_code == 403:
                detail = _refusal_detail(resp)
                self.last_failure = f"refused by the vault (HTTP 403): {detail}"
                logger.info("http_vault_resolve_refused", credential_key=credential_key, detail=detail)
                from motet.core.security.user_grant_check import USER_GRANT_REFUSED

                if principal_id and detail.startswith(USER_GRANT_REFUSED):
                    # The grant, not the entry: an expired or missing grant never reads as "not connected".
                    raise UserGrantRefused(credential_key, None, self.last_failure)
                return None
            _raise_if_unreadable(resp, credential_key)
            if resp.status_code >= 400:
                self.last_failure = f"HTTP {resp.status_code} from {self.resolve_url}"
                raise VaultUnavailable(credential_key, None, self.last_failure)
            try:
                body = json.loads(resp.text)
            except ValueError as exc:
                self.last_failure = f"the vault at {self.resolve_url} answered something that is not JSON"
                raise VaultUnavailable(credential_key, None, self.last_failure) from exc
            if not body.get("ok"):
                self.last_failure = f"the vault could not read the row ({body.get('error_code') or 'not ok'})"
                logger.error(
                    "http_vault_resolve_not_ok",
                    credential_key=credential_key,
                    error_code=body.get("error_code"),
                    error_message=body.get("error_message"),
                )
                raise VaultUnavailable(credential_key, None, self.last_failure)
            logger.info(
                "http_vault_resolved",
                credential_key=credential_key,
                found=bool(body.get("found")),
                round_trip_ms=round((time.perf_counter() - started) * 1000, 1),
                server_ms=_server_total_ms(resp.headers.get("server-timing")),
            )
            if not body.get("found"):
                return None
            data = body.get("credential_data")
            # A seat's tenant log lines never carry what it resolved (ADR-0160).
            from motet.core.seat.tenant_log import register_secrets_from

            register_secrets_from(data)
            return data
        except (RecordUnreadable, VaultUnavailable):
            raise
        except httpx.TimeoutException as e:
            self.last_failure = f"timeout after {self.timeout_seconds:g}s reaching {self.resolve_url}"
            logger.error(
                "http_vault_timeout",
                credential_key=credential_key,
                timeout_seconds=self.timeout_seconds,
            )
            raise VaultUnavailable(credential_key, None, self.last_failure) from e
        except Exception as e:
            self.last_failure = self.last_failure or f"{type(e).__name__} reaching {self.resolve_url}: {e}"
            logger.error(
                "http_vault_resolve_error",
                credential_key=credential_key,
                error=str(e),
                exc_info=True,
            )
            raise VaultUnavailable(credential_key, None, self.last_failure) from e

    def get_credential(
        self,
        credential_key: str,
        context: Any,
        credential_type: Optional[CredentialType] = None,
        required_scopes: Optional[List[CredentialScope]] = None,
    ) -> Optional[Dict[str, Any]]:
        _ = credential_type, required_scopes
        project_id = getattr(context, "project_id", None)
        # A seat resolves for the principal whose command or MCP child it is
        # running; the API refuses that to anything but a lease.
        principal_id = getattr(context, "principal_id", None) if self.auth_token.startswith("sl_") else None
        # The server a read is for (the organization's lockbox names it): the vault judges that server's use.
        consumer = str((getattr(context, "metadata", None) or {}).get(LOCKBOX_CONSUMER) or "") or None
        return self._resolve(credential_key, project_id=project_id, principal_id=principal_id, consumer=consumer)

    def read_as_runtime(
        self,
        credential_key: str,
        *,
        tenant_id: Optional[str],
        project_id: Optional[str] = None,
    ) -> "tuple[Optional[Dict[str, Any]], str]":
        """(row data or None, why the read failed or "") resolving as this seat itself.

        The lease carries the tenant; ``tenant_id`` is the
        caller's expectation and not sent.
        """
        _ = tenant_id
        failure = ""
        from motet.core.models.endpoint_store import OPERATOR_ROW, ORGANIZATION_ROW
        from motet.core.tools.portal_http import portal_request

        endpoints_row = credential_key in (ORGANIZATION_ROW, OPERATOR_ROW)
        cache_key = _cache_key(self.resolve_url, self.auth_token, credential_key, project_id, None, _grant_scope(None))
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached, ""
        data, failure = self._resolve_checked(portal_request, credential_key, project_id)
        if endpoints_row and not failure:
            _cache_put(cache_key, data or {}, ttl_seconds=ENDPOINT_ROW_TTL_SECONDS)
        elif data is not None:
            _cache_put(cache_key, data)
        return data, failure

    def _resolve_checked(self, portal_request: Any, credential_key: str, project_id: Optional[str]) -> "tuple[Optional[Dict[str, Any]], str]":
        """One resolve as this seat; the failure reason is this call's own, not shared state."""
        body: Dict[str, Any] = {"credential_key": credential_key, "project_id": project_id}
        headers = {"Authorization": f"Bearer {self.auth_token}", "Content-Type": "application/json"}
        try:
            try:
                resp = portal_request("POST", self.resolve_url, json=body, headers=headers, timeout=self.timeout_seconds)
            except (httpx.ReadError, httpx.RemoteProtocolError) as stale:
                logger.info("http_vault_resolve_retry", credential_key=credential_key, error=type(stale).__name__)
                resp = portal_request("POST", self.resolve_url, json=body, headers=headers, timeout=self.timeout_seconds)
        except httpx.TimeoutException:
            logger.warning("http_vault_timeout", credential_key=credential_key, timeout_seconds=self.timeout_seconds)
            return None, f"timeout after {self.timeout_seconds:g}s reaching the vault"
        except Exception as e:
            logger.error("http_vault_resolve_error", credential_key=credential_key, error=str(e), exc_info=True)
            return None, f"{type(e).__name__} reaching the vault"
        if resp.status_code == 401:
            if self.auth_token.startswith("sl_"):
                _report_lease_rejected(self.auth_token)
            return None, "the vault refused this seat's lease (HTTP 401)"
        if resp.status_code == 403:
            # Refused by rule (a bundle seat, a policy that allows no platform key): nothing to read.
            logger.info("http_vault_resolve_refused", credential_key=credential_key, detail=resp.text[:200])
            return None, ""
        _raise_if_unreadable(resp, credential_key)
        if resp.status_code >= 400:
            return None, f"HTTP {resp.status_code} from the vault"
        try:
            answer = json.loads(resp.text)
        except ValueError:
            return None, "the vault answered something that is not JSON"
        if not answer.get("ok"):
            return None, str(answer.get("error_code") or "the vault could not read the row")
        if not answer.get("found"):
            return None, ""
        data = answer.get("credential_data")
        from motet.core.seat.tenant_log import register_secrets_from

        register_secrets_from(_secrets_in(credential_key, data))
        return data, ""

    def store_credential(
        self,
        credential_key: str,
        credential_data: Dict[str, Any],
        context: Any,
        credential_type: CredentialType = CredentialType.CUSTOM,
        scope: CredentialScope = CredentialScope.PRINCIPAL,
    ) -> bool:
        body: Dict[str, Any] = {
            "credential_key": credential_key,
            "credential_data": credential_data,
            "credential_type": getattr(credential_type, "value", credential_type),
            "scope": getattr(scope, "value", scope),
        }
        return self._write("store", credential_key, body, context)

    def delete_credential(self, credential_key: str, context: Any) -> bool:
        return self._write("delete", credential_key, {"credential_key": credential_key}, context)

    def _write_url(self, op: str) -> str:
        """``/store`` or ``/delete`` beside the resolve URL."""
        base = self.resolve_url.rstrip("/")
        if base.endswith("/resolve"):
            base = base[: -len("/resolve")]
        return f"{base}/{op}"

    def _write(self, op: str, credential_key: str, body: Dict[str, Any], context: Any) -> bool:
        """POST a store or delete; True when the API answered ok. Drops cached reads of the key either way."""
        from motet.core.tools.portal_http import portal_request

        url = self._write_url(op)
        headers = {"Authorization": f"Bearer {self.auth_token}", "Content-Type": "application/json"}
        # The principal a resolve would name: a seat writes for the principal
        # whose command it runs.
        principal_id = getattr(context, "principal_id", None) if self.auth_token.startswith("sl_") else None
        if principal_id:
            body = {**body, "principal_id": principal_id}
            from motet.core.security.user_grant_token import USER_GRANT_HEADER

            grant = _calling_grant()
            if grant is not None:
                headers[USER_GRANT_HEADER] = grant.reveal()
        try:
            resp = portal_request("POST", url, json=body, headers=headers, timeout=self.timeout_seconds)
            if resp.status_code == 401 and self.auth_token.startswith("sl_"):
                _report_lease_rejected(self.auth_token)
            if resp.status_code >= 400:
                logger.warning(f"http_vault_{op}_refused", credential_key=credential_key,
                               status_code=resp.status_code, detail=resp.text[:300])
                return False
            answer = json.loads(resp.text)
            if not answer.get("ok"):
                logger.warning(f"http_vault_{op}_not_ok", credential_key=credential_key,
                               error_message=answer.get("error_message"))
            return bool(answer.get("ok"))
        except Exception as e:
            logger.error(f"http_vault_{op}_error", credential_key=credential_key, url=url,
                         error=str(e), error_type=type(e).__name__, exc_info=True)
            return False
        finally:
            _evict_cached_key(credential_key)

    def refresh_oauth(self, service_id: str, context: Any) -> bool:
        """Have the API refresh ``context``'s user's OAuth token for ``service_id``; True when it did."""
        from motet.core.security.oauth_manager import oauth_tokens_key
        from motet.core.security.user_grant_token import USER_GRANT_HEADER
        from motet.core.tools.portal_http import portal_request

        principal_id = getattr(context, "principal_id", None)
        project_id = getattr(context, "project_id", None)
        token_key = oauth_tokens_key(service_id, getattr(context, "tenant_id", None), project_id,
                                              principal_id)
        if token_key is None:
            return False
        headers = {"Authorization": f"Bearer {self.auth_token}", "Content-Type": "application/json"}
        grant = _calling_grant()
        if grant is not None:
            headers[USER_GRANT_HEADER] = grant.reveal()
        body = {"server_id": service_id, "principal_id": principal_id, "project_id": project_id}
        url = self._write_url("oauth-refresh")
        try:
            resp = portal_request("POST", url, json=body, headers=headers, timeout=self.timeout_seconds)
            if resp.status_code >= 400:
                logger.warning("http_vault_oauth_refresh_refused", service_id=service_id,
                               status_code=resp.status_code, detail=resp.text[:300])
                return False
            answer = json.loads(resp.text)
            if not answer.get("ok"):
                logger.warning("http_vault_oauth_refresh_not_ok", service_id=service_id,
                               error_message=answer.get("error_message"))
            return bool(answer.get("refreshed"))
        except Exception as e:
            logger.error("http_vault_oauth_refresh_error", service_id=service_id, url=url, error=str(e),
                         error_type=type(e).__name__, exc_info=True)
            return False
        finally:
            _evict_cached_key(token_key)

    def check_entry(self, entry: str, context: Any) -> Dict[str, Any]:
        """Have the API check ``context``'s user's lockbox token entry; how it ended, never a token.

        The answer's ``outcome`` is ``ok``, ``refused`` (the provider
        answered 401 and the entry now needs reconnecting), ``not_checked``
        or ``inconclusive``; a request the API refused or that failed is
        ``inconclusive`` with ``error_message``.
        """
        from motet.core.security.lockbox import CHECK_INCONCLUSIVE, entry_vault_id
        from motet.core.security.user_grant_token import USER_GRANT_HEADER
        from motet.core.tools.portal_http import portal_request

        principal_id = getattr(context, "principal_id", None)
        project_id = getattr(context, "project_id", None) or "default"
        tenant_id = getattr(context, "tenant_id", None)
        try:
            entry_keys = [entry_vault_id(entry, tenant_id, principal_id, project_id),
                          entry_vault_id(entry, tenant_id, principal_id)]
        except ValueError as e:
            return {"outcome": CHECK_INCONCLUSIVE, "error_message": str(e)}
        headers = {"Authorization": f"Bearer {self.auth_token}", "Content-Type": "application/json"}
        grant = _calling_grant()
        if grant is not None:
            headers[USER_GRANT_HEADER] = grant.reveal()
        body = {"entry": entry, "principal_id": principal_id, "project_id": project_id}
        url = self._write_url("entry-check")
        try:
            resp = portal_request("POST", url, json=body, headers=headers, timeout=self.timeout_seconds)
            if resp.status_code >= 400:
                logger.warning("http_vault_entry_check_refused", entry=entry, status_code=resp.status_code,
                               detail=resp.text[:300])
                return {"outcome": CHECK_INCONCLUSIVE,
                        "error_message": f"the API refused the check (HTTP {resp.status_code})"}
            answer = json.loads(resp.text)
            if not isinstance(answer, dict) or not answer.get("outcome"):
                return {"outcome": CHECK_INCONCLUSIVE, "error_message": "the API answered no outcome"}
            return {"outcome": str(answer["outcome"]), "expires_at": answer.get("expires_at"),
                    "checked_at": answer.get("checked_at"), "error_message": answer.get("error_message")}
        except Exception as e:
            logger.error("http_vault_entry_check_error", entry=entry, url=url, error=str(e),
                         error_type=type(e).__name__, exc_info=True)
            return {"outcome": CHECK_INCONCLUSIVE, "error_message": f"{type(e).__name__} reaching the API"}
        finally:
            for key in entry_keys:
                _evict_cached_key(key)

    def entry_state(self, entry: str, consumer: str, context: Any) -> Dict[str, Any]:
        """Whether ``consumer`` could use ``context``'s user's lockbox entry now: ``state``, ``kind``, ``scope``,
        ``segment``, ``reason``, the entry's ``revision`` (a random id, nothing of the value), the ``access`` level
        a workspace's or a skills bundle's use is at, and the ``missing_scopes`` a skills bundle needs, never a
        value.

        Raises ``VaultUnavailable`` when the API refuses or cannot be
        reached: a state that is not known is never guessed.
        """
        from motet.core.security.lockbox import STATE_CONNECTED, entry_vault_id
        from motet.core.security.user_grant_token import USER_GRANT_HEADER
        from motet.core.tools.portal_http import portal_request

        principal_id = getattr(context, "principal_id", None)
        project_id = getattr(context, "project_id", None) or "default"
        tenant_id = getattr(context, "tenant_id", None)
        own_key = entry_vault_id(entry, tenant_id, principal_id, project_id)
        shared_key = entry_vault_id(entry, tenant_id, principal_id)
        scope = _grant_scope(principal_id)
        cache_keys = [] if scope is None else [
            _cache_key(self.resolve_url, self.auth_token, key, f"state:{project_id}:{consumer}", principal_id, scope)
            for key in (own_key, shared_key)]
        cached = [_cache_get(key) for key in cache_keys]
        if cached and all(found is not None for found in cached):
            return dict(cached[0] or {})
        headers = {"Authorization": f"Bearer {self.auth_token}", "Content-Type": "application/json"}
        grant = _calling_grant()
        if grant is not None:
            headers[USER_GRANT_HEADER] = grant.reveal()
        body = {"entry": entry, "consumer": consumer, "principal_id": principal_id, "project_id": project_id}
        url = self._write_url("entry-state")
        try:
            resp = portal_request("POST", url, json=body, headers=headers, timeout=self.timeout_seconds)
        except Exception as e:
            logger.error("http_vault_entry_state_error", entry=entry, url=url, error=str(e),
                         error_type=type(e).__name__, exc_info=True)
            raise VaultUnavailable(own_key, tenant_id, f"{type(e).__name__} reaching the API") from e
        if resp.status_code >= 400:
            logger.warning("http_vault_entry_state_refused", entry=entry, status_code=resp.status_code,
                           detail=resp.text[:300])
            raise VaultUnavailable(own_key, tenant_id, f"the API refused the state (HTTP {resp.status_code})")
        try:
            answer = json.loads(resp.text)
        except ValueError as e:
            raise VaultUnavailable(own_key, tenant_id, "the API answered something that is not JSON") from e
        if not isinstance(answer, dict) or not answer.get("state"):
            raise VaultUnavailable(own_key, tenant_id, "the API answered no state")
        found = {"state": str(answer["state"]), "kind": str(answer.get("kind") or ""),
                 "scope": str(answer.get("scope") or ""), "segment": str(answer.get("segment") or ""),
                 "reason": str(answer.get("reason") or ""), "revision": str(answer.get("revision") or ""),
                 "access": str(answer.get("access") or ""),
                 "missing_scopes": [str(scope) for scope in answer.get("missing_scopes") or []]}
        if found["state"] == STATE_CONNECTED:
            for key in cache_keys:
                _cache_put(key, found, ENTRY_STATE_TTL_SECONDS)
        return found

    def entry_use(self, entry: str, context: Any) -> Dict[str, Any]:
        """The value of ``context``'s user's lockbox entry for this bundle seat's bundle, or the state that gives none.

        ``{"state", "value", "kind", "account", "expires_at", "reason",
        "missing_scopes", "title", "bundle_id", "publisher", "hosts"}``:
        ``value`` is set only for ``connected``; ``missing_scopes`` names
        what the sign-in lacks with ``needs_scopes``.
        The API names the bundle from this seat's lease, checks the
        installed version's manifest and the running command's grant, and
        records the use. Nothing is cached: every read asks, so a use the
        person switched off refuses the next one. A value served is masked
        on the tenant's seat log.

        Raises ``PermissionError`` with the API's words when it refuses
        (403), and ``VaultUnavailable`` when it cannot be reached or
        answers anything else.
        """
        from motet.core.security.lockbox import STATE_CONNECTED, entry_vault_id
        from motet.core.security.user_grant_token import USER_GRANT_HEADER
        from motet.core.tools.portal_http import portal_request

        principal_id = getattr(context, "principal_id", None)
        project_id = getattr(context, "project_id", None) or "default"
        tenant_id = getattr(context, "tenant_id", None)
        own_key = entry_vault_id(entry, tenant_id, principal_id, project_id)
        headers = {"Authorization": f"Bearer {self.auth_token}", "Content-Type": "application/json"}
        grant = _calling_grant()
        if grant is not None:
            headers[USER_GRANT_HEADER] = grant.reveal()
        body = {"entry": entry, "principal_id": principal_id, "project_id": project_id,
                "command_id": str(getattr(context, "command_id", "") or ""),
                "task_id": str(getattr(context, "task_id", "") or ""),
                "conversation_id": str(getattr(context, "conversation_id", "") or "")}
        url = self._write_url("entry-use")
        try:
            resp = portal_request("POST", url, json=body, headers=headers, timeout=self.timeout_seconds)
        except Exception as e:
            logger.error("http_vault_entry_use_error", entry=entry, url=url, error=str(e),
                         error_type=type(e).__name__, exc_info=True)
            raise VaultUnavailable(own_key, tenant_id, f"{type(e).__name__} reaching the API") from e
        if resp.status_code == 403:
            detail = _refusal_detail(resp)
            logger.warning("http_vault_entry_use_refused", entry=entry, status_code=403, detail=detail[:300])
            raise PermissionError(detail or "the API refused the entry")
        if resp.status_code >= 400:
            # The body of a failed answer carries no value; it is still never logged whole.
            logger.warning("http_vault_entry_use_failed", entry=entry, status_code=resp.status_code)
            raise VaultUnavailable(own_key, tenant_id, f"the API did not give the entry (HTTP {resp.status_code})")
        try:
            answer = json.loads(resp.text)
        except ValueError as e:
            raise VaultUnavailable(own_key, tenant_id, "the API answered something that is not JSON") from e
        if not isinstance(answer, dict) or not answer.get("state"):
            raise VaultUnavailable(own_key, tenant_id, "the API answered no state")
        state = str(answer["state"])
        value = answer.get("value") if state == STATE_CONNECTED else None
        if state == STATE_CONNECTED and not (isinstance(value, str) and value):
            raise VaultUnavailable(own_key, tenant_id, "the API answered connected with no value")
        if value:
            from motet.core.seat.tenant_log import register_secret

            register_secret(value)
        hosts = answer.get("hosts")
        return {"state": state, "value": value, "kind": str(answer.get("kind") or ""),
                "account": str(answer.get("account") or ""), "expires_at": answer.get("expires_at") or None,
                "reason": str(answer.get("reason") or ""),
                "missing_scopes": [str(scope) for scope in answer.get("missing_scopes") or []],
                "title": str(answer.get("title") or entry),
                "bundle_id": str(answer.get("bundle_id") or ""), "publisher": str(answer.get("publisher") or ""),
                "hosts": [str(h) for h in hosts] if isinstance(hosts, list) else []}

    def _ask_about_entry(self, op: str, entry: str, context: Any, *, timeout_seconds: Optional[float] = None,
                         ) -> "tuple[int, Dict[str, Any], List[str]]":
        """POST ``/entry-{op}`` for ``context``'s user's entry: (status, the JSON answer, the entry's row ids).

        ``timeout_seconds`` is the request's time limit, the client's own when None.

        Raises ``VaultUnavailable`` when the API cannot be reached or
        answers something that is not a JSON object.
        """
        from motet.core.security.lockbox import entry_vault_id
        from motet.core.security.user_grant_token import USER_GRANT_HEADER
        from motet.core.tools.portal_http import portal_request

        principal_id = getattr(context, "principal_id", None)
        project_id = getattr(context, "project_id", None) or "default"
        tenant_id = getattr(context, "tenant_id", None)
        keys = [entry_vault_id(entry, tenant_id, principal_id, project_id),
                entry_vault_id(entry, tenant_id, principal_id)]
        headers = {"Authorization": f"Bearer {self.auth_token}", "Content-Type": "application/json"}
        grant = _calling_grant()
        if grant is not None:
            headers[USER_GRANT_HEADER] = grant.reveal()
        body = {"entry": entry, "principal_id": principal_id, "project_id": project_id}
        url = self._write_url(f"entry-{op}")
        try:
            resp = portal_request("POST", url, json=body, headers=headers,
                                  timeout=self.timeout_seconds if timeout_seconds is None else timeout_seconds)
        except Exception as e:
            logger.error(f"http_vault_entry_{op}_error", entry=entry, url=url, error=str(e),
                         error_type=type(e).__name__, exc_info=True)
            raise VaultUnavailable(keys[0], tenant_id, f"{type(e).__name__} reaching the API") from e
        try:
            answer = json.loads(resp.text)
        except ValueError as e:
            raise VaultUnavailable(keys[0], tenant_id,
                                   f"the API answered something that is not JSON (HTTP {resp.status_code})") from e
        if not isinstance(answer, dict):
            raise VaultUnavailable(keys[0], tenant_id, "the API answered something that is not an object")
        return resp.status_code, answer, keys

    def describe_entry(self, entry: str, context: Any) -> Dict[str, Any]:
        """What a list shows for ``context``'s user's lockbox entry in their project: ``state``, ``kind``,
        ``scope``, ``account``, a token's ``last4``, ``uses`` and the rest of ``EntryDescription``. Never a value.

        Raises ``VaultUnavailable`` when the API refuses or cannot be
        reached: an entry that could not be described is never "no entry".
        """
        status, answer, keys = self._ask_about_entry("describe", entry, context)
        if status >= 400 or not answer.get("state"):
            logger.warning("http_vault_entry_describe_refused", entry=entry, status_code=status,
                           detail=str(answer.get("detail") or "")[:300])
            raise VaultUnavailable(keys[0], getattr(context, "tenant_id", None),
                                   f"the API refused the description (HTTP {status})")
        return answer

    def entry_reach(self, entry: str, context: Any) -> Dict[str, Any]:
        """Where ``context``'s user's app sign-in reaches: ``known``, ``title``, ``installations`` (each an
        ``account`` and its ``repositories``) and ``install_url``. Never a value.

        ``known`` is false for an entry that is no app's sign-in and when
        the provider gave no answer. An answer is kept for
        ``ENTRY_REACH_TTL_SECONDS``. Raises ``VaultUnavailable`` when the API
        refuses or cannot be reached, once: for the same time after it the
        answer is ``known`` false.
        """
        from motet.core.security.lockbox import entry_vault_id

        principal_id = getattr(context, "principal_id", None)
        project_id = getattr(context, "project_id", None) or "default"
        tenant_id = getattr(context, "tenant_id", None)
        scope = _grant_scope(principal_id)
        # Under both row ids the project may use, so a change to either drops it.
        cache_keys = [] if scope is None else [
            _cache_key(self.resolve_url, self.auth_token, key, f"reach:{project_id}", principal_id, scope)
            for key in (entry_vault_id(entry, tenant_id, principal_id, project_id),
                        entry_vault_id(entry, tenant_id, principal_id))]
        cached = [_cache_get(key) for key in cache_keys]
        if cached and all(found is not None for found in cached):
            return dict(cached[0] or {})
        found: Dict[str, Any] = {"known": False}
        try:
            status, answer, keys = self._ask_about_entry("reach", entry, context,
                                                         timeout_seconds=ENTRY_REACH_TIMEOUT_SECONDS)
            if status >= 400 or not isinstance(answer.get("known"), bool):
                logger.warning("http_vault_entry_reach_refused", entry=entry, status_code=status,
                               detail=str(answer.get("detail") or "")[:300])
                raise VaultUnavailable(keys[0], tenant_id, f"the API refused the entry's reach (HTTP {status})")
            found = answer
        finally:
            for key in cache_keys:
                _cache_put(key, found, ENTRY_REACH_TTL_SECONDS)
        return dict(found)

    def remove_entry(self, entry: str, context: Any) -> Optional[str]:
        """Have the API remove the entry ``context``'s user's project uses; its scope, or None when there is none.

        Raises ``LockboxError`` when the lockbox refused the removal and
        ``VaultUnavailable`` when the API refused the request or could not
        be reached.
        """
        from motet.core.security.lockbox import LockboxError

        status, answer, keys = self._ask_about_entry("remove", entry, context)
        for key in keys:
            _evict_cached_key(key)
        if status == 400:
            raise LockboxError(str(answer.get("detail") or f"The {entry} entry was not removed"))
        if status >= 400:
            logger.warning("http_vault_entry_remove_refused", entry=entry, status_code=status,
                           detail=str(answer.get("detail") or "")[:300])
            raise VaultUnavailable(keys[0], getattr(context, "tenant_id", None),
                                   f"the API refused the removal (HTTP {status})")
        if not answer.get("removed"):
            return None
        return str(answer.get("scope") or "") or None

    def get_bearer_token(self, service_name: str, context: Any) -> Optional[str]:
        credential_data = self.get_credential(f"{service_name}_bearer_token", context)
        if credential_data:
            return credential_data.get("access_token") or credential_data.get("token")
        return None

    def get_api_key(self, service_name: str, context: Any) -> Optional[str]:
        credential_data = self.get_credential(f"{service_name}_api_key", context)
        if credential_data:
            return credential_data.get("api_key")
        return None

    def clear_cache(self, principal_id: Optional[str] = None) -> None:
        _ = principal_id
        reset_http_vault_cache()

    def evict_credential(self, credential_key: str) -> int:
        """Drop every cached read of ``credential_key`` (any principal); how many were held."""
        return _evict_cached_key(credential_key)

    def clear_cached_credential(self, principal_id: str, credential_key: str) -> int:
        _ = principal_id
        return _evict_cached_key(credential_key)


__all__ = ["HttpVaultClient"]
