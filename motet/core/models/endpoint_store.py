"""
Motet - Model Endpoint Store

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Where model endpoints are kept and which ones a tenant may use. The
    operator's come from a settings file; an organization's from one row of
    its vault. A seat asks the vault for both, so it needs neither the file
    nor the operator's environment.

Dependencies:
    - motet.core.models.endpoints: the endpoint types
    - motet.core.models.endpoint_addresses: the address rule
    - motet.core.models.provider_policy: the operator's terms
    - motet.core.security.vault_client: the rows

Usage:
    found = find_endpoint("acme-gpu", tenant_id)       # None when the tenant has no such endpoint
    found = resolve_endpoint_call("acme-gpu", tenant_id)  # raises ProviderKeyRefused
    spec = found.endpoint.spec_for("qwen3:8b")

Notes:
    - The operator's file is YAML, ``endpoints:`` a list of endpoint
      documents. ``${NAME}`` in a value reads the environment variable. A
      faulty endpoint, or a file that cannot be read, is logged and left out;
      a private range that cannot be used stops the start.
    - An organization's endpoint whose name an operator endpoint has is not
      used.
    - The provider policy refuses an operator endpoint as it refuses a
      platform key (``platform_fallback``, ``own_keys_only``), and an
      organization's endpoints with ``own_endpoints``.
    - A read is cached in this process for a few seconds.
"""

from __future__ import annotations

import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, TypeVar

import structlog
import yaml
from pydantic import ValidationError

from motet.core.distributed.tenant_keys import normalize_tenant_id, tenant_key
from motet.core.models.endpoint_addresses import (
    PrivateRange,
    endpoint_address_refusal,
    parse_private_ranges,
    stack_range_refusal,
)
from motet.core.models.endpoints import ModelEndpoint
from motet.core.models.provider_keys import KeySource, ProviderKeyRefused, tenant_bound_process
from motet_sdk.vault_ids import PROVIDER_CREDENTIAL_PREFIX

logger = structlog.get_logger(__name__)

#: The vault row an organization's endpoints are kept in (no provider's name starts with ``_``).
ORGANIZATION_ROW = PROVIDER_CREDENTIAL_PREFIX + "_endpoints"
#: The id a seat asks the vault for to get the operator's endpoints; the API answers it from the settings.
OPERATOR_ROW = PROVIDER_CREDENTIAL_PREFIX + "_operator"

DEFAULT_OPERATOR_FILE = Path("config/model_endpoints.yaml")
MAX_ORGANIZATION_ENDPOINTS = 20

AUDIT_ENDPOINT_SET = "api.model_endpoint_set"
AUDIT_ENDPOINT_REMOVED = "api.model_endpoint_removed"

_CACHE_SECONDS = 5.0
_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class EndpointSettingsError(RuntimeError):
    """A fault in the operator's endpoint settings; the message says which and why."""


class EndpointsUnreadable(RuntimeError):
    """A tenant's endpoints could not be read; this is not the same as having none."""


@dataclass(frozen=True)
class OperatorSettings:
    endpoints: Tuple[ModelEndpoint, ...] = ()
    ranges: Tuple[PrivateRange, ...] = ()

    def document(self) -> Dict[str, Any]:
        """What a seat is sent: the endpoints with their sign-ins, and the ranges."""
        return {"endpoints": [e.model_dump(mode="json") for e in self.endpoints],
                "private_ranges": [str(r) for r in self.ranges]}


@dataclass(frozen=True)
class FoundEndpoint:
    """An endpoint a tenant may use, who configured it and where it may connect."""

    endpoint: ModelEndpoint
    key_source: KeySource
    ranges: Tuple[PrivateRange, ...] = ()

    @property
    def operator(self) -> bool:
        return self.key_source is KeySource.PLATFORM

    def adapter_credentials(self) -> Dict[str, Any]:
        """The endpoint's sign-in and the ranges its connections are held to (none for an organization's)."""
        return {**self.endpoint.adapter_credentials(), "endpoint_ranges": [str(r) for r in self.ranges]}


# ---------------------------------------------------------------------------
# The operator's settings
# ---------------------------------------------------------------------------


def _expand(value: Any, environment: Mapping[str, str]) -> Any:
    if isinstance(value, dict):
        return {key: _expand(item, environment) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand(item, environment) for item in value]
    if not isinstance(value, str):
        return value

    def _one(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in environment:
            raise EndpointSettingsError(f"the model endpoints file names ${{{name}}}, which is not set")
        return environment[name]

    return _ENV_REFERENCE.sub(_one, value)


def parse_operator_settings(
    document: Any, ranges_text: Any, environment: Optional[Mapping[str, str]] = None,
) -> OperatorSettings:
    """The operator's ranges, and every endpoint that is sound.

    A faulty endpoint is left out and logged, so one mistake neither stops the API nor hides the others, and a
    document that is not a list of endpoints gives none. A range that cannot be read raises
    EndpointSettingsError. With ``environment``, ``${NAME}`` in an endpoint's values reads from it.
    """
    try:
        ranges = parse_private_ranges(ranges_text)
    except ValueError as exc:
        raise EndpointSettingsError(f"MOTET_MODEL_ENDPOINT_PRIVATE_RANGES: {exc}") from None
    if document is None:
        return OperatorSettings(ranges=ranges)
    if not isinstance(document, dict) or not isinstance(document.get("endpoints") or [], list):
        logger.error("operator_model_endpoints_file_unusable", reason="the file holds 'endpoints:', a list")
        return OperatorSettings(ranges=ranges)
    unknown = sorted(str(key) for key in set(document) - {"endpoints"})
    if unknown:
        logger.error("operator_model_endpoints_file_unknown_keys", keys=unknown)
    endpoints: List[ModelEndpoint] = []
    for index, entry in enumerate(document.get("endpoints") or []):
        label = entry.get("name") if isinstance(entry, dict) else None
        try:
            endpoints.append(_operator_endpoint(entry, ranges, environment, taken={e.name for e in endpoints}))
        except EndpointSettingsError as exc:
            logger.error("operator_model_endpoint_skipped", endpoint=str(label or index + 1), reason=str(exc))
    return OperatorSettings(tuple(endpoints), ranges)


def _operator_endpoint(
    entry: Any, ranges: Tuple[PrivateRange, ...], environment: Optional[Mapping[str, str]], *, taken: set,
) -> ModelEndpoint:
    """One entry of the operator's file, checked; EndpointSettingsError says what is wrong with it."""
    if environment is not None:
        entry = _expand(entry, environment)
    try:
        endpoint = ModelEndpoint.model_validate(entry)
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
        raise EndpointSettingsError(problems) from None
    if endpoint.name in taken:
        raise EndpointSettingsError(f"two model endpoints are named {endpoint.name}")
    shape = endpoint_url_shape_refusal(endpoint.base_url, ranges)
    if shape:
        raise EndpointSettingsError(shape)
    return endpoint


def endpoint_url_shape_refusal(url: str, ranges: Tuple[PrivateRange, ...]) -> Optional[str]:
    """Why a URL's form is refused. Where it resolves is checked at each connect."""
    from motet.core.security.endpoint_urls import endpoint_url_refusal

    return endpoint_url_refusal(url, allow_private=bool(ranges), resolve=False)


def operator_settings_path() -> Optional[Path]:
    from motet.core.config import get_config

    configured = (get_config().model_endpoints_file or "").strip()
    if configured:
        return Path(configured)
    return DEFAULT_OPERATOR_FILE if DEFAULT_OPERATOR_FILE.is_file() else None


def load_operator_settings(environment: Optional[Mapping[str, str]] = None) -> OperatorSettings:
    """The operator's settings as this process was given them.

    A file that cannot be read gives no endpoints and is logged; see ``parse_operator_settings`` for the rest.
    """
    from motet.core.config import get_config

    path = operator_settings_path()
    document = None
    if path is not None:
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            # A YAML error's own text quotes the line, which may hold a key: log where, not what.
            mark = getattr(exc, "problem_mark", None)
            logger.error("operator_model_endpoints_file_unreadable", path=str(path), error_type=type(exc).__name__,
                         line=mark.line + 1 if mark is not None else None)
    return parse_operator_settings(document, get_config().model_endpoint_private_ranges,
                                   os.environ if environment is None else environment)


def check_operator_settings(environment: Optional[Mapping[str, str]] = None) -> OperatorSettings:
    """The operator's settings, checked as a stack's start checks them; EndpointSettingsError when it must not start."""
    environ = os.environ if environment is None else environment
    settings = load_operator_settings(environ)
    refusal = stack_range_refusal(settings.ranges, environ)
    if refusal:
        raise EndpointSettingsError(f"MOTET_MODEL_ENDPOINT_PRIVATE_RANGES: {refusal}")
    return settings


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


_cache: Dict[Tuple[str, str], Tuple[float, Any]] = {}
_cache_lock = threading.Lock()


def forget_cached_endpoints() -> None:
    with _cache_lock:
        _cache.clear()


_T = TypeVar("_T")


def _cached(key: Tuple[str, str], build: Callable[[], _T]) -> _T:
    now = time.monotonic()
    with _cache_lock:
        held = _cache.get(key)
        if held and held[0] > now:
            held_value: _T = held[1]
            return held_value
    value = build()
    with _cache_lock:
        _cache[key] = (now + _CACHE_SECONDS, value)
    return value


def _read_row(row: str, tenant_id: Optional[str], vault_client: Any) -> Optional[Dict[str, Any]]:
    if vault_client is None:
        from motet.core.security.vault_client import get_vault_client

        vault_client = get_vault_client()
    tenant_row = getattr(vault_client, "read_tenant_row", None)
    if tenant_row is not None and tenant_id:  # the API's own vault service
        try:
            found = tenant_row(tenant_id, row)
        except Exception as exc:
            raise EndpointsUnreadable(f"{type(exc).__name__}: {exc}") from exc
        return found[1] if found else None
    reader = getattr(vault_client, "read_as_runtime", None)
    if reader is None:
        raise EndpointsUnreadable(f"{type(vault_client).__name__} cannot read model endpoints")
    data: Optional[Dict[str, Any]]
    data, failure = reader(row, tenant_id=tenant_id, project_id=None)
    if failure:
        raise EndpointsUnreadable(failure)
    return data


def _endpoints_in(data: Optional[Dict[str, Any]], *, where: str) -> Tuple[ModelEndpoint, ...]:
    found: List[ModelEndpoint] = []
    for entry in (data or {}).get("endpoints") or []:
        try:
            found.append(ModelEndpoint.model_validate(entry))
        except ValidationError as exc:
            # A name that became a built-in provider's, say. The others stay usable.
            logger.warning("model_endpoint_invalid", where=where,
                           name=entry.get("name") if isinstance(entry, dict) else None,
                           errors=[e.get("msg") for e in exc.errors()])
    return tuple(found)


def operator_endpoints(*, tenant_id: Optional[str] = None, vault_client: Any = None) -> OperatorSettings:
    """The operator's endpoints: from this process's settings, or on a seat from the vault."""

    def _build() -> OperatorSettings:
        if not tenant_bound_process():
            return load_operator_settings()
        data = _read_row(OPERATOR_ROW, tenant_id, vault_client)
        return OperatorSettings(_endpoints_in(data, where="operator"),
                                parse_private_ranges((data or {}).get("private_ranges")))

    return _cached(("operator", ""), _build)


def organization_endpoints(tenant_id: Optional[str], *, vault_client: Any = None) -> Tuple[ModelEndpoint, ...]:
    """What an organization has stored, used or not."""
    tenant = normalize_tenant_id(tenant_id)
    if not tenant:
        return ()
    return _cached(("organization", tenant),
                   lambda: _endpoints_in(_read_row(ORGANIZATION_ROW, tenant, vault_client), where=tenant))


def _policy(tenant_id: Optional[str]) -> Any:
    from motet.core.models.provider_policy import effective_policy

    return effective_policy(tenant_id)


def visible_endpoints(tenant_id: Optional[str], *, vault_client: Any = None) -> List[FoundEndpoint]:
    """Every endpoint ``tenant_id`` may use: the operator's, then the organization's own.

    Listing only: what cannot be read is left out and logged.
    """
    policy = _policy(tenant_id)
    found: List[FoundEndpoint] = []
    try:
        operator = operator_endpoints(tenant_id=tenant_id, vault_client=vault_client)
    except (EndpointSettingsError, EndpointsUnreadable) as exc:
        logger.error("operator_model_endpoints_unreadable", error=str(exc), error_type=type(exc).__name__)
        operator = OperatorSettings()
    found += [FoundEndpoint(e, KeySource.PLATFORM, operator.ranges) for e in operator.endpoints
              if policy.allows(e.name)]
    if policy.own_endpoints:
        taken = {e.name for e in operator.endpoints}
        try:
            own = organization_endpoints(tenant_id, vault_client=vault_client)
        except EndpointsUnreadable as exc:
            logger.warning("organization_model_endpoints_unreadable", tenant_id=tenant_id, error=str(exc))
            own = ()
        found += [FoundEndpoint(e, KeySource.TENANT) for e in own if e.name not in taken]
    return found


def _refused(name: str, code: str, message: str) -> ProviderKeyRefused:
    return ProviderKeyRefused(name, code, message)


def resolve_endpoint_call(provider: str, tenant_id: Optional[str], *, vault_client: Any = None) -> FoundEndpoint:
    """The endpoint a call to ``provider`` goes to; ProviderKeyRefused saying why there is none."""
    name = (provider or "").strip().lower()
    try:
        operator = operator_endpoints(tenant_id=tenant_id, vault_client=vault_client)
        endpoint = next((e for e in operator.endpoints if e.name == name), None)
        if endpoint is not None:
            if not _policy(tenant_id).allows(name):
                raise _refused(name, "endpoint_refused",
                               f"This organization may not use the model endpoint {name!r}: the platform's "
                               "provider policy refuses it.")
            return FoundEndpoint(endpoint, KeySource.PLATFORM, operator.ranges)
        endpoint = next((e for e in organization_endpoints(tenant_id, vault_client=vault_client)
                         if e.name == name), None)
    except (EndpointSettingsError, EndpointsUnreadable) as exc:
        logger.warning("model_endpoint_read_failed", provider=name, tenant_id=tenant_id, error=str(exc))
        raise _refused(name, "unreadable", f"Could not read the model endpoint {name!r}: {exc}") from None
    if endpoint is None:
        raise _refused(name, "unknown_provider", f"There is no model provider or endpoint named {name!r}.")
    if not _policy(tenant_id).own_endpoints:
        raise _refused(name, "endpoint_refused",
                       "The platform's provider policy does not let this organization use its own model endpoints.")
    if not tenant_bound_process():
        raise _refused(name, "endpoint_needs_seat",
                       f"This organization's model endpoint {name!r} is called only from the organization's own "
                       "seats; this worker serves several organizations.")
    return FoundEndpoint(endpoint, KeySource.TENANT)


def find_endpoint(provider: str, tenant_id: Optional[str], *, vault_client: Any = None) -> Optional[FoundEndpoint]:
    """The endpoint named ``provider`` that ``tenant_id`` may use, for what its models are; None when there is none."""
    name = (provider or "").strip().lower()
    return next((f for f in visible_endpoints(tenant_id, vault_client=vault_client) if f.endpoint.name == name), None)


# ---------------------------------------------------------------------------
# Writes (the API process)
# ---------------------------------------------------------------------------


def _audit(command_type: str, *, tenant_id: str, name: str, actor: str) -> None:
    try:
        from motet.core.audit.events import record_api_action

        record_api_action({
            "command_id": str(uuid.uuid4()),
            "command_type": command_type,
            "task_id": f"endpoint:{name}",
            "tenant_id": tenant_id,
            "principal_id": actor,
            "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            "metadata": {"model_provider": name},
        })
    except Exception as exc:
        logger.warning("model_endpoint_audit_failed", name=name, tenant_id=tenant_id,
                       error=str(exc), error_type=type(exc).__name__)


def _write(tenant_id: str, vault: Any, change: Callable[[Dict[str, ModelEndpoint]], _T]) -> _T:
    """Read the organization's row, apply ``change`` to its endpoints by name, and store it, one writer at a time."""
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync
    from motet.core.security.vault_service import CredentialScope, CredentialType

    lock = acquire_distributed_lock_sync("model_endpoints", tenant_key(tenant_id, "lock:model_endpoints"),
                                         ttl_seconds=30)
    if lock is None:
        raise RuntimeError("Another change to this organization's model endpoints is being saved; try again.")
    try:
        forget_cached_endpoints()
        current = {e.name: e for e in organization_endpoints(tenant_id, vault_client=vault)}
        before = dict(current)
        result = change(current)
        if current == before:
            return result
        if current:
            stored = vault.store_credential(
                credential_id=ORGANIZATION_ROW,
                credential_data={"endpoints": [e.model_dump(mode="json") for e in current.values()]},
                credential_type=CredentialType.API_KEY, scope=CredentialScope.TENANT,
                principal_id="", tenant_id=tenant_id, description="Model endpoints",
            )
        else:
            stored = vault.delete_credential(credential_id=ORGANIZATION_ROW, principal_id="", tenant_id=tenant_id)
        if not stored:
            raise RuntimeError("The vault did not save the model endpoints.")
        return result
    finally:
        lock.release_sync()
        forget_cached_endpoints()


def _kept_sign_in(new: ModelEndpoint, old: Optional[ModelEndpoint]) -> ModelEndpoint:
    """``new`` with the stored sign-in: only for the same address, so a sign-in is never sent somewhere else."""
    if old is None:
        raise ValueError(f"There is no endpoint named {new.name!r} whose sign-in could be kept.")
    if old.base_url != new.base_url:
        raise ValueError("A new address needs its sign-in given again.")
    return new.model_copy(update={"sign_in": old.sign_in})


def save_organization_endpoint(
    tenant_id: str, endpoint: ModelEndpoint, *, keep_sign_in: bool, vault: Any, actor: str,
) -> None:
    """Add or replace one endpoint. ValueError says why it cannot be stored."""
    tenant = normalize_tenant_id(tenant_id)
    if not _policy(tenant).own_endpoints:
        raise ValueError("The platform's provider policy does not let this organization add model endpoints.")
    refusal = endpoint_address_refusal(endpoint.base_url)
    if refusal:
        raise ValueError(f"The address is refused: {refusal}.")
    if any(e.name == endpoint.name for e in operator_endpoints().endpoints):
        raise ValueError(f"The platform already has an endpoint named {endpoint.name!r}; choose another name.")

    def _change(current: Dict[str, ModelEndpoint]) -> None:
        if endpoint.name not in current and len(current) >= MAX_ORGANIZATION_ENDPOINTS:
            raise ValueError(f"An organization has at most {MAX_ORGANIZATION_ENDPOINTS} model endpoints.")
        current[endpoint.name] = _kept_sign_in(endpoint, current.get(endpoint.name)) if keep_sign_in else endpoint

    _write(tenant, vault, _change)
    _audit(AUDIT_ENDPOINT_SET, tenant_id=tenant, name=endpoint.name, actor=actor)


def remove_organization_endpoint(tenant_id: str, name: str, *, vault: Any, actor: str) -> bool:
    """Remove one endpoint; False when the organization has none by that name."""
    tenant = normalize_tenant_id(tenant_id)
    removed = _write(tenant, vault, lambda current: current.pop(name, None) is not None)
    if removed:
        _audit(AUDIT_ENDPOINT_REMOVED, tenant_id=tenant, name=name, actor=actor)
    return removed


__all__ = [
    "AUDIT_ENDPOINT_REMOVED",
    "AUDIT_ENDPOINT_SET",
    "EndpointSettingsError",
    "EndpointsUnreadable",
    "FoundEndpoint",
    "MAX_ORGANIZATION_ENDPOINTS",
    "OPERATOR_ROW",
    "ORGANIZATION_ROW",
    "OperatorSettings",
    "find_endpoint",
    "forget_cached_endpoints",
    "load_operator_settings",
    "operator_endpoints",
    "organization_endpoints",
    "parse_operator_settings",
    "remove_organization_endpoint",
    "resolve_endpoint_call",
    "save_organization_endpoint",
    "visible_endpoints",
]
