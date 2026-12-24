"""
Motet - Encryption Service for Redis Data at Rest

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    The tenant key service: each tenant's key-encryption key (KEK), read
    from the vault, and the wrap and unwrap of record keys (DEKs) under it
    with AES-256-GCM. The stores that seal data (memory, artifacts, command
    data, seat shelf keys) make a DEK per record and keep it wrapped here.

    Lease mode (a seat): when MOTET_VAULT_RESOLVE_URL is set the service
    fetches tenant KEKs via the cloud vault HTTPS endpoint with the seat's
    lease instead of a DistributedVaultService (which needs the master key).
    All AES-256-GCM crypto remains local; only KEK retrieval is proxied.

Dependencies:
    - cryptography: AES-GCM encryption primitives
    - motet.core.security.vault_service: Vault service for key management (cloud mode)
    - motet.core.security.seat_vault_client: the seat's vault client (lease mode)
    - motet.core.security.tenant_key_versions: key row names and the current row's fields
    - base64: Encoding/decoding of binary data
    - os: Random IV generation

Usage:
    from motet.core.security.encryption_service import get_encryption_service

    svc = get_encryption_service()
    wrapped = svc.wrap_key(dek, "acme", aad=aad)     # under the tenant's current key
    dek = svc.unwrap_key(wrapped, aad=aad)           # under the version the wrap names

Notes:
    - Uses AES-256-GCM for authenticated encryption
    - Tenant keys are stored in Vault with CRITICAL security level
    - Keys are cached in memory for performance
    - Cloud mode: generates a tenant KEK only when the vault record holds no
      row for it, and stores it only if still absent (``if_absent``), so two
      processes cannot both mint one; the loser reads the winner's. A
      retrieve miss when a row is already present fails instead of minting
      a second key.
    - Key versions (``motet.core.security.tenant_key_versions``): the
      current row ``encryption:tenant:{tid}`` and one row per key a
      rotation replaced, ``encryption:tenant:{tid}:v{n}``. New wraps are
      made under the current key; an unwrap reads the version whose
      fingerprint the wrap records (``kek_fingerprint_sha256``), reading
      the current row again once when no version it holds has that
      fingerprint (another process rotated since). A wrap that names no
      fingerprint, or one no version has, is a record that does not open
      (``SealedDataMismatch``).
    - ``derivation_key`` is the version search and workspace authorities
      derive from (``derivation_version``); it moves only in an emergency
      rotation (``motet.core.security.tenant_key_rotation``).
    - Cache bound: a key row and a kept version are read again after
      ``MOTET_TENANT_KEY_CACHE_SECONDS`` (3600 by default) in every process,
      seats included, so a process that missed the change event follows a
      rotation within it. The caches of a tenant are dropped when any of
      its key rows changes (``VaultCacheObserver`` on
      ``vault.credential_changed``, announced on the tenant's channel and on
      the platform channel).
    - A version row that cannot be fetched raises and is not cached: an
      outage never reads as "no such version".
    - A tenant KEK row (``encryption:tenant:{tid}``) is stored with its
      ``tenant_id``, so it lives in that tenant's home in the vault record,
      never among the platform's rows
    - Lease mode (a seat): KEK generation is disabled; KEKs are
      fetched from the cloud vault resolve endpoint over HTTPS
    - A key row (current or kept) that does not decrypt raises
      ``RecordUnreadable``; it is never "no KEK", so nothing mints over it.
    - ``SealedDataMismatch`` (an ``EncryptionError``) is a fact about the
      record: an AES-GCM tag that fails (wrong key or AAD, named with the
      context and tenant), a DEK no KEK of the tenant opens, a malformed key
      blob. A KEK that could not be fetched is a plain ``EncryptionError``
      or the transport's error, so callers never take an outage for
      unreadable data.
    - Nothing derived from ``MOTET_VAULT_MASTER_KEY`` is logged. The key is
      a passphrase the vault stretches with PBKDF2; a plain digest of it in
      a log line would let a log reader test guesses cheaply.
"""


import os
import base64
import time
import structlog
from typing import Any, Dict, Optional, Tuple
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .vault_service import (
    DistributedVaultService,
    CredentialType,
    CredentialScope,
    CredentialAccessRequest
)
from motet.core.security.record_errors import VaultUnavailable
from motet.core.security.tenant_key_versions import (
    KeyRow,
    current_credential_id,
    decode_key,
    encode_key,
    fingerprint,
    version_credential_id,
)
from motet.core.utils.env import env_int

logger = structlog.get_logger(__name__)

#: How long a process keeps a tenant's key row and kept versions before reading them again.
ENV_KEY_CACHE_SECONDS = "MOTET_TENANT_KEY_CACHE_SECONDS"
DEFAULT_KEY_CACHE_SECONDS = 3600


class EncryptionError(Exception):
    """Exception raised for encryption/decryption errors."""
    pass


class SealedDataMismatch(EncryptionError):
    """Stored ciphertext that does not open under the keys and AAD this stack holds, or a malformed key blob.

    A fact about the record, not the infrastructure: a KEK that could not be
    fetched (Valkey or the vault record unreachable) is a plain
    ``EncryptionError`` or the transport's own error.
    """


class EncryptionService:
    """
    Application-level encryption service for Redis data.
    Uses AES-256-GCM with tenant-specific keys from vault.
    
    Tenant-specific encryption: one KEK per tenant wraps each DEK.

    When MOTET_VAULT_RESOLVE_URL is set the service runs in lease mode (a
    seat): tenant KEKs are fetched via the cloud vault HTTPS endpoint and
    the master key is never required in the process.
    """
    
    def __init__(self, vault_service: Optional[DistributedVaultService] = None):
        """
        Initialize encryption service.
        
        Args:
            vault_service: Vault service instance (creates new if not provided).
                           Ignored in lease mode (a seat).
        """
        self._lease_mode = bool(os.getenv("MOTET_VAULT_RESOLVE_URL", "").strip())

        if self._lease_mode:
            from motet.core.security.seat_vault_client import HttpVaultClient
            self._http_vault: Optional["HttpVaultClient"] = HttpVaultClient()
            self.vault: Optional[DistributedVaultService] = None  # type: ignore[assignment]
            logger.info("encryption_service_lease_mode",
                        resolve_url=os.getenv("MOTET_VAULT_RESOLVE_URL"))
        else:
            self._http_vault = None
            if vault_service is None:
                self.vault = DistributedVaultService()
            else:
                self.vault = vault_service
        
        # tenant -> (current key row, monotonic time read); (tenant, version) -> (kept key, time read).
        self._key_cache: Dict[str, Tuple[KeyRow, float]] = {}
        self._version_cache: Dict[Tuple[str, int], Tuple[bytes, float]] = {}
        self._cache_seconds = float(env_int(ENV_KEY_CACHE_SECONDS, DEFAULT_KEY_CACHE_SECONDS))
        self._system_principal_id = "system"

    @property
    def holds_the_vault(self) -> bool:
        """Whether this process reads and writes key rows itself (the platform), not through a seat's lease."""
        return not self._lease_mode and self.vault is not None

    def store_key_row(self, credential_id: str, tenant_id: str, data: Dict[str, Any], *, if_absent: bool,
                      description: str) -> bool:
        """Store one key row (the current one or a kept version) in the tenant's home in the vault; False when
        the vault did not store it (``if_absent``: a row was there)."""
        assert self.vault is not None
        return bool(self.vault.store_credential(
            credential_id=credential_id, credential_data=data, credential_type=CredentialType.CUSTOM,
            scope=CredentialScope.GLOBAL,  # read by the key service as the system, never by a person
            principal_id=self._system_principal_id, tenant_id=tenant_id, description=description,
            if_absent=if_absent,
        ))

    def _cached(self, at: float) -> bool:
        """Whether an entry read at ``at`` is inside the cache bound."""
        return time.monotonic() - at < self._cache_seconds

    def tenant_key_row(self, tenant_id: str, *, fresh: bool = False) -> KeyRow:
        """The tenant's current key row, cached for at most the cache bound (``fresh``: read it now).

        Cloud mode mints and stores a key for a tenant the vault holds no row
        for; lease mode (a seat) reads it through the resolve endpoint.

        Raises:
            EncryptionError: the row could not be read, or it holds no valid key
        """
        cached = self._key_cache.get(tenant_id)
        if cached is not None and not fresh and self._cached(cached[1]):
            return cached[0]
        if fresh and self._http_vault is not None:
            # A seat's resolve answers are cached too: a fresh read asks the vault, not that copy.
            self._http_vault.evict_credential(current_credential_id(tenant_id))
        row = self._read_row_http(tenant_id) if self._lease_mode else self._read_row_vault(tenant_id)
        self._key_cache[tenant_id] = (row, time.monotonic())
        return row

    def get_tenant_key(self, tenant_id: str) -> bytes:
        """The tenant's current key (32 bytes): new wraps are made under it."""
        return self.tenant_key_row(tenant_id).key

    def version_key(self, tenant_id: str, version: int) -> bytes:
        """Version ``version`` of the tenant's key: the current key, or the row a rotation kept for it.

        Raises:
            EncryptionError: the current row names a version no row keeps, or
                the kept row's key does not have the fingerprint the current
                row records for it
        """
        row = self.tenant_key_row(tenant_id)
        if version == row.version:
            return row.key
        cached = self._version_cache.get((tenant_id, version))
        if cached is not None and self._cached(cached[1]):
            return cached[0]
        credential_id = version_credential_id(tenant_id, version)
        data = self.fetch_key_row(credential_id, tenant_id)
        if data is None:
            raise EncryptionError(f"Tenant {tenant_id} names key version {version} but no row keeps it "
                                  f"({credential_id})")
        try:
            key = decode_key(data.get("key"), credential_id)
        except ValueError as exc:
            raise EncryptionError(str(exc)) from exc
        expected = row.versions.get(version)
        if expected and fingerprint(key) != expected:
            raise EncryptionError(f"Key row {credential_id} does not hold the key tenant {tenant_id} "
                                  f"records for version {version}")
        self._version_cache[(tenant_id, version)] = (key, time.monotonic())
        logger.info("tenant_key_version_retrieved", tenant_id=tenant_id, version=version)
        return key

    def derivation_key(self, tenant_id: str) -> Tuple[int, bytes]:
        """``(version, key)`` of the derivation version: what search and workspace authorities derive from."""
        row = self.tenant_key_row(tenant_id)
        return row.derivation_version, self.version_key(tenant_id, row.derivation_version)

    def fetch_key_row(self, credential_id: str, tenant_id: str) -> Optional[Dict[str, Any]]:
        """The data of key row ``credential_id``; None when the vault holds no row for it.

        Lease mode (a seat) reads it through the resolve endpoint, cloud mode
        from the vault service. Raises ``EncryptionError`` when the resolve
        call failed (an unreachable API, a dead lease) or was refused;
        ``VaultUnavailable`` when the vault service in this process could
        not read its store; ``RecordUnreadable`` when the row does not
        decrypt.
        """
        if self._lease_mode:
            assert self._http_vault is not None
            try:
                data = self._http_vault._resolve(credential_id)
            except VaultUnavailable as exc:
                raise EncryptionError(
                    f"Could not fetch {credential_id} for {tenant_id}: vault resolve failed: {exc.reason}"
                ) from exc
            failure = getattr(self._http_vault, "last_failure", "")
            if not data and failure:
                raise EncryptionError(f"Could not fetch {credential_id} for {tenant_id}: vault resolve failed: {failure}")
        else:
            assert self.vault is not None
            response = self.vault.retrieve_credential(CredentialAccessRequest(
                principal_id=self._system_principal_id, credential_key=credential_id, tenant_id=tenant_id,
            ))
            data = response.credential_data if response.success else None
        return dict(data) if data else None

    def _parse_row(self, data: Dict[str, Any], tenant_id: str) -> KeyRow:
        try:
            return KeyRow.from_data(data, credential_id=current_credential_id(tenant_id))
        except ValueError as exc:
            raise EncryptionError(str(exc)) from exc

    def _read_row_http(self, tenant_id: str) -> KeyRow:
        """The current key row through the cloud vault resolve endpoint (lease mode)."""
        try:
            data = self.fetch_key_row(current_credential_id(tenant_id), tenant_id)
            if data is None:
                raise EncryptionError(
                    f"Tenant KEK not found via vault resolve (tenant may not "
                    f"be provisioned on the cloud): {tenant_id}"
                )
            row = self._parse_row(data, tenant_id)
            logger.info("tenant_kek_retrieved_via_http", tenant_id=tenant_id, version=row.version)
            return row
        except EncryptionError:
            raise
        except Exception as e:
            logger.error("Failed to get tenant KEK via HTTP",
                         tenant_id=tenant_id,
                         error=str(e),
                         exc_info=True)
            raise EncryptionError(
                f"Failed to get tenant encryption key via HTTP: {e}"
            ) from e

    def _tenant_kek_row_exists(self, tenant_id: str) -> bool:
        """True when the vault record already holds this tenant's KEK row (expired or not)."""
        assert self.vault is not None
        return bool(self.vault.credential_exists(current_credential_id(tenant_id), tenant_id=tenant_id))

    def _read_row_vault(self, tenant_id: str) -> KeyRow:
        """The current key row from DistributedVaultService (cloud mode), minted when the vault holds none."""
        try:
            data = self.fetch_key_row(current_credential_id(tenant_id), tenant_id)
            if data is not None:
                row = self._parse_row(data, tenant_id)
                logger.info("Tenant encryption key retrieved from vault", tenant_id=tenant_id, version=row.version)
                return row
            if self._tenant_kek_row_exists(tenant_id):
                raise EncryptionError(
                    f"Tenant KEK vault row exists but could not be retrieved for {tenant_id}"
                )
            logger.info("Generating new tenant encryption key", tenant_id=tenant_id)
            return KeyRow(key=self._generate_and_store_tenant_key(tenant_id))

        except Exception as e:
            logger.error("Failed to get tenant encryption key",
                        tenant_id=tenant_id,
                        error=str(e),
                        exc_info=True)
            raise EncryptionError(f"Failed to get tenant encryption key: {e}") from e

    def _generate_and_store_tenant_key(self, tenant_id: str) -> bytes:
        """
        Generate a new tenant encryption key and store it in vault.

        The row holds ``key`` alone: version 1, the derivation version too.

        Args:
            tenant_id: Tenant identifier

        Returns:
            Encryption key as bytes (32 bytes for AES-256)

        Raises:
            EncryptionError: If key generation or storage fails, or if called
                in lease mode (KEK generation is cloud-only).
        """
        if self._lease_mode:
            raise EncryptionError(
                f"Cannot generate a tenant KEK in lease mode (a seat). "
                f"Tenant '{tenant_id}' must be provisioned on the cloud first."
            )

        assert self.vault is not None
        try:
            if self._tenant_kek_row_exists(tenant_id):
                raise EncryptionError(
                    f"Refusing to overwrite an existing tenant KEK for {tenant_id}"
                )
            key = AESGCM.generate_key(bit_length=256)
            success = self.store_key_row(
                current_credential_id(tenant_id), tenant_id, {"key": encode_key(key)}, if_absent=True,
                description=f"Encryption key for tenant {tenant_id} (AES-256-GCM)",
            )

            if not success:
                if self._tenant_kek_row_exists(tenant_id):
                    # Another process minted it between our check and our insert: use theirs.
                    logger.info("tenant_kek_minted_elsewhere", tenant_id=tenant_id)
                    return self._read_row_vault(tenant_id).key
                raise EncryptionError(f"Failed to store tenant encryption key in vault: {tenant_id}")

            logger.info("Generated and stored new tenant encryption key", tenant_id=tenant_id)
            return key

        except Exception as e:
            logger.error("Failed to generate and store tenant encryption key",
                        tenant_id=tenant_id,
                        error=str(e),
                        exc_info=True)
            raise EncryptionError(f"Failed to generate tenant encryption key: {e}") from e

    def wrap_key(self, dek: bytes, tenant_id: str, *, aad: Optional[bytes] = None) -> Dict[str, Any]:
        """
        Wrap (encrypt) a data encryption key (DEK) with tenant key encryption key (KEK).
        
        The DEK is encrypted with the tenant's current KEK and stored beside the data it
        sealed, with the KEK's fingerprint, so a rotation of the KEK re-encrypts nothing:
        each wrap stays under the version that made it.
        
        Args:
            dek: Data encryption key to wrap (typically 32 bytes for AES-256)
            tenant_id: Tenant identifier for KEK selection
            aad: Associated data the wrap is bound to; ``unwrap_key`` needs the same bytes
            
        Returns:
            Dictionary with wrapped_key, iv, tenant_id, and encryption_version
            Format: {wrapped_key: base64, iv: base64, tenant_id: str, encryption_version: str}
            
        Raises:
            EncryptionError: If key wrapping fails
        """
        try:
            # Get tenant KEK (key encryption key)
            kek = self.get_tenant_key(tenant_id)
            kek_fingerprint = fingerprint(kek)
            
            # Create AES-GCM cipher with KEK
            aesgcm = AESGCM(kek)
            
            # Generate random IV for wrapping
            iv = os.urandom(12)
            
            # Encrypt the DEK with the KEK
            wrapped_dek = aesgcm.encrypt(iv, dek, aad)
            
            wrapped_blob = {
                "wrapped_key": base64.b64encode(wrapped_dek).decode('utf-8'),
                "iv": base64.b64encode(iv).decode('utf-8'),
                "tenant_id": tenant_id,
                "encryption_version": "aes-256-gcm-v1",
                # The fingerprint names the key version that opens it after rotations.
                "kek_id": current_credential_id(tenant_id),
                "kek_fingerprint_sha256": kek_fingerprint,
            }
            
            logger.debug("DEK wrapped successfully",
                        tenant_id=tenant_id,
                        dek_size_bytes=len(dek))
            
            return wrapped_blob
            
        except Exception as e:
            logger.error("Failed to wrap key",
                        tenant_id=tenant_id,
                        error=str(e),
                        exc_info=True)
            raise EncryptionError(f"Key wrapping failed: {e}") from e
    
    def _unwrap_kek(self, tenant_id: str, fpr: Any) -> bytes:
        """The key version whose fingerprint the wrap records.

        A fingerprint no version of the cached row has may be a key made
        since the row was read (another process rotated it): the row is read
        again once. One no version has after that is the record's fault.
        """
        if not isinstance(fpr, str) or not fpr:
            raise SealedDataMismatch("Missing kek_fingerprint_sha256 in wrapped blob")
        matched = self.tenant_key_row(tenant_id).version_of(fpr)
        if matched is None:
            matched = self.tenant_key_row(tenant_id, fresh=True).version_of(fpr)
        if matched is None:
            raise SealedDataMismatch(f"Key unwrapping failed: the wrap names a key (fingerprint {fpr[:12]}) that "
                                     f"no version of tenant {tenant_id}'s key has")
        return self.version_key(tenant_id, matched)

    def unwrap_key(self, wrapped_blob: Dict[str, Any], *, aad: Optional[bytes] = None) -> bytes:
        """
        Unwrap (decrypt) a data encryption key (DEK) using tenant key encryption key (KEK).
        
        Decrypts the wrapped DEK so it can be used
        to decrypt the actual data, under the key version whose fingerprint the wrap
        records (``_unwrap_kek``).
        
        Args:
            wrapped_blob: Dictionary with wrapped_key, iv, tenant_id, encryption_version
            aad: The associated data the key was wrapped under (None when it was wrapped without)
            
        Returns:
            Unwrapped DEK as bytes
            
        Raises:
            EncryptionError: If key unwrapping fails
        """
        try:
            tenant_id = wrapped_blob.get("tenant_id")
            if not tenant_id:
                raise SealedDataMismatch("Missing tenant_id in wrapped key blob")
            
            encryption_version = wrapped_blob.get("encryption_version")
            if encryption_version != "aes-256-gcm-v1":
                raise SealedDataMismatch(f"Unsupported encryption version: {encryption_version}")
            
            wrapped_key_b64 = wrapped_blob.get("wrapped_key")
            iv_b64 = wrapped_blob.get("iv")
            
            if not wrapped_key_b64 or not iv_b64:
                raise SealedDataMismatch("Missing wrapped_key or iv in wrapped blob")
            
            wrapped_dek = base64.b64decode(wrapped_key_b64)
            iv = base64.b64decode(iv_b64)
            kek = self._unwrap_kek(tenant_id, wrapped_blob.get("kek_fingerprint_sha256"))
            try:
                return AESGCM(kek).decrypt(iv, wrapped_dek, aad)
            except (InvalidTag, ValueError) as exc:
                # The key the wrap names was fetched and does not open the DEK (or the wrap's IV is malformed):
                # the record's, not the vault's, problem.
                raise SealedDataMismatch(
                    f"Key unwrapping failed: the KEK of tenant {tenant_id} the wrap names does not open the DEK"
                ) from exc
            
        except EncryptionError:
            raise
        except Exception as e:
            logger.error("Failed to unwrap key",
                        tenant_id=wrapped_blob.get("tenant_id"),
                        error=str(e),
                        exc_info=True)
            raise EncryptionError(f"Key unwrapping failed: {e}") from e
    
    def clear_key_cache(self, tenant_id: Optional[str] = None) -> None:
        """
        Drop the cached key rows and kept versions of ``tenant_id`` (None: of every tenant).

        A rotation and the vault's change event call it; the cache bound
        drops them anyway in a process that missed both.
        """
        if tenant_id:
            self._key_cache.pop(tenant_id, None)
            for cached in [k for k in self._version_cache if k[0] == tenant_id]:
                self._version_cache.pop(cached, None)
            logger.debug("Cleared key cache for tenant", tenant_id=tenant_id)
        else:
            self._key_cache.clear()
            self._version_cache.clear()
            logger.debug("Cleared all key caches")


# Global encryption service instance
_encryption_service: Optional[EncryptionService] = None


def get_encryption_service(vault_service: Optional[DistributedVaultService] = None) -> EncryptionService:
    """
    Get global encryption service instance.
    
    Args:
        vault_service: Optional vault service instance (creates new if not provided)
        
    Returns:
        EncryptionService instance
    """
    global _encryption_service
    
    if _encryption_service is None:
        _encryption_service = EncryptionService(vault_service)
    
    return _encryption_service


__all__ = [
    'EncryptionService',
    'EncryptionError',
    'get_encryption_service'
]

