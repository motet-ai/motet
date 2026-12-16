"""
Motet - Encryption Service for Redis Data at Rest

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Application-level encryption service for Redis data at rest.
    Uses AES-256-GCM with tenant-specific keys stored in Vault.
    Implements Phase 1B of Tenant-Specific Encryption.

    Lease mode (a seat): when MOTET_VAULT_RESOLVE_URL is set the service
    fetches tenant KEKs via the cloud vault HTTPS endpoint with the seat's
    lease instead of a DistributedVaultService (which needs the master key).
    All AES-256-GCM crypto remains local; only KEK retrieval is proxied.

Dependencies:
    - cryptography: AES-GCM encryption primitives
    - motet.core.security.vault_service: Vault service for key management (cloud mode)
    - motet.core.security.seat_vault_client: the seat's vault client (lease mode)
    - base64: Encoding/decoding of binary data
    - os: Random IV generation

Usage:
    from motet.core.security.encryption_service import get_encryption_service

    svc = get_encryption_service()
    encrypted_blob = svc.encrypt(data_bytes, tenant_id="tenant-123")
    plaintext_bytes = svc.decrypt(encrypted_blob)

Notes:
    - Uses AES-256-GCM for authenticated encryption
    - Tenant keys are stored in Vault with CRITICAL security level
    - Keys are cached in memory for performance
    - Cloud mode: generates a tenant KEK only when the vault record holds no
      row for it, and stores it only if still absent (``if_absent``), so two
      processes cannot both mint one; the loser reads the winner's. A
      retrieve miss when a row is already present fails instead of minting
      a second key.
    - The in-process KEK caches are dropped for a tenant when its
      ``encryption:tenant:{tid}`` (or ``:previous``) row changes
      (``VaultCacheObserver`` on ``vault.credential_changed``).
    - ``wrap_key`` / ``unwrap_key`` take an optional ``aad``: a key wrapped
      under one AAD (a seat's shelf key, bound to its tenant, alias and key
      id) opens only under the same bytes, so it cannot be moved to another
      record.
    - Unwrap tries the current tenant KEK, then ``encryption:tenant:{tid}:previous``
      so ciphertext written before a rotation still opens; the previous KEK
      is fetched only when the current one does not match or does not open
      the DEK, so a first unwrap costs one fetch. A previous-KEK fetch that
      fails (the vault unreachable) raises and is not cached: an outage never
      reads as "no previous KEK", which would make older records look
      undecryptable.
    - A tenant KEK row (``encryption:tenant:{tid}``) is stored with its
      ``tenant_id``, so it lives in that tenant's home in the vault record,
      never among the platform's rows
    - Lease mode (a seat): KEK generation is disabled; KEKs are
      fetched from the cloud vault resolve endpoint over HTTPS
    - A KEK row (current or previous) that does not decrypt raises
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
import structlog
import hashlib
from typing import Any, Dict, Iterator, Optional
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .vault_service import (
    DistributedVaultService,
    CredentialType,
    CredentialScope,
    CredentialAccessRequest
)
from motet.core.security.record_errors import RecordUnreadable, VaultUnavailable

logger = structlog.get_logger(__name__)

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
        
        self._key_cache: Dict[str, bytes] = {}
        self._previous_key_cache: Dict[str, Optional[bytes]] = {}
        self._system_principal_id = "system"
    
    def get_tenant_key(self, tenant_id: str) -> bytes:
        """
        Get tenant encryption key from vault (with caching).

        In lease mode (a seat) the KEK is fetched from the cloud vault
        resolve endpoint over HTTPS instead of directly from
        Valkey (which would require the master key).
        
        Args:
            tenant_id: Tenant identifier
            
        Returns:
            Encryption key as bytes (32 bytes for AES-256)
            
        Raises:
            EncryptionError: If key retrieval or generation fails
        """
        if tenant_id in self._key_cache:
            logger.debug("Tenant key retrieved from cache", tenant_id=tenant_id)
            return self._key_cache[tenant_id]

        if self._lease_mode:
            return self._get_tenant_key_http(tenant_id)

        return self._get_tenant_key_vault(tenant_id)

    def _fetch_kek(self, credential_id: str, tenant_id: str) -> Optional[bytes]:
        """The 32-byte KEK stored as ``credential_id``; None when the vault holds no row for it.

        Lease mode (a seat) reads it through the resolve endpoint, cloud mode
        from the vault service. Raises ``EncryptionError`` when the resolve
        call failed (an unreachable API, a dead lease) or was refused, or
        the row holds no valid key; ``VaultUnavailable`` when the vault
        service in this process could not read its store.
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
        if not data:
            return None
        key_b64 = data.get("key")
        if not key_b64:
            raise EncryptionError(f"Tenant key missing 'key' field: {credential_id}")
        key = base64.b64decode(key_b64)
        if len(key) != 32:
            raise EncryptionError(f"Invalid tenant key length: {len(key)} bytes (expected 32)")
        return key

    def _get_tenant_key_http(self, tenant_id: str) -> bytes:
        """Fetch tenant KEK via the cloud vault resolve endpoint (lease mode)."""
        try:
            key = self._fetch_kek(f"encryption:tenant:{tenant_id}", tenant_id)
            if key is None:
                raise EncryptionError(
                    f"Tenant KEK not found via vault resolve (tenant may not "
                    f"be provisioned on the cloud): {tenant_id}"
                )
            self._key_cache[tenant_id] = key
            logger.info("tenant_kek_retrieved_via_http",
                        tenant_id=tenant_id)
            return key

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
        return bool(self.vault.credential_exists(f"encryption:tenant:{tenant_id}", tenant_id=tenant_id))

    def _get_tenant_key_vault(self, tenant_id: str) -> bytes:
        """Fetch tenant KEK from DistributedVaultService (cloud mode)."""
        try:
            key = self._fetch_kek(f"encryption:tenant:{tenant_id}", tenant_id)
            if key is not None:
                self._key_cache[tenant_id] = key
                logger.info("Tenant encryption key retrieved from vault", tenant_id=tenant_id)
                return key
            if self._tenant_kek_row_exists(tenant_id):
                raise EncryptionError(
                    f"Tenant KEK vault row exists but could not be retrieved for {tenant_id}"
                )
            logger.info("Generating new tenant encryption key", tenant_id=tenant_id)
            return self._generate_and_store_tenant_key(tenant_id)
                
        except Exception as e:
            logger.error("Failed to get tenant encryption key",
                        tenant_id=tenant_id,
                        error=str(e),
                        exc_info=True)
            raise EncryptionError(f"Failed to get tenant encryption key: {e}") from e
    
    def _generate_and_store_tenant_key(self, tenant_id: str) -> bytes:
        """
        Generate a new tenant encryption key and store it in vault.
        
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
            # Generate new AES-256 key (32 bytes)
            key = AESGCM.generate_key(bit_length=256)
            
            # Encode key as base64 for storage
            key_b64 = base64.b64encode(key).decode('utf-8')
            
            # Store in vault
            credential_id = f"encryption:tenant:{tenant_id}"
            success = self.vault.store_credential(
                credential_id=credential_id,
                credential_data={"key": key_b64},
                credential_type=CredentialType.CUSTOM,
                scope=CredentialScope.GLOBAL,  # Global scope for system access
                principal_id=self._system_principal_id,
                tenant_id=tenant_id,
                description=f"Encryption key for tenant {tenant_id} (AES-256-GCM)",
                if_absent=True,
            )
            
            if not success:
                if self._tenant_kek_row_exists(tenant_id):
                    # Another process minted it between our check and our insert: use theirs.
                    logger.info("tenant_kek_minted_elsewhere", tenant_id=tenant_id)
                    return self._get_tenant_key_vault(tenant_id)
                raise EncryptionError(f"Failed to store tenant encryption key in vault: {tenant_id}")
            
            # Cache for performance
            self._key_cache[tenant_id] = key
            
            logger.info("Generated and stored new tenant encryption key", tenant_id=tenant_id)
            return key
            
        except Exception as e:
            logger.error("Failed to generate and store tenant encryption key",
                        tenant_id=tenant_id,
                        error=str(e),
                        exc_info=True)
            raise EncryptionError(f"Failed to generate tenant encryption key: {e}") from e
    
    def encrypt(self, data: bytes, tenant_id: str) -> Dict[str, Any]:
        """
        Encrypt data with tenant key using AES-256-GCM.
        
        Args:
            data: Plaintext data to encrypt (bytes)
            tenant_id: Tenant identifier for key selection
            
        Returns:
            Dictionary with encrypted_data, iv, tenant_id, and encryption_version
            Format matches ADR-0056 Phase 1B specification
            
        Raises:
            EncryptionError: If encryption fails
        """
        try:
            # Get tenant encryption key
            key = self.get_tenant_key(tenant_id)
            
            # Create AES-GCM cipher
            aesgcm = AESGCM(key)
            
            # Generate random IV (nonce) - 96 bits (12 bytes) for GCM
            iv = os.urandom(12)
            
            # Encrypt and authenticate
            # Associated data is None (no additional authenticated data)
            encrypted_data = aesgcm.encrypt(iv, data, None)
            
            # Return encrypted blob as dict (for Redis hash storage)
            encrypted_blob = {
                "encrypted_data": base64.b64encode(encrypted_data).decode('utf-8'),
                "iv": base64.b64encode(iv).decode('utf-8'),
                "tenant_id": tenant_id,
                "encryption_version": "aes-256-gcm-v1"
            }
            
            logger.debug("Data encrypted successfully",
                        tenant_id=tenant_id,
                        data_size_bytes=len(data),
                        encrypted_size_bytes=len(encrypted_data))
            
            return encrypted_blob
            
        except Exception as e:
            logger.error("Failed to encrypt data",
                        tenant_id=tenant_id,
                        error=str(e),
                        exc_info=True)
            raise EncryptionError(f"Encryption failed: {e}") from e
    
    def decrypt(self, encrypted_blob: Dict[str, Any]) -> bytes:
        """
        Decrypt data with tenant key.
        
        Args:
            encrypted_blob: Dictionary with encrypted_data, iv, tenant_id, encryption_version
            
        Returns:
            Plaintext data as bytes
            
        Raises:
            EncryptionError: If decryption fails (invalid key, corrupted data, etc.)
        """
        try:
            # Extract fields from encrypted blob
            tenant_id = encrypted_blob.get("tenant_id")
            if not tenant_id:
                raise EncryptionError("Missing tenant_id in encrypted blob")
            
            encryption_version = encrypted_blob.get("encryption_version")
            if encryption_version != "aes-256-gcm-v1":
                raise EncryptionError(f"Unsupported encryption version: {encryption_version}")
            
            encrypted_data_b64 = encrypted_blob.get("encrypted_data")
            iv_b64 = encrypted_blob.get("iv")
            
            if not encrypted_data_b64 or not iv_b64:
                raise EncryptionError("Missing encrypted_data or iv in encrypted blob")
            
            # Decode base64
            encrypted_data = base64.b64decode(encrypted_data_b64)
            iv = base64.b64decode(iv_b64)
            
            # Get tenant encryption key
            key = self.get_tenant_key(tenant_id)
            
            # Create AES-GCM cipher
            aesgcm = AESGCM(key)
            
            # Decrypt and verify authentication tag
            # Associated data is None (no additional authenticated data)
            plaintext = aesgcm.decrypt(iv, encrypted_data, None)
            
            logger.debug("Data decrypted successfully",
                        tenant_id=tenant_id,
                        plaintext_size_bytes=len(plaintext))
            
            return plaintext
            
        except Exception as e:
            logger.error("Failed to decrypt data",
                        tenant_id=encrypted_blob.get("tenant_id"),
                        error=str(e),
                        exc_info=True)
            raise EncryptionError(f"Decryption failed: {e}") from e
    
    def wrap_key(self, dek: bytes, tenant_id: str, *, aad: Optional[bytes] = None) -> Dict[str, Any]:
        """
        Wrap (encrypt) a data encryption key (DEK) with tenant key encryption key (KEK).
        
        Used for envelope encryption (Phase 3). The DEK is encrypted with the tenant's KEK
        and stored alongside the encrypted data. This allows key rotation without re-encrypting
        all data - only the DEKs need to be re-encrypted.
        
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
            kek_fingerprint = hashlib.sha256(kek).hexdigest()
            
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
                # ADR-0056 hardening: include KEK identity metadata to support rotation/audit.
                # Note: Vault-backed KEK versioning is not yet implemented; this fingerprint
                # provides a stable identifier for the KEK material in use.
                "kek_id": f"encryption:tenant:{tenant_id}",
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
    
    def _previous_tenant_keys(self, tenant_id: str) -> list[bytes]:
        """KEKs stored as ``encryption:tenant:{tid}:previous`` after a rotation.

        Lease mode (a seat) reads it through the resolve
        endpoint, under the same tenant check as the current KEK. Only an
        absent row is cached as "no previous KEK". A fetch that fails raises
        as itself (``VaultUnavailable``, ``EncryptionError``) and is not
        cached, so an outage never makes an older record read as
        undecryptable; a row that does not decrypt raises ``RecordUnreadable``.
        """
        if tenant_id in self._previous_key_cache:
            prev = self._previous_key_cache[tenant_id]
            return [prev] if prev else []
        if not self._lease_mode and self.vault is None:
            self._previous_key_cache[tenant_id] = None
            return []
        try:
            key = self._fetch_kek(f"encryption:tenant:{tenant_id}:previous", tenant_id)
        except RecordUnreadable:
            # The row is there and does not open: not "no previous KEK", and not cached as such.
            raise
        except Exception as exc:
            # The vault unreachable: not "no previous KEK" either. Treating it as
            # none would make a record sealed before the rotation look
            # undecryptable, and a caller may replace a record that is unreadable.
            logger.error("previous_tenant_kek_retrieve_failed", tenant_id=tenant_id, error=str(exc),
                         error_type=type(exc).__name__)
            raise
        self._previous_key_cache[tenant_id] = key
        if key is None:
            return []
        logger.info("previous_tenant_kek_retrieved", tenant_id=tenant_id)
        return [key]

    def _unwrap_keks(self, tenant_id: str, expected_fpr: Optional[str]) -> Iterator[bytes]:
        """KEKs to try, a fingerprint match first; the previous KEK is fetched only when the current one is not enough."""
        current = self.get_tenant_key(tenant_id)
        if not expected_fpr or hashlib.sha256(current).hexdigest() == expected_fpr:
            yield current
            yield from (k for k in self._previous_tenant_keys(tenant_id) if k != current)
            return
        previous = [k for k in self._previous_tenant_keys(tenant_id) if k != current]
        matched = [k for k in previous if hashlib.sha256(k).hexdigest() == expected_fpr]
        yield from matched
        yield current
        yield from (k for k in previous if k not in matched)

    def unwrap_key(self, wrapped_blob: Dict[str, Any], *, aad: Optional[bytes] = None) -> bytes:
        """
        Unwrap (decrypt) a data encryption key (DEK) using tenant key encryption key (KEK).
        
        Used for envelope encryption (Phase 3). Decrypts the wrapped DEK so it can be used
        to decrypt the actual data. Tries the current tenant KEK, then a stored previous
        KEK when fingerprints differ after rotation.
        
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
            expected_fpr = wrapped_blob.get("kek_fingerprint_sha256")
            last_error: Optional[Exception] = None
            for kek in self._unwrap_keks(tenant_id, expected_fpr if isinstance(expected_fpr, str) else None):
                try:
                    dek = AESGCM(kek).decrypt(iv, wrapped_dek, aad)
                    logger.debug(
                        "DEK unwrapped successfully",
                        tenant_id=tenant_id,
                        dek_size_bytes=len(dek),
                    )
                    return dek
                except Exception as exc:
                    last_error = exc
            # Every KEK was fetched and none opens the DEK: the record's, not the vault's, problem.
            raise SealedDataMismatch(
                f"Key unwrapping failed: no KEK of tenant {tenant_id} opens the DEK "
                f"({type(last_error).__name__ if last_error else 'no KEK'})"
            ) from last_error
            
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
        Clear key cache (for testing or key rotation).
        
        Args:
            tenant_id: Specific tenant to clear (None = clear all)
        """
        if tenant_id:
            if tenant_id in self._key_cache:
                del self._key_cache[tenant_id]
                logger.debug("Cleared key cache for tenant", tenant_id=tenant_id)
            self._previous_key_cache.pop(tenant_id, None)
        else:
            self._key_cache.clear()
            self._previous_key_cache.clear()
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

