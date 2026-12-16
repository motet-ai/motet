"""
Motet - Device broker keys: each tenant's broker key pair in the tenant's vault

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A tenant's device broker has one X25519 static key pair. Its devices
    know the public half (handed to each at registration) and open their
    Noise IK session to it; only the broker holds the private half.

    The pair is one row in the tenant's vault, ``device_broker:key``. The
    platform mints it in-process (``ensure_broker_key``, at provisioning
    and at the first device registration of a tenant without one) and
    reads its public half there (``broker_public_key``). The tenant's
    device broker seat reads the row through its lease
    (``load_broker_key``); the vault refuses the row to every other seat,
    to devices and to people, and refuses every write that does not come
    from the platform itself.

Dependencies:
    - motet_sdk.link.noise: ``KeyPair`` and its base64 public key
    - motet_sdk.vault_ids: ``DEVICE_BROKER_KEY_ID``
    - the API's vault service (in-process) and the seat's vault client (lease)

Usage:
    # Platform (API, platform worker): the public key a device registers against
    public = broker_public_key(vault_service, "acme")

    # The tenant's device broker seat
    keys = load_broker_key("acme")

Notes:
    - The row stores both halves base64 (``private``, ``public``), so the
      platform's read needs no key derivation and the seat's read is one
      resolve.
"""

from __future__ import annotations

import base64
from typing import Any, Optional

import structlog

from motet_sdk.link.noise import KeyPair, decode_public_key
from motet_sdk.vault_ids import DEVICE_BROKER_KEY_ID

logger = structlog.get_logger(__name__)


def _encode(keys: KeyPair) -> dict:
    return {"private": base64.b64encode(keys.private).decode("ascii"), "public": keys.public_b64()}


def _decode(row: Any) -> Optional[KeyPair]:
    if not isinstance(row, dict) or not row.get("private"):
        return None
    keys = KeyPair.from_private(base64.b64decode(str(row["private"])))
    if row.get("public") and decode_public_key(str(row["public"])) != keys.public:
        raise RuntimeError("the device broker key row's public half does not match its private half")
    return keys


def ensure_broker_key(vault: Any, tenant_id: str) -> KeyPair:
    """``tenant_id``'s broker key pair, minted and stored when it has none (platform, in-process).

    Raises:
        RuntimeError: The vault did not store a new pair.
    """
    found = _decode((vault.read_tenant_row(tenant_id, DEVICE_BROKER_KEY_ID) or (None, None))[1])
    if found is not None:
        return found
    from motet.core.security.vault_service import CredentialScope, CredentialType

    keys = KeyPair.generate()
    stored = vault.store_credential(
        credential_id=DEVICE_BROKER_KEY_ID, credential_data=_encode(keys), credential_type=CredentialType.CUSTOM,
        scope=CredentialScope.TENANT, principal_id="",
        tenant_id=tenant_id, description="The tenant's device broker key pair (read only by its device broker seat)",
    )
    if not stored:
        raise RuntimeError(f"the vault did not store tenant {tenant_id!r}'s device broker key")
    logger.info("device_broker_key_minted", tenant_id=tenant_id)
    # Two first registrations at once: the row the vault kept wins.
    return _decode(vault.read_tenant_row(tenant_id, DEVICE_BROKER_KEY_ID)[1]) or keys


def broker_public_key(vault: Any, tenant_id: str) -> bytes:
    """The public half of ``tenant_id``'s broker key (minting the pair when it has none)."""
    return ensure_broker_key(vault, tenant_id).public


def load_broker_key(tenant_id: str) -> KeyPair:
    """The broker key pair, read by the tenant's device broker seat through its lease.

    Raises:
        RuntimeError: The vault has no pair for the tenant, or the read failed.
    """
    from motet.core.security.vault_client import get_vault_client

    row, error = get_vault_client().read_as_runtime(DEVICE_BROKER_KEY_ID, tenant_id=tenant_id)
    keys = _decode(row)
    if keys is None:
        raise RuntimeError(f"tenant {tenant_id!r} has no device broker key{': ' + error if error else ''}; "
                           "the platform mints it at the first device registration")
    return keys


__all__ = ["broker_public_key", "ensure_broker_key", "load_broker_key"]
