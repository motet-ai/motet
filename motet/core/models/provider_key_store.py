"""
Motet - Provider Key Store

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    How the platform sets, checks, reads and removes a tenant's provider
    keys: the vault rows ``provider:{provider}`` in the tenant's home. A
    key is stored only after a validation call passes. A key without a
    ``base_url`` is checked here (the API); a key with one is staged as
    ``provider:{provider}:pending`` and checked by
    ``core.provider_key_check`` on the tenant's own worker seat, then the
    stage is removed whatever the outcome. Setting, replacing, testing and
    removing a key are audit rows (who, when, provider, last four; never
    the value).

Dependencies:
    - motet.core.security.vault_service: the in-process vault (API)
    - motet.core.models.provider_keys: the key document, endpoint rules
    - motet.core.models.provider_key_check: the validation call
    - motet.core.audit.events: ``record_api_action``

Usage:
    from motet.core.models.provider_key_store import set_key, remove_key, read_keys, check_stored_key

    result = set_key(vault, "acme", "openai", document, actor="admin@acme")
    if not result.ok:
        ...  # nothing was stored

Notes:
    - Rows are tenant scope with no owner (any admin of the tenant may
      replace or remove them); ``set_by`` in the document says who set it.
    - ``read_keys`` decrypts to report last four and the endpoint; callers
      never return the key itself.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Tuple

import structlog

from motet.core.models.provider_key_check import KeyCheck, check_provider_key, unpriced_models
from motet.core.models.provider_keys import (
    BASE_URL_PROVIDERS,
    KNOWN_PROVIDERS,
    PROVIDER_LABELS,
    ProviderKeyDocument,
    provider_credential_id,
    validate_base_url,
)

logger = structlog.get_logger(__name__)

AUDIT_KEY_SET = "api.provider_key_set"
AUDIT_KEY_REMOVED = "api.provider_key_removed"
AUDIT_KEY_TESTED = "api.provider_key_tested"

STAGED_SUFFIX = ":pending"


def staged_credential_id(provider: str) -> str:
    """Where a key with its own endpoint waits while the tenant's seat checks it."""
    return provider_credential_id(provider) + STAGED_SUFFIX


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _audit(command_type: str, *, tenant_id: str, provider: str, last_four: str, actor: str, ok: bool = True) -> None:
    """One audit row for a change to a tenant's provider key: who, when, provider, last four; never the key."""
    try:
        from motet.core.audit.events import record_api_action

        record_api_action({
            "command_id": str(uuid.uuid4()),
            "command_type": command_type if ok else f"{command_type}_failed",
            "task_id": f"{provider_credential_id(provider)}:…{last_four}",
            "tenant_id": tenant_id,
            "principal_id": actor,
            "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            "metadata": {"model_provider": provider},
        })
    except Exception as exc:
        logger.warning("provider_key_audit_failed", provider=provider, tenant_id=tenant_id,
                       error=str(exc), error_type=type(exc).__name__)


def known_provider(provider: str) -> str:
    """``provider`` normalized; ValueError when it is not one a tenant may bring a key for."""
    name = (provider or "").strip().lower()
    if name not in KNOWN_PROVIDERS:
        raise ValueError(f"Unknown provider {provider!r}; one of {', '.join(KNOWN_PROVIDERS)}")
    return name


def endpoint_problem(provider: str, doc: ProviderKeyDocument) -> Optional[str]:
    """Why ``doc``'s endpoint cannot be stored for ``provider`` (checked with DNS), or None."""
    if not doc.base_url:
        return None
    if provider not in BASE_URL_PROVIDERS:
        return f"{PROVIDER_LABELS.get(provider, provider)} keys cannot carry their own endpoint"
    return validate_base_url(doc.base_url)


def _store(vault: Any, tenant_id: str, credential_id: str, doc: ProviderKeyDocument, description: str) -> bool:
    from motet.core.security.vault_service import CredentialScope, CredentialType

    return bool(vault.store_credential(
        credential_id=credential_id, credential_data=doc.model_dump(mode="json"),
        credential_type=CredentialType.API_KEY, scope=CredentialScope.TENANT,
        principal_id="", tenant_id=tenant_id,
        description=description,
    ))


def _delete(vault: Any, tenant_id: str, credential_id: str) -> bool:
    return bool(vault.delete_credential(credential_id=credential_id, principal_id="", tenant_id=tenant_id))


SeatCheck = Callable[[str, str], KeyCheck]


def _check(vault: Any, tenant_id: str, provider: str, doc: ProviderKeyDocument, seat_check: Optional[SeatCheck]) -> KeyCheck:
    """The validation call: here for the provider's own endpoint, on the tenant's seat for the key's own."""
    if not doc.base_url:
        return check_provider_key(provider, doc)
    if seat_check is None:
        return KeyCheck(False, "Keys with their own endpoint are checked on the organization's seat; none is available")
    staged = staged_credential_id(provider)
    if not _store(vault, tenant_id, staged, doc, f"{provider} key waiting for its check"):
        return KeyCheck(False, "The vault did not stage the key for its check")
    try:
        return seat_check(tenant_id, provider)
    finally:
        if not _delete(vault, tenant_id, staged):
            logger.warning("provider_key_stage_not_removed", provider=provider, tenant_id=tenant_id)


def set_key(
    vault: Any, tenant_id: str, provider: str, doc: ProviderKeyDocument, *, actor: str,
    seat_check: Optional[SeatCheck] = None,
) -> KeyCheck:
    """Check ``doc`` with the provider, then store it as ``tenant_id``'s key; nothing is stored when the check fails."""
    provider = known_provider(provider)
    problem = endpoint_problem(provider, doc)
    if problem:
        return KeyCheck(False, f"The endpoint is refused: {problem}")
    result = _check(vault, tenant_id, provider, doc, seat_check)
    if not result.ok:
        logger.info("provider_key_not_stored", provider=provider, tenant_id=tenant_id, actor=actor,
                    status_code=result.status_code, last_four=doc.last_four)
        _audit(AUDIT_KEY_SET, tenant_id=tenant_id, provider=provider, last_four=doc.last_four, actor=actor, ok=False)
        return result
    now = _now()
    stored_doc = doc.model_copy(update={"set_at": now, "set_by": actor, "tested_at": now,
                                        "unpriced_models": unpriced_models(provider, doc, result.models)})
    if not _store(vault, tenant_id, provider_credential_id(provider), stored_doc, f"{provider} key of the organization"):
        return KeyCheck(False, "The provider accepted the key but the vault did not store it")
    logger.info("provider_key_set", provider=provider, tenant_id=tenant_id, actor=actor, last_four=doc.last_four,
                own_endpoint=bool(doc.base_url))
    _audit(AUDIT_KEY_SET, tenant_id=tenant_id, provider=provider, last_four=doc.last_four, actor=actor)
    return result


def read_key(vault: Any, tenant_id: str, provider: str) -> Optional[ProviderKeyDocument]:
    """``tenant_id``'s stored key document for ``provider``, or None (an unreadable document is None, logged)."""
    row = vault.read_tenant_row(tenant_id, provider_credential_id(provider))
    if not row or not row[1]:
        return None
    try:
        return ProviderKeyDocument.model_validate(row[1])
    except Exception as exc:
        logger.warning("provider_key_document_invalid", provider=provider, tenant_id=tenant_id,
                       error_type=type(exc).__name__)
        return None


def read_keys(vault: Any, tenant_id: str) -> Dict[str, ProviderKeyDocument]:
    """Every provider ``tenant_id`` has a key for, with its document."""
    out: Dict[str, ProviderKeyDocument] = {}
    for credential_id in vault.tenant_credential_ids(tenant_id, "provider:"):
        provider = credential_id.split(":", 1)[1]
        if provider in KNOWN_PROVIDERS:
            doc = read_key(vault, tenant_id, provider)
            if doc is not None:
                out[provider] = doc
    return out


def providers_with_keys(vault: Any, tenant_id: str) -> Tuple[str, ...]:
    """The providers ``tenant_id`` holds a key for, without reading the keys."""
    ids = vault.tenant_credential_ids(tenant_id, "provider:")
    return tuple(sorted({cid.split(":", 1)[1] for cid in ids if cid.split(":", 1)[1] in KNOWN_PROVIDERS}))


def check_stored_key(vault: Any, tenant_id: str, provider: str, *, actor: str, seat_check: Optional[SeatCheck] = None) -> KeyCheck:
    """Run the validation call on the stored key again; ``tested_at`` moves on success; an audit row either way."""
    provider = known_provider(provider)
    doc = read_key(vault, tenant_id, provider)
    if doc is None:
        return KeyCheck(False, f"No {PROVIDER_LABELS.get(provider, provider)} key is set")
    result = _check(vault, tenant_id, provider, doc, seat_check)
    _audit(AUDIT_KEY_TESTED, tenant_id=tenant_id, provider=provider, last_four=doc.last_four, actor=actor, ok=result.ok)
    if result.ok:
        updated = doc.model_copy(update={"tested_at": _now(),
                                         "unpriced_models": unpriced_models(provider, doc, result.models)})
        _store(vault, tenant_id, provider_credential_id(provider), updated, f"{provider} key of the organization")
    return result


def remove_key(vault: Any, tenant_id: str, provider: str, *, actor: str) -> bool:
    """Delete ``tenant_id``'s key for ``provider``; an audit row when there was one."""
    provider = known_provider(provider)
    doc = read_key(vault, tenant_id, provider)
    deleted = _delete(vault, tenant_id, provider_credential_id(provider))
    logger.info("provider_key_removed", provider=provider, tenant_id=tenant_id, actor=actor, deleted=deleted)
    if deleted:
        _audit(AUDIT_KEY_REMOVED, tenant_id=tenant_id, provider=provider,
               last_four=doc.last_four if doc else "", actor=actor)
    return deleted


__all__ = [
    "AUDIT_KEY_REMOVED", "AUDIT_KEY_SET", "AUDIT_KEY_TESTED", "endpoint_problem", "known_provider",
    "providers_with_keys", "read_key", "read_keys", "remove_key", "set_key", "staged_credential_id", "check_stored_key",
]
