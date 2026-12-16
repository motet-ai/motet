"""
Motet - Bundle credential spaces (the runtime's side)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Every bundle keeps its own values in its tenant's vault under
    ``bundle:{bundle_id}:…`` (the id rules are
    ``motet_sdk.bundle_credentials``). This module is what the runtime
    does with a space:

    - ``declared_secrets`` / ``is_required_secret``: what the bundle's
      manifest on this worker declares under ``secrets:`` (read through the
      permissions module's one manifest cache), which ``motet.vault`` asks
      before answering a missing required secret with
      ``BundleSecretMissing``;
    - ``secret_status`` / ``missing_required``: each declared secret of a
      bundle in one tenant (set or not, when, by whom, its last four
      characters), and whether the bundle needs setup, for the bundle
      secrets API and the deploy listing;
    - ``set_secret`` / ``clear_secret``: an admin's write of a declared
      secret, each an audit row (who, when, bundle, name; never the value);
    - ``grouped_space_rows`` / ``remove_row``: every row of a tenant's bundle
      spaces, metadata only, for the Vault page's read-only listing and its
      remove;
    - ``delete_bundle_space``: every row of one bundle's space in one
      tenant, which uninstall calls;
    - ``upstream_values``: a skills bundle's credentialed upstreams with
      their values, read for one workspace request as the bundle reads its
      own secrets (an audit row each), for the workspace's egress proxy;
    - ``delivered_values``: a skills bundle's secrets delivered inside the
      sandbox (``delivery: env | file``), read the same way for one
      ``exec``, for that call's environment or file.

Dependencies:
    - motet_sdk.bundle_credentials: ids, the parsed ``secrets:``, the hint
    - motet.core.bundles.permissions: the manifest cache on this worker
    - motet.core.security.vault_service: the tenant's rows
    - motet.core.audit.events: ``record_api_action`` for each change

Usage:
    from motet.core.bundles import credential_space as spaces

    spaces.is_required_secret("langfuse-cms", "public_key")
    spaces.secret_status(vault, "acme", "langfuse-cms", catalog["secrets"])
    spaces.set_secret(vault, "acme", "langfuse-cms", "public_key", "pk-lf-…", actor="ada")
    spaces.delete_bundle_space(vault, "acme", "langfuse-cms")
    spaces.upstream_values(motet, "deepl-skills", credentials)   # [{"name", "host", "header", "value"}]
    spaces.delivered_values(motet, "bq-skills", credentials)     # [{"name", "delivery", "env", "value"}]

Notes:
    - A secret's value is stored as ``{"value": "..."}`` with ``tenant``
      scope and no owner (``vault_service.bundle_row_placement``), so any
      command of the bundle in the tenant reads it.
    - Nothing here logs a value; ``secret_status`` shows the last four
      characters of a value of eight or more, else nothing. Only
      ``upstream_values`` and ``delivered_values`` return one, for the link
      request of a call.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

import structlog

from motet_sdk.bundle_credentials import (
    SECRET_VALUE_FIELD,
    DeclaredSecret,
    bundle_credential_id,
    bundle_space_prefix,
    parse_bundle_credential,
    parse_secrets,
    secret_hint,
    secret_value,
)

logger = structlog.get_logger(__name__)

BUNDLE_PREFIX = "bundle:"
AUDIT_SECRET_SET = "api.bundle_secret_set"
AUDIT_SECRET_CLEARED = "api.bundle_secret_cleared"
AUDIT_SPACE_ROW_REMOVED = "api.bundle_credential_removed"


# --- what this worker's manifest declares ---


def _secrets_of(bundle: str, manifest: Dict[str, Any]) -> List[DeclaredSecret]:
    secrets, problems = parse_secrets(manifest)
    for problem in problems:
        logger.warning("bundle_secret_entry_ignored", bundle_id=bundle, reason=problem)
    return secrets


def declared_secrets(bundle_id: Optional[str]) -> List[DeclaredSecret]:
    """The ``secrets:`` the manifest of ``bundle_id`` on this worker declares; none when the bundle is not here."""
    from motet.core.bundles.permissions import manifest_value

    return list(manifest_value(bundle_id, "secrets", _secrets_of, []))


def is_required_secret(bundle_id: Optional[str], name: str) -> bool:
    """Whether ``name`` is a secret ``bundle_id``'s manifest on this worker declares as required."""
    return any(secret.name == name and secret.required for secret in declared_secrets(bundle_id))


# --- a bundle's declared secrets in one tenant ---


def _declared(declared: Iterable[Any]) -> List[DeclaredSecret]:
    """Catalog entries (dicts) or ``DeclaredSecret``s as ``DeclaredSecret``s; invalid entries dropped."""
    entries = [s.to_dict() if isinstance(s, DeclaredSecret) else s for s in declared or []]
    return parse_secrets({"secrets": entries})[0]


def _iso(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def secret_status(vault: Any, tenant_id: str, bundle_id: str, declared: Iterable[Any]) -> List[Dict[str, Any]]:
    """Each declared secret of ``bundle_id`` in ``tenant_id``: name, description, required, set, set_at, set_by, last_four."""
    out: List[Dict[str, Any]] = []
    for secret in _declared(declared):
        credential_id = bundle_credential_id(bundle_id, secret.name)
        row = vault.read_tenant_row(tenant_id, credential_id)
        metadata, data = row if row else ({}, None)
        out.append({
            **secret.to_dict(),
            "set": row is not None,
            "set_at": _iso(metadata.get("created_at")) if row else None,
            "set_by": (metadata.get("created_by") or None) if row else None,
            "last_four": secret_hint(secret_value(data)) or None,
        })
    return out


def missing_required(vault: Any, tenant_id: str, bundle_id: str, declared: Iterable[Any]) -> List[str]:
    """The required secrets of ``bundle_id`` that ``tenant_id`` has not set (the bundle needs setup when any)."""
    return [secret.name for secret in _declared(declared) if secret.required
            and not vault.credential_exists(bundle_credential_id(bundle_id, secret.name), tenant_id)]


def _audit(command_type: str, *, tenant_id: str, bundle_id: str, name: str, actor: str) -> None:
    """One audit row for an admin's change to a bundle's space: who, when, bundle, name; never the value."""
    try:
        from motet.core.audit.events import record_api_action

        record_api_action({
            "command_id": str(uuid.uuid4()), "command_type": command_type,
            "task_id": f"{bundle_space_prefix(bundle_id)}{name}", "tenant_id": tenant_id,
            "principal_id": actor, "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        })
    except Exception as exc:
        logger.warning("bundle_secret_audit_failed", bundle_id=bundle_id, secret=name, tenant_id=tenant_id,
                       error=str(exc), error_type=type(exc).__name__)


def set_secret(vault: Any, tenant_id: str, bundle_id: str, name: str, value: str, *, actor: str) -> bool:
    """Store ``value`` as ``bundle_id``'s secret ``name`` in ``tenant_id`` (``{"value": ...}``); an audit row."""
    from motet.core.security.vault_service import CredentialScope, CredentialType

    credential_id = bundle_credential_id(bundle_id, name)
    stored = vault.store_credential(
        credential_id=credential_id, credential_data={SECRET_VALUE_FIELD: value},
        credential_type=CredentialType.CUSTOM, scope=CredentialScope.TENANT,
        principal_id=actor, tenant_id=tenant_id,
        description=f"Secret {name!r} of bundle {bundle_id!r}",
    )
    logger.info("bundle_secret_set", bundle_id=bundle_id, secret=name, tenant_id=tenant_id, actor=actor,
                stored=bool(stored))
    if stored:
        _audit(AUDIT_SECRET_SET, tenant_id=tenant_id, bundle_id=bundle_id, name=name, actor=actor)
    return bool(stored)


def clear_secret(vault: Any, tenant_id: str, bundle_id: str, name: str, *, actor: str) -> bool:
    """Delete ``bundle_id``'s secret ``name`` in ``tenant_id``; an audit row when there was one."""
    credential_id = bundle_credential_id(bundle_id, name)
    deleted = vault.delete_credential(credential_id=credential_id, principal_id=actor, tenant_id=tenant_id)
    logger.info("bundle_secret_cleared", bundle_id=bundle_id, secret=name, tenant_id=tenant_id, actor=actor,
                deleted=bool(deleted))
    if deleted:
        _audit(AUDIT_SECRET_CLEARED, tenant_id=tenant_id, bundle_id=bundle_id, name=name, actor=actor)
    return bool(deleted)


# --- a skill's credentialed upstreams, for one workspace request ---


def upstream_values(motet: Any, bundle_id: str, credentials: Iterable[Any]) -> List[Dict[str, str]]:
    """Each credentialed upstream (``UpstreamCredential``) with its header value, read now as ``bundle_id``.

    The read goes through ``motet.vault`` with the bundle as the running
    code, so it reaches the bundle's own space and records a credential read
    on the audit stream. A secret that is not set has value ``""``: the
    proxy answers a request for it with the cause. A credential that names
    a person's Lockbox entry is not the bundle's and is never read here.
    """
    from motet_sdk.bundle_credentials import BundleSecretMissing
    from motet_sdk.exec_config import UpstreamCredential

    from motet.core.commands.context.state import running_bundle_tool

    credentials = [credential for credential in credentials if isinstance(credential, UpstreamCredential)]
    if not credentials:
        return []
    vault = motet.vault
    if vault is None:
        raise RuntimeError("this worker has no vault")
    rows: List[Dict[str, str]] = []
    with running_bundle_tool(bundle_id):
        for credential in credentials:
            try:
                value = secret_value(vault.get_credential(credential.name))
            except BundleSecretMissing:
                value = None
            rows.append({"name": credential.name, "host": credential.host, "header": credential.header,
                         "value": credential.header_value(value) if value else ""})
    return rows


def delivered_values(motet: Any, bundle_id: str, credentials: Iterable[Any]) -> List[Dict[str, str]]:
    """Each bundle secret delivered inside the sandbox (``DeliveredCredential``) with its value, read now as
    ``bundle_id``, for one ``exec``.

    Read as ``upstream_values`` reads (``motet.vault`` with the bundle as
    the running code; an audit row each). A secret that is not set is left
    out: the call gets no variable for it.
    """
    from motet_sdk.bundle_credentials import BundleSecretMissing
    from motet_sdk.exec_config import DeliveredCredential

    from motet.core.commands.context.state import running_bundle_tool

    credentials = [credential for credential in credentials if isinstance(credential, DeliveredCredential)]
    if not credentials:
        return []
    vault = motet.vault
    if vault is None:
        raise RuntimeError("this worker has no vault")
    rows: List[Dict[str, str]] = []
    with running_bundle_tool(bundle_id):
        for credential in credentials:
            try:
                value = secret_value(vault.get_credential(credential.name))
            except BundleSecretMissing:
                value = None
            if value:
                rows.append({"name": credential.name, "delivery": credential.delivery, "env": credential.env,
                             "value": value})
            else:
                logger.warning("bundle_delivered_secret_not_set", bundle_id=bundle_id, name=credential.name)
    return rows


# --- every row of the tenant's bundle spaces ---


def grouped_space_rows(vault: Any, tenant_id: str) -> List[Dict[str, Any]]:
    """Every row of ``tenant_id``'s bundle spaces, metadata only, grouped by bundle: ``[{bundle_id, credentials: [...]}]``, bundles in name order."""
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for credential_id in vault.tenant_credential_ids(tenant_id, BUNDLE_PREFIX):
        ref = parse_bundle_credential(credential_id)
        if ref is None:
            continue
        row = vault.read_tenant_row(tenant_id, credential_id)
        metadata = row[0] if row else {}
        groups.setdefault(ref.bundle_id, []).append({
            "credential_id": credential_id, "bundle_id": ref.bundle_id, "name": ref.name, "scope": ref.scope,
            "principal_id": ref.principal_id or None, "set_at": _iso(metadata.get("created_at")),
            "set_by": metadata.get("created_by") or None,
        })
    return [{"bundle_id": bundle, "credentials": rows} for bundle, rows in sorted(groups.items())]


def _delete_row(vault: Any, tenant_id: str, credential_id: str) -> bool:
    ref = parse_bundle_credential(credential_id)
    if ref is None:
        return False
    # A user-scope row is owned by its principal; a tenant-scope row by no one.
    return bool(vault.delete_credential(credential_id=credential_id, principal_id=ref.principal_id,
                                        tenant_id=tenant_id))


def remove_row(vault: Any, tenant_id: str, bundle_id: str, credential_id: str, *, actor: str) -> bool:
    """Delete one row of ``bundle_id``'s space in ``tenant_id`` (an audit row); False when it is not that space's."""
    ref = parse_bundle_credential(credential_id)
    if ref is None or ref.bundle_id != bundle_id:
        return False
    deleted = _delete_row(vault, tenant_id, credential_id)
    logger.info("bundle_credential_removed", bundle_id=bundle_id, credential_id=credential_id, tenant_id=tenant_id,
                actor=actor, deleted=deleted)
    if deleted:
        _audit(AUDIT_SPACE_ROW_REMOVED, tenant_id=tenant_id, bundle_id=bundle_id,
               name=credential_id[len(bundle_space_prefix(bundle_id)):], actor=actor)
    return deleted


def delete_bundle_space(vault: Any, tenant_id: str, bundle_id: str) -> Dict[str, Any]:
    """Delete every row of ``bundle_id``'s space in ``tenant_id`` (uninstall): ``{deleted, failed}`` ids."""
    deleted: List[str] = []
    failed: List[str] = []
    for credential_id in vault.tenant_credential_ids(tenant_id, bundle_space_prefix(bundle_id)):
        try:
            ok = _delete_row(vault, tenant_id, credential_id)
        except Exception as exc:
            logger.error("bundle_space_row_delete_failed", bundle_id=bundle_id, tenant_id=tenant_id,
                         credential_id=credential_id, error=str(exc), error_type=type(exc).__name__, exc_info=True)
            ok = False
        (deleted if ok else failed).append(credential_id)
    logger.info("bundle_space_deleted", bundle_id=bundle_id, tenant_id=tenant_id, deleted=len(deleted),
                failed=len(failed))
    return {"deleted": deleted, "failed": failed}


__all__ = [
    "AUDIT_SECRET_CLEARED",
    "AUDIT_SECRET_SET",
    "AUDIT_SPACE_ROW_REMOVED",
    "clear_secret",
    "declared_secrets",
    "delete_bundle_space",
    "grouped_space_rows",
    "is_required_secret",
    "missing_required",
    "remove_row",
    "secret_status",
    "set_secret",
]
