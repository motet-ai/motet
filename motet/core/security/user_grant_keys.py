"""
Motet - User grant keys: custody of the signing key and the public JWKS

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    The Ed25519 key that signs user grants lives in the platform vault
    under ``platform:user_grant_signing_key``: a platform row
    (``motet:vault:…``) that the vault's ``/resolve`` refuses to every seat
    lease, and that the Valkey gateway denies to seats. The
    API process and the platform worker load it in-process through the
    vault service and mint; every other process verifies with the public
    JWKS it is given.

    The row holds the active private key (PKCS8 PEM) and the public JWKs of
    the keys it replaced, kept for the rotation overlap so grants signed
    just before a rotation still verify.

Dependencies:
    - motet.core.security.user_grants: GrantKeyRing
    - motet.core.security.vault_service: the platform vault (in-process only)
    - motet.core.workers.worker_assignment: only a whole-fleet process may hold the key

Usage:
    from motet.core.security.user_grant_keys import grant_key_ring, grant_jwks

    ring = grant_key_ring()          # API / platform worker: mint with it
    jwks = grant_jwks()              # public keys for seats and the vault
    jwks = verifier_jwks()           # any process: the ring's, or a seat's MOTET_USER_GRANT_JWKS

Notes:
    - ``grant_key_ring(create=True)`` generates and stores the first key when
      the row is missing (API startup); a missing row with ``create=False``
      raises, so a misconfigured process fails loudly instead of minting
      with a key nobody can verify. Only a row that is absent counts as
      missing: a read that fails (``key_read_failed``) or a row that does
      not decrypt (``RecordUnreadable``) raises, so nothing mints over it.
    - The ring is cached for ``_RING_TTL_SECONDS`` so a rotation reaches
      every minting process within a minute.
    - ``rotate_grant_signing_key`` keeps the last ``_KEEP_PREVIOUS`` public
      keys; a grant lives 15 minutes, far inside the overlap.
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional, Tuple

import structlog

from motet.core.security.user_grants import GrantKeyRing, UserGrantError

logger = structlog.get_logger(__name__)

USER_GRANT_KEY_CREDENTIAL_ID = "platform:user_grant_signing_key"
_RING_TTL_SECONDS = 60.0
_KEEP_PREVIOUS = 2
_SYSTEM_PRINCIPAL = "system"

_cache: Dict[str, Tuple[float, GrantKeyRing]] = {}


def _require_platform_process() -> None:
    from motet.core.workers.worker_assignment import serves_whole_fleet

    if not serves_whole_fleet():
        raise UserGrantError("not_platform", "only the API and the platform worker hold the grant signing key")


_vault_service: Any = None


def _vault() -> Any:
    """This process's platform vault service (built once; it holds the master key)."""
    global _vault_service
    if _vault_service is None:
        from motet.core.security.vault_service import DistributedVaultService

        _vault_service = DistributedVaultService()
    return _vault_service


def _read_row(vault: Any) -> Optional[Dict[str, Any]]:
    from motet.core.security.vault_service import CredentialAccessRequest

    from motet.core.security.record_errors import VaultUnavailable

    try:
        response = vault.retrieve_credential(
            CredentialAccessRequest(principal_id=_SYSTEM_PRINCIPAL, credential_key=USER_GRANT_KEY_CREDENTIAL_ID, tenant_id=None)
        )
    except VaultUnavailable as exc:
        # An outage is not "missing": minting here would replace a key that exists.
        raise UserGrantError("key_read_failed", f"{USER_GRANT_KEY_CREDENTIAL_ID} could not be read: {exc.reason}") from exc
    if response.success and response.credential_data:
        return dict(response.credential_data)
    if str(response.error_message or "").startswith("Credential not found"):
        return None
    # Any other failed read is not "missing": minting here would replace a key that exists.
    raise UserGrantError("key_read_failed", f"{USER_GRANT_KEY_CREDENTIAL_ID} could not be read: {response.error_message}")


def _write_row(vault: Any, ring: GrantKeyRing, previous: list) -> None:
    from motet.core.security.vault_service import CredentialScope, CredentialType

    stored = vault.store_credential(
        credential_id=USER_GRANT_KEY_CREDENTIAL_ID,
        credential_data={"active_pem": ring.private_pem(), "previous": previous},
        credential_type=CredentialType.CUSTOM,
        scope=CredentialScope.GLOBAL,
        principal_id=_SYSTEM_PRINCIPAL,
        tenant_id=None,
        description="User grant signing key (Ed25519); platform processes only",
    )
    if not stored:
        raise UserGrantError("key_store_failed", "the vault did not store the grant signing key")


def grant_key_ring(*, create: bool = False, vault: Any = None, now: Optional[float] = None) -> GrantKeyRing:
    """The signing ring for this platform process (cached a minute); ``create`` makes the first key."""
    _require_platform_process()
    moment = time.monotonic() if now is None else now
    cached = _cache.get("ring")
    if cached is not None and moment - cached[0] < _RING_TTL_SECONDS:
        return cached[1]
    vault = vault or _vault()
    row = _read_row(vault)
    if row is None:
        if not create:
            raise UserGrantError("no_signing_key", f"{USER_GRANT_KEY_CREDENTIAL_ID} is not in the vault")
        ring = GrantKeyRing.generate()
        _write_row(vault, ring, [])
        logger.info("user_grant_signing_key_created", kid=ring.kid)
    else:
        ring = GrantKeyRing.from_pem(str(row["active_pem"]), previous=list(row.get("previous") or []))
    _cache["ring"] = (moment, ring)
    return ring


def grant_jwks(**kwargs: Any) -> Dict[str, Any]:
    """The public keys verifiers accept (active plus the rotation overlap)."""
    return grant_key_ring(**kwargs).jwks()


def verifier_jwks() -> Dict[str, Any]:
    """The public keys this process verifies grants with: the ring on a platform process, else what its host passed.

    A seat gets the JWKS in its wake payload (``MOTET_USER_GRANT_JWKS``); an
    empty key set verifies nothing.
    """
    from motet.core.workers.worker_assignment import serves_whole_fleet

    if serves_whole_fleet():
        return grant_jwks()
    import json
    import os

    try:
        data = json.loads(os.environ.get("MOTET_USER_GRANT_JWKS") or "{}")
    except ValueError:
        return {"keys": []}
    return data if isinstance(data, dict) and isinstance(data.get("keys"), list) else {"keys": []}


def rotate_grant_signing_key(*, vault: Any = None) -> GrantKeyRing:
    """Replace the active key; the replaced public key stays verifiable for the overlap."""
    _require_platform_process()
    vault = vault or _vault()
    current = grant_key_ring(vault=vault, now=float("inf"))  # a fresh read, never the cache
    fresh = GrantKeyRing.generate()
    kept = current.jwks()["keys"][:_KEEP_PREVIOUS]
    _write_row(vault, fresh, kept)
    reset_grant_key_cache()
    logger.info("user_grant_signing_key_rotated", kid=fresh.kid, previous=[k["kid"] for k in kept])
    return grant_key_ring(vault=vault)


def reset_grant_key_cache() -> None:
    _cache.clear()


__all__ = ["USER_GRANT_KEY_CREDENTIAL_ID", "grant_jwks", "grant_key_ring", "reset_grant_key_cache", "rotate_grant_signing_key", "verifier_jwks"]
