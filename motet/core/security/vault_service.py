"""
Motet - Vault Service

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Vault Service for the Motet distributed framework: credential storage
    and retrieval with encryption, multi-tenant isolation and distributed
    locks. The record of every row is Postgres (``vault.credentials``,
    ``motet.core.security.vault_record``); Valkey holds a read-through copy
    under the same keys as the row's home (``{tid}:vault:…`` or
    ``motet:vault:…``).

Dependencies:
    - motet.core.security.vault_record: the record (Postgres, or the API's
      record endpoint for a master-key holder without a database URL)
    - cryptography: AES-256-GCM sealing of credential data under the master key
    - redis: the read-through copy and the change generation
    - motet.core.workers.events: the ``vault.credential_changed`` event
    - pydantic: Data validation and models

Usage:
    from motet.core.security.vault_service import DistributedVaultService
    
    vault = DistributedVaultService()
    success = vault.store_credential(
        credential_id="api_key_123",
        credential_data={"key": "secret_value"},
        credential_type=CredentialType.API_KEY,
        scope=CredentialScope.PRINCIPAL,
        principal_id="user123",
        tenant_id="org456"
    )

Notes:
    - A row's ciphertext is bound to its place (``row_binding``): its home,
      its credential id and the fields a read decides on (``BOUND_FIELDS``:
      type, scope, owner, tenant, project, expiry, writer), as the string
      fields the record and Valkey hold. A ciphertext copied to another row,
      or a row whose scope or owner was changed beside it, does not open
      (``RecordUnreadable``). Tags, the description and ``created_at`` are
      not bound. Nothing detects an older ciphertext of the same row with
      its own fields put back.
    - The sealed text is ``mv1.{key id}.{base64}``. The key id names the key
      that sealed it, so a row sealed under another master key says so.
    - A write (store or delete) goes to the record first (one atomic
      statement: an upsert, an insert that does nothing on conflict for
      ``if_absent``, or a delete), then bumps the row's generation
      (``{home}:vault:gen:{id}``) and deletes its Valkey copy, then deletes the id's locator (``motet:vault:locate:{id}``,
      a platform key, in a step of its own after the copy), then publishes
      ``vault.credential_changed`` on the row's tenant channel (the
      platform channel for a ``motet`` row; a tenant KEK row on both,
      since the platform workers hear only the platform channel) so every
      process's ``VaultCacheObserver`` drops its in-process copy. Nothing relies on a
      TTL to forget a changed credential.
    - A read tries the two Valkey hashes; on a miss it reads the record and
      fills Valkey with ``motet.core.records.cache.fill``, which writes only if the
      generation is still the one read before the record, so a read that
      raced a write never restores the old row. A filled copy expires after
      ``records.cache.FILL_TTL_BACKSTOP_SECONDS`` (or the credential's own expiry, if
      sooner).
    - Writes take no lock. Concurrent writers of one row serialize in
      Postgres (the last commit wins; ``if_absent`` has one winner), and
      every write invalidates after its record write, so any copy filled
      before the last invalidation is deleted by it and any fill after it
      read the final row.
    - The invalidation is retried; if every attempt fails the write is in
      the record but reported as failed (logged as ``record_invalidation_failed``), so
      the caller retries, and the stale Valkey copy ends at its backstop.
    - ``retrieve_credential`` answers ``success=False`` for a row that is
      absent, denied or expired. A row that is there but does not decrypt
      raises ``RecordUnreadable`` (logged ``stored_record_unreadable``), so
      no caller reads it as absent and writes a new value over it. A read
      that cannot reach Valkey or the record raises ``VaultUnavailable``
      (logged ``vault_read_unavailable``), never ``success=False``;
      ``list_credentials`` raises it too, never ``[]``, and leaves out (at
      warning) only a row whose metadata does not validate.
    - ``store_credential(..., if_absent=True)`` stores only when the record
      has no row (tenant KEKs are minted this way).
    - A caller with a tenant reads, updates and deletes only that tenant's
      rows; platform-shared credential ids (``PLATFORM_VAULT_CREDENTIAL_IDS``)
      live in ``motet`` for every caller. A caller without a tenant reads
      ``platform:…`` ids from ``motet`` only; for other ids it follows the
      locator (``motet:vault:locate:{id}``, filled from the record's most
      recently written tenant row) to that tenant, then ``motet``; a locator
      whose tenant holds no copy is a miss there, read from the record. Hash
      ``tenant_id`` of ``None`` is not a tenant; those writes use ``motet``.
    - The service stores what its in-process caller asks. Tenant writers
      reach it through the vault API and ``motet.vault``, which refuse
      platform-only and tenant KEK ids to them.
    - A row in a bundle's space (``bundle:…``, ``motet_sdk.bundle_credentials``)
      is placed by its id (``bundle_row_placement``): a tenant-scope value
      has ``tenant`` scope and no owner, a user-scope value is owned by the
      principal its id names, and only that principal stores it.
    - A tenant KEK row (``encryption:tenant:{tid}`` and its kept versions ``:v{n}``) is
      read from the record alone when its tenant's Valkey answers that it
      sleeps (``ASLEEP``), has no seat record, or is not in the map (a main
      host rebuilt from its backups): the row is not filled into Valkey and
      nothing wakes. A tenant Valkey's own start is the one
      start that needs its tenant's KEK while that Valkey sleeps (the shelf
      key its bucket copy is sealed under). The record is never older than
      the copy: every write goes to the record first and a fill copies only
      what the record held. Every other row of a sleeping tenant is read
      through its Valkey, which that tenant's work wakes; a read that
      cannot wake it raises ``VaultUnavailable``.
    - List asks the record which rows exist and reads each through Valkey.
    - The service counts no reads. A bundle's credential reads are audit
      rows (``audit.events.record_credential_read``); the vault API writes
      one for each read, store and delete through ``/credentials``.
    - Portal-aware Redis: operations go through the
      ``get_portal_redis_client`` facade (async client awaited on a command
      portal, sync client off it); record calls leave the loop free
      (``run_blocking_io`` or the portal HTTP client).
"""


import json
import os
import time
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional
from pydantic import BaseModel, Field, ValidationError
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
import base64
import hashlib
import hmac
import structlog

from ..distributed.redis_manager import (
    get_portal_redis_client,
    get_sync_redis_client,
    decode_hash_fields, encode_hash_fields,
)
from ..distributed.tenant_keys import (
    is_tenant_kek_credential,
    is_usable_tenant_id,
    product_key,
    tenant_key,
)
from ..config import Config, own_config
from .vault_record import (
    PLATFORM_HOME,
    VAULT_CHANGED_EVENT,
    VaultRecord,
    VaultRow,
    fixed_home,
    get_vault_record,
    is_live,
    parse_expires_at,
    write_home,
)
from motet.core.security.record_errors import RecordUnreadable, VaultUnavailable, unreadable_record
from motet.core.utils.env import env_flag
from motet.core.utils.redis_decode import redis_text
from motet.core.records import cache
from motet_sdk.bundle_credentials import is_bundle_credential, parse_bundle_credential
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)

# How long a vault locator (``motet:vault:locate:{id}``) lives: a stale one lapses within it.
LOCATOR_TTL_SECONDS = 300
#: ``row_source`` of a tenant KEK row read from the record because its tenant's Valkey sleeps.
RECORD_ASLEEP_SOURCE = "record_asleep"


class CredentialType(str, Enum):
    """Types of credentials supported by the vault."""
    API_KEY = "api_key"
    BEARER_TOKEN = "bearer_token"
    OAUTH_TOKEN = "oauth_token"
    DATABASE_PASSWORD = "database_password"
    SSH_KEY = "ssh_key"
    CERTIFICATE = "certificate"
    SERVICE_ACCOUNT_KEY = "service_account_key"
    CUSTOM = "custom"


class CredentialScope(str, Enum):
    """Scopes for credential access control."""
    GLOBAL = "global"           # Organization-wide
    PROJECT = "project"       # Project-specific
    TENANT = "tenant"           # Tenant-specific
    PRINCIPAL = "principal"     # Principal-specific


def bundle_row_placement(
    credential_id: str, tenant_id: Optional[str], principal_id: str,
) -> Optional[tuple]:
    """(scope, owner) a row in a bundle's space is stored with, or None when this write may not store it.

    A tenant-scope value (``bundle:{b}:{name}``) belongs to the bundle, not
    to whoever stored it: ``tenant`` scope and no owner, so any command of
    the bundle in that tenant, and the bundle's secrets API, reads, replaces
    and deletes it. A user-scope value (``bundle:{b}:user:{p}:{name}``) is
    ``principal`` scope, owned by ``p``, and only ``p`` stores it. A bundle
    row always lives in a tenant's home.
    """
    ref = parse_bundle_credential(credential_id)
    if ref is None or not is_usable_tenant_id(tenant_id):
        return None
    if ref.principal_id:
        if (principal_id or "") != ref.principal_id:
            return None
        return CredentialScope.PRINCIPAL, ref.principal_id
    return CredentialScope.TENANT, ""


class CredentialMetadata(BaseModel):
    """Metadata for stored credentials."""
    credential_id: str
    credential_type: CredentialType
    scope: CredentialScope
    principal_id: str
    tenant_id: Optional[str] = None
    project_id: Optional[str] = None
    created_at: datetime = Field(default_factory=datetime.utcnow)
    created_by: str = ""
    expires_at: Optional[datetime] = None
    tags: List[str] = Field(default_factory=list)
    description: str = ""


class CredentialAccessRequest(BaseModel):
    """Request for credential access."""
    principal_id: str
    tenant_id: Optional[str] = None
    project_id: Optional[str] = None
    credential_key: str = ""
    required_scopes: List[CredentialScope] = Field(default_factory=list)


class CredentialAccessResponse(BaseModel):
    """Response from credential access request."""
    success: bool
    credential_data: Optional[Dict[str, Any]] = None
    error_message: Optional[str] = None
    access_granted_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    timings_ms: Dict[str, float] = Field(
        default_factory=dict,
        description="Where the read spent its time: find (Valkey, and the record on a miss), record, decrypt",
    )
    row_source: Optional[str] = Field(default=None, description="valkey when the copy served the row, record when it was filled")


#: The metadata fields a read decides on, sealed with the row (``row_binding``).
BOUND_FIELDS = ("credential_type", "scope", "principal_id", "tenant_id", "project_id", "expires_at", "created_by")

SEAL_FORMAT = "mv1"
_NONCE_BYTES = 12


def row_binding(home: str, credential_id: str, fields: Mapping[str, str]) -> str:
    """What a vault row's ciphertext is bound to: where the row lives and the fields a read decides on.

    ``fields`` are the metadata's string fields as the record and Valkey
    hold them, not decoded ones: a decoded number or boolean has lost how it
    was written. A field that is missing is not one that says ``None``.
    """
    return json.dumps(["vault.row", home, credential_id, [[name, fields.get(name)] for name in BOUND_FIELDS]],
                      separators=(",", ":"))


def sealing_key_id(encrypted_data: str) -> str:
    """The id of the key a sealed text names (``VaultEncryption.key_id``); "" when it is not a sealed text."""
    parts = encrypted_data.split(".")
    return parts[1] if len(parts) == 3 and parts[0] == SEAL_FORMAT else ""


class StoredRow(NamedTuple):
    """One vault row as read: its decoded metadata, its ciphertext and what that ciphertext is bound to."""

    metadata: Dict[str, Any]
    encrypted_data: str
    binding: str

    @classmethod
    def of(cls, home: str, credential_id: str, fields: Mapping[Any, Any], encrypted_data: str) -> "StoredRow":
        text = {redis_text(k): redis_text(v) for k, v in fields.items()}
        return cls(decode_hash_fields(text), encrypted_data, row_binding(home, credential_id, text))


class VaultEncryption:
    """Seals small JSON documents with AES-256-GCM under a key derived from a master key.

    Every sealed text is bound to the ``binding`` it was made with and opens
    only with the same one. Its header (format and key id) is authenticated
    with it.
    """

    def __init__(self, master_key: Optional[str] = None):
        self.master_key = master_key or self._get_master_key()
        key = self._derive_key()
        self._aead = AESGCM(key)
        #: Names the derived key in every sealed text; tells nothing about it.
        self.key_id = hmac.new(key, b"motet:vault:key-id", hashlib.sha256).hexdigest()[:8]

    def _get_master_key(self) -> str:
        """Get master encryption key from environment or generate one."""
        key = os.getenv('MOTET_VAULT_MASTER_KEY')
        if not key:
            allow_ephemeral = env_flag("MOTET_ALLOW_EPHEMERAL_MASTER_KEY")
            test_mode = env_flag("MOTET_TEST_MODE")
            if not allow_ephemeral and not test_mode:
                logger.error("Missing MOTET_VAULT_MASTER_KEY (refusing to auto-generate)")
                raise RuntimeError(
                    "MOTET_VAULT_MASTER_KEY is required. Set MOTET_ALLOW_EPHEMERAL_MASTER_KEY=true "
                    "to allow auto-generation in non-production environments."
                )
            # Generate a new key for non-production/test environments only
            key = base64.urlsafe_b64encode(os.urandom(32)).decode()
            logger.warning(
                "Generated new vault master key - set MOTET_VAULT_MASTER_KEY for production",
                allow_ephemeral=allow_ephemeral,
                test_mode=test_mode,
            )
        return key

    def _derive_key(self) -> bytes:
        """The 32-byte AES key for the master key (PBKDF2-HMAC-SHA256, ``MOTET_VAULT_SALT`` or the built-in salt)."""
        salt_hex = os.getenv("MOTET_VAULT_SALT")
        try:
            salt = bytes.fromhex(salt_hex) if salt_hex else b"imf_vault_salt"
        except ValueError as e:
            logger.error("MOTET_VAULT_SALT is not hexadecimal")
            raise RuntimeError(
                "MOTET_VAULT_SALT must be hexadecimal (`openssl rand -hex 16`). Unset it to use the built-in salt."
            ) from e
        return PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=100000).derive(
            self.master_key.encode())

    @staticmethod
    def _aad(header: str, binding: str) -> bytes:
        return f"{header}\x00{binding}".encode("utf-8")

    def encrypt_credential(self, data: Dict[str, Any], binding: str) -> str:
        """``data`` sealed so that it opens only with the same ``binding``."""
        if not binding:
            raise ValueError("a sealed credential needs a binding")
        try:
            header = f"{SEAL_FORMAT}.{self.key_id}"
            nonce = os.urandom(_NONCE_BYTES)
            sealed = self._aead.encrypt(nonce, json.dumps(data).encode("utf-8"), self._aad(header, binding))
            return f"{header}.{base64.urlsafe_b64encode(nonce + sealed).decode('ascii')}"
        except Exception as e:
            logger.error("Failed to encrypt credential", error=str(e))
            raise RuntimeError(f"Credential encryption failed: {e}") from e

    def decrypt_credential(self, encrypted_data: str, binding: str) -> Dict[str, Any]:
        """The document ``encrypt_credential`` sealed with ``binding``; ``RuntimeError`` when it does not open."""
        try:
            parts = encrypted_data.split(".")
            if len(parts) != 3 or parts[0] != SEAL_FORMAT:
                raise ValueError(f"not a sealed credential in format {SEAL_FORMAT}")
            if parts[1] != self.key_id:
                raise ValueError(f"sealed under another key ({parts[1][:16]}; this process holds {self.key_id})")
            raw = base64.b64decode(parts[2].encode("ascii"), altchars=b"-_", validate=True)
            try:
                plain = self._aead.decrypt(raw[:_NONCE_BYTES], raw[_NONCE_BYTES:],
                                           self._aad(f"{parts[0]}.{parts[1]}", binding))
            except InvalidTag as exc:
                raise ValueError("altered, or sealed for another row, owner or scope") from exc
            return json.loads(plain.decode("utf-8"))
        except Exception as e:
            logger.error("Failed to decrypt credential", error=str(e))
            raise RuntimeError(f"Credential decryption failed: {e}") from e


class DistributedVaultService:
    """
    Distributed vault service for secure credential management.

    Postgres (``vault.credentials``, through ``vault_record``) is the record;
    Valkey holds a read-through copy of each row. Writes go to the record
    first, then drop the Valkey copy and announce the change; reads try
    Valkey and fill it from the record on a miss.
    """

    def __init__(self, config: Optional[Config] = None, record: Optional[VaultRecord] = None):
        self.config = config or own_config()
        self.sync_redis_client = get_sync_redis_client("vault_service")
        # Portal-aware facade pinned to the local sync client: awaits the async
        # client on a command portal, delegates to sync_redis_client off it.
        self.redis = get_portal_redis_client(
            "vault_service", sync_client=self.sync_redis_client
        )
        self.encryption = VaultEncryption()
        self._record = record

        # Tenant-scoped logical prefixes (stored ``{tid}:vault:…``).
        # Platform rows use ``motet:vault:…`` (``vault_record.write_home``).
        self.credential_prefix = "vault:credential"
        self.metadata_prefix = "vault:metadata"
        self.generation_prefix = "vault:gen"

    @property
    def record(self) -> VaultRecord:
        """The record this service writes and fills from (the process's, unless one was given)."""
        return self._record if self._record is not None else get_vault_record()

    def _make_credential_logical(self, credential_id: str) -> str:
        return f"{self.credential_prefix}:{credential_id}"

    def _make_metadata_logical(self, credential_id: str) -> str:
        return f"{self.metadata_prefix}:{credential_id}"

    def _home_for(self, credential_id: str, tenant_id: Optional[str]) -> str:
        """The home a write lands in (``vault_record.write_home``)."""
        return write_home(credential_id, tenant_id)

    def _home_key(self, home: str, logical: str) -> str:
        """The Valkey key of ``logical`` in ``home``."""
        if home == PLATFORM_HOME:
            return product_key(logical)
        return tenant_key(home, logical)

    def _row_keys(self, home: str, credential_id: str) -> Dict[str, str]:
        return {
            "generation": self._home_key(home, f"{self.generation_prefix}:{credential_id}"),
            "credential": self._home_key(home, self._make_credential_logical(credential_id)),
            "metadata": self._home_key(home, self._make_metadata_logical(credential_id)),
        }

    def _locate_key(self, credential_id: str) -> str:
        return product_key(f"vault:locate:{credential_id}")

    def _locator_tenant(self, credential_id: str) -> Optional[str]:
        """The tenant whose row a tenantless caller reads for ``credential_id``.

        Valkey's ``motet:vault:locate:{id}`` first; on a miss the record's most
        recently written tenant row, cached for five minutes (every write and
        delete of the id drops it).
        """
        raw = self.redis.get(self._locate_key(credential_id))
        text = redis_text(raw).strip()
        if text and text not in ("None", "null"):
            return text
        located = self.record.locate(credential_id)
        if is_usable_tenant_id(located):
            try:
                self.redis.set(self._locate_key(credential_id), str(located), ex=LOCATOR_TTL_SECONDS)
            except Exception as exc:
                logger.warning("vault_locator_cache_failed", credential_id=credential_id, error=str(exc))
            return str(located)
        return None

    def _candidate_homes(self, credential_id: str, tenant_id: Optional[str] = None) -> List[str]:
        """The homes a caller may read ``credential_id`` from, in order.

        The fixed home when there is one (``vault_record.fixed_home``: the
        platform's for platform-shared and ``platform:…`` ids, the caller's
        tenant otherwise). A caller without a tenant reading any other id
        follows the credential-id locator to the row's tenant, then ``motet``:
        never another tenant's row for a caller that has a tenant.
        """
        home = fixed_home(credential_id, tenant_id)
        if home is not None:
            return [home]
        located = self._locator_tenant(credential_id)
        if is_usable_tenant_id(located):
            return [str(located).strip(), PLATFORM_HOME]
        return [PLATFORM_HOME]

    def _read_row(self, home: str, credential_id: str,
                  stats: Optional[Dict[str, Any]] = None) -> Optional[StoredRow]:
        """One row: Valkey first, filled from the record on a miss.

        ``stats`` (optional) gets ``source`` and the record read's ``record_ms``.
        """
        keys = self._row_keys(home, credential_id)
        try:
            pipe = self.redis.pipeline()
            pipe.hgetall(keys["metadata"])
            pipe.hgetall(keys["credential"])
            pipe.get(keys["generation"])
            metadata_raw, credential_raw, generation = pipe.execute()
        except Exception as exc:
            if not self._kek_past_sleeping_valkey(home, credential_id, exc):
                raise
            return self._read_record_only(home, credential_id, stats)
        encrypted = (credential_raw or {}).get("encrypted_data") or (credential_raw or {}).get(b"encrypted_data")
        # A copy under a key this process does not hold was made before the master key was replaced: a miss.
        if metadata_raw and encrypted and sealing_key_id(redis_text(encrypted)) in ("", self.encryption.key_id):
            if stats is not None:
                stats["source"] = "valkey"
            return StoredRow.of(home, credential_id, metadata_raw, redis_text(encrypted))
        started = time.perf_counter()
        row = self.record.get(home, credential_id)
        if stats is not None:
            stats["record_ms"] = stats.get("record_ms", 0.0) + (time.perf_counter() - started) * 1000
            stats["source"] = "record"
        if row is None:
            if metadata_raw or credential_raw:
                # A half row is a stale cache entry: the record has none.
                self.redis.delete(keys["metadata"], keys["credential"])
            return None
        self._fill_row(row, generation)
        return StoredRow.of(home, credential_id, row.metadata, row.encrypted_data)

    @staticmethod
    def _kek_past_sleeping_valkey(home: str, credential_id: str, exc: BaseException) -> bool:
        """Whether a failed Valkey read of this row is a tenant KEK's, refused because its tenant's Valkey sleeps or is down.

        Down is a Valkey with no seat record, or one the map does not name
        (a main host rebuilt from its backups starts with an empty map): the
        start that brings it back opens its volume with a key wrapped under
        this KEK, so the KEK cannot wait for the Valkey.
        """
        if home == PLATFORM_HOME or not is_tenant_kek_credential(credential_id):
            return False
        from motet.core.distributed.plane_router import TenantValkeyUnmapped
        from motet.core.distributed.tenant_valkey_sleep import is_asleep_error
        from motet.core.distributed.tenant_valkeys import TenantValkeyNotRecorded

        return is_asleep_error(exc) or isinstance(exc, (TenantValkeyNotRecorded, TenantValkeyUnmapped))

    def _read_record_only(self, home: str, credential_id: str,
                          stats: Optional[Dict[str, Any]] = None) -> Optional[StoredRow]:
        """One row from the record alone: a tenant KEK row while its tenant's Valkey sleeps or is down.

        Nothing is written to Valkey (a write would not reach it); ``stats["source"]`` is ``record_asleep``.
        """
        started = time.perf_counter()
        row = self.record.get(home, credential_id)
        if stats is not None:
            stats["record_ms"] = stats.get("record_ms", 0.0) + (time.perf_counter() - started) * 1000
            stats["source"] = RECORD_ASLEEP_SOURCE
        logger.info("vault_kek_read_from_record", home=home, credential_id=credential_id, found=row is not None,
                    reason="tenant_valkey_asleep_or_down")
        if row is None:
            return None
        return StoredRow.of(home, credential_id, row.metadata, row.encrypted_data)

    def _fill_row(self, row: VaultRow, generation: Any) -> None:
        """Copy a record row into Valkey unless a writer touched it since ``generation`` was read."""
        if not row.metadata:
            return
        keys = self._row_keys(row.home, row.credential_id)
        ttl = None
        if row.expires_at is not None:
            ttl = int((row.expires_at - datetime.now(timezone.utc)).total_seconds())
        cache.fill(
            self.redis, keys["generation"], generation,
            [cache.CacheTarget(keys["credential"], {"encrypted_data": row.encrypted_data}),
             cache.CacheTarget(keys["metadata"], dict(row.metadata))],
            ttl=ttl, label="vault",
        )

    def _find_row(
        self, credential_id: str, tenant_id: Optional[str], stats: Optional[Dict[str, Any]] = None,
    ) -> Optional[tuple[str, StoredRow]]:
        """(home, row) of the row a caller resolves, or None."""
        for home in self._candidate_homes(credential_id, tenant_id):
            found = self._read_row(home, credential_id, stats)
            if found is not None:
                return home, found
        return None

    def _invalidate_row_retrying(self, home: str, credential_id: str) -> bool:
        """Drop the Valkey copy of a row a writer just changed in the record (generation first), with retries.

        False when Valkey refused every attempt.
        """
        keys = self._row_keys(home, credential_id)
        invalidated = cache.invalidate_retrying(
            self.redis, keys["generation"], [keys["metadata"], keys["credential"]],
            label="vault", what=f"{home}/{credential_id}",
        )
        if invalidated:
            self._drop_locator(credential_id)
        return invalidated

    def _drop_locator(self, credential_id: str) -> None:
        """Delete the id's locator after its copy, retried once: a stale one only sends a tenantless read to a miss there.

        One that cannot be deleted still lapses with its TTL (``LOCATOR_TTL_SECONDS``).
        """
        for attempt in (1, 2):
            try:
                self.redis.delete(self._locate_key(credential_id))
                return
            except Exception as exc:
                logger.warning("vault_locator_drop_failed", credential_id=credential_id, attempt=attempt,
                               error=str(exc), error_type=type(exc).__name__)

    def _announce_change(self, home: str, credential_id: str, action: str) -> None:
        """Tell every process to drop its in-process copy (``vault.credential_changed``).

        Published on the row's tenant channel (``motet:events:channel`` for a
        platform row); each process's ``VaultCacheObserver`` evicts on it. A
        tenant KEK row is announced on ``motet:events:channel`` as well: the
        platform workers seal every tenant's commands and cache every
        tenant's KEK, but they hear only that channel.
        """
        try:
            from ..distributed.tenant_keys import TENANT_KEK_CREDENTIAL_PREFIX, event_bus_channel
            from ..workers.events import global_bus
            from ..workers.observers import EventPriority

            tenants = [None if home == PLATFORM_HOME else home]
            if tenants[0] is not None and credential_id.startswith(TENANT_KEK_CREDENTIAL_PREFIX):
                tenants.append(None)
            # Once per channel: the shared MCP discovery identity's channel is the platform's.
            channels: Dict[str, Optional[str]] = {}
            for tenant_id in tenants:
                channels.setdefault(event_bus_channel(tenant_id), tenant_id)
            for tenant_id in channels.values():
                global_bus.publish({
                    "kind": VAULT_CHANGED_EVENT,
                    "source": "vault_service",
                    "priority": EventPriority.HIGH.value,
                    "data": {
                        "credential_id": credential_id,
                        "tenant_id": tenant_id,
                        "action": action,
                    },
                })
        except Exception as exc:
            logger.error("vault_change_event_failed", credential_id=credential_id, home=home,
                         action=action, error=str(exc), exc_info=True)

    def credential_exists(self, credential_id: str, tenant_id: Optional[str] = None) -> bool:
        """True when the record holds a row for ``credential_id`` where a write by ``tenant_id`` would land."""
        return self.record.exists(self._home_for(credential_id, tenant_id), credential_id)

    def readable_row(self, request: CredentialAccessRequest) -> Optional[Dict[str, str]]:
        """Where the row ``retrieve_credential`` would return to this caller lives, or None when it would return none.

        ``{"home", "scope"}`` of a row that is found, that the caller's scope
        check passes and that has not expired. Only the row's metadata is
        read: nothing is decrypted. Raises what a
        vault that cannot be read raises.
        """
        found = self._find_row(request.credential_key, request.tenant_id)
        if found is None:
            return None
        home, row = found
        metadata = row.metadata
        if not self._check_authorization(request, metadata):
            return None
        expiry = parse_expires_at(metadata.get("expires_at"))
        if expiry is not None and not is_live(expiry):
            return None
        return {"home": home, "scope": str(metadata.get("scope") or CredentialScope.PRINCIPAL.value)}

    def tenant_credential_ids(self, tenant_id: str, prefix: str = "") -> List[str]:
        """The ids of ``tenant_id``'s own rows (its home only) that start with ``prefix``, sorted."""
        if not is_usable_tenant_id(tenant_id):
            return []
        home = normalize_tenant_id(tenant_id)
        return sorted(cid for row_home, cid in self.record.list_ids([home])
                      if row_home == home and cid.startswith(prefix))

    def read_tenant_row(self, tenant_id: str, credential_id: str) -> Optional[tuple]:
        """(metadata, decrypted data) of ``tenant_id``'s own row, or None; no scope check.

        For the platform's views of a tenant's rows (a bundle's secret
        status); callers decide who may see what and never return the data.
        """
        if not is_usable_tenant_id(tenant_id):
            return None
        return self._read_decrypted(normalize_tenant_id(tenant_id), credential_id)

    def read_platform_row(self, credential_id: str) -> Optional[tuple]:
        """(metadata, decrypted data) of the platform's own row (a ``platform:`` id), or None; no scope check.

        For the platform's in-process reads of its private rows (a tenant
        Valkey's password); never a seat's, never returned to a caller.
        """
        return self._read_decrypted(PLATFORM_HOME, credential_id)

    def _read_decrypted(self, home: str, credential_id: str) -> Optional[tuple]:
        found = self._read_row(home, credential_id)
        if found is None:
            return None
        data = self.encryption.decrypt_credential(found.encrypted_data, found.binding) if found.encrypted_data else None
        return self._clean_metadata_for_parsing(dict(found.metadata)), data

    def store_credential(
        self,
        credential_id: str,
        credential_data: Dict[str, Any],
        credential_type: CredentialType,
        scope: CredentialScope,
        principal_id: str,
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None,
        expires_at: Optional[datetime] = None,
        tags: Optional[List[str]] = None,
        description: str = "",
        if_absent: bool = False,
    ) -> bool:
        """
        Store a credential in the vault.

        Args:
            credential_id: Unique identifier for the credential
            credential_data: The actual credential data to store
            credential_type: Type of credential
            scope: Access scope for the credential
            principal_id: ID of the principal storing the credential
            tenant_id: Optional tenant ID for tenant-scoped credentials
            project_id: Optional project ID for project-scoped credentials
            expires_at: Optional expiration time
            tags: Optional tags for categorization
            description: Optional description
            if_absent: Store only when the record has no row for this id
                (False, nothing written, when it has one)

        Returns:
            True if credential was stored successfully
        """
        try:
            owner = principal_id
            if is_bundle_credential(credential_id):
                placed = bundle_row_placement(credential_id, tenant_id, principal_id)
                if placed is None:
                    logger.warning("vault_bundle_row_store_refused", credential_id=credential_id,
                                   tenant_id=tenant_id, principal_id=principal_id)
                    return False
                scope, owner = placed
            # Create metadata
            metadata = CredentialMetadata(
                credential_id=credential_id,
                credential_type=credential_type,
                scope=scope,
                principal_id=owner,
                tenant_id=tenant_id,
                project_id=project_id,
                created_by=principal_id,
                expires_at=expires_at,
                tags=tags or [],
                description=description
            )

            metadata_dict = metadata.__dict__.copy()
            metadata_dict["scope"] = metadata.scope.value
            metadata_dict["credential_type"] = metadata.credential_type.value
            if metadata_dict.get("expires_at") is not None and hasattr(metadata_dict["expires_at"], "isoformat"):
                metadata_dict["expires_at"] = metadata_dict["expires_at"].isoformat()
            home = self._home_for(credential_id, tenant_id)
            fields = encode_hash_fields(metadata_dict)
            row = VaultRow(
                home=home,
                credential_id=credential_id,
                encrypted_data=self.encryption.encrypt_credential(
                    credential_data, row_binding(home, credential_id, fields)),
                metadata=fields,
                expires_at=parse_expires_at(expires_at),
            )

            # The record first (one atomic statement), then the Valkey copy goes.
            if not self.record.put(row, if_absent=if_absent):
                logger.info("vault_store_skipped_existing_row", credential_id=credential_id, home=home)
                return False
            invalidated = self._invalidate_row_retrying(home, credential_id)

            self._announce_change(home, credential_id, "stored")
            if not invalidated:
                return False
            logger.info("Credential stored successfully",
                       credential_id=credential_id,
                       home=home,
                       credential_type=credential_type.value if hasattr(credential_type, 'value') else credential_type,
                       scope=scope.value if hasattr(scope, 'value') else scope,
                       principal_id=principal_id)
            return True

        except Exception as e:
            logger.error("Failed to store credential",
                        credential_id=credential_id,
                        error=str(e),
                        exc_info=True)
            return False

    def retrieve_credential(
        self,
        request: CredentialAccessRequest
    ) -> CredentialAccessResponse:
        """
        Retrieve a credential from the vault.

        Args:
            request: Credential access request with principal and scope information

        Returns:
            CredentialAccessResponse with credential data, or ``success=False``
            for a row that is absent, denied or expired

        Raises:
            RecordUnreadable: the row is there and does not decrypt
            VaultUnavailable: Valkey or the record could not be read
        """
        stats: Dict[str, Any] = {}
        timings: Dict[str, float] = {}
        try:
            started = time.perf_counter()
            found = self._find_row(request.credential_key, request.tenant_id, stats)
            timings["find"] = (time.perf_counter() - started) * 1000
            if "record_ms" in stats:
                timings["record"] = stats["record_ms"]
            if found is None:
                return CredentialAccessResponse(
                    success=False,
                    error_message=f"Credential not found: {request.credential_key}",
                    timings_ms=timings,
                )
            home, row = found
            metadata_data = row.metadata

            # Check authorization
            if not self._check_authorization(request, metadata_data):
                return CredentialAccessResponse(
                    success=False,
                    error_message="Access denied: insufficient permissions"
                )

            # Check expiration (naive UTC on the response, as callers compare it)
            expiry = parse_expires_at(metadata_data.get("expires_at"))
            expires_at = expiry.astimezone(timezone.utc).replace(tzinfo=None) if expiry else None
            if expiry is not None and not is_live(expiry):
                return CredentialAccessResponse(
                    success=False,
                    error_message="Credential has expired"
                )
            
            if not row.encrypted_data:
                return CredentialAccessResponse(
                    success=False,
                    error_message="Invalid credential format"
                )

            started = time.perf_counter()
            try:
                decrypted_data = self.encryption.decrypt_credential(row.encrypted_data, row.binding)
            except RuntimeError as exc:
                # The row is there and does not open: never "not found", and
                # never a reason for a caller to write a new value over it.
                raise unreadable_record("vault", f"{home}/{request.credential_key}", request.tenant_id, exc) from exc
            timings["decrypt"] = (time.perf_counter() - started) * 1000

            logger.info("Credential retrieved successfully",
                       principal_id=request.principal_id,
                       credential_key=request.credential_key)

            return CredentialAccessResponse(
                success=True,
                credential_data=decrypted_data,
                access_granted_at=datetime.utcnow(),
                expires_at=expires_at,
                timings_ms=timings,
                row_source=stats.get("source"),
            )

        except RecordUnreadable:
            raise
        except Exception as e:
            # Valkey or the record unreachable: an outage, never "not found".
            logger.error("vault_read_unavailable",
                        principal_id=request.principal_id,
                        credential_key=request.credential_key,
                        tenant_id=request.tenant_id,
                        error=str(e),
                        error_type=type(e).__name__,
                        exc_info=True)
            raise VaultUnavailable(request.credential_key, request.tenant_id, f"{type(e).__name__}: {e}") from e
    
    def _clean_metadata_for_parsing(self, metadata_data: Dict[str, Any]) -> Dict[str, Any]:
        """Clean metadata data for Pydantic parsing."""
        cleaned = metadata_data.copy()
        
        # Handle string 'None' values
        if cleaned.get("expires_at") == "None":
            cleaned["expires_at"] = None
        
        # Parse datetime strings
        created_at = cleaned.get("created_at")
        if isinstance(created_at, str):
            try:
                cleaned["created_at"] = datetime.fromisoformat(created_at)
            except (ValueError, TypeError):
                cleaned["created_at"] = None
        
        expires_at = cleaned.get("expires_at")
        if isinstance(expires_at, str) and expires_at != "None":
            try:
                cleaned["expires_at"] = datetime.fromisoformat(expires_at)
            except (ValueError, TypeError):
                cleaned["expires_at"] = None
        
        # Parse tags from JSON string
        tags_raw = cleaned.get("tags")
        if isinstance(tags_raw, str):
            try:
                cleaned["tags"] = json.loads(tags_raw)
            except (json.JSONDecodeError, TypeError):
                cleaned["tags"] = []

        return cleaned

    def _check_authorization(
        self,
        request: CredentialAccessRequest,
        metadata: Dict[str, Any]
    ) -> bool:
        """Check if the principal is authorized to access the credential."""
        try:
            # Check scope-based authorization
            credential_scope = CredentialScope(metadata.get("scope", "principal"))
            
            # Global scope - accessible to all
            if credential_scope == CredentialScope.GLOBAL:
                return True
            
            # Principal scope - only accessible to the principal who created it
            if credential_scope == CredentialScope.PRINCIPAL:
                return metadata.get("principal_id") == request.principal_id
            
            # Tenant scope - accessible to principals in the same tenant
            if credential_scope == CredentialScope.TENANT:
                return (metadata.get("tenant_id") == request.tenant_id and
                        request.tenant_id is not None)
            
            # Project scope - accessible to principals in the same project of the
            # same tenant. A caller that carries a tenant must match the row's;
            # project ids repeat across tenants ("default"), so alone they are
            # not an authorization boundary.
            if credential_scope == CredentialScope.PROJECT:
                if is_usable_tenant_id(request.tenant_id) and (
                    metadata.get("tenant_id") != request.tenant_id
                ):
                    return False
                return (metadata.get("project_id") == request.project_id and
                        request.project_id is not None)
            
            return False
            
        except Exception as e:
            logger.error("Authorization check failed",
                        principal_id=request.principal_id,
                        error=str(e))
            return False

    def list_credentials(
        self,
        principal_id: str,
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None,
        credential_type: Optional[CredentialType] = None,
        include_all: bool = False
    ) -> List[CredentialMetadata]:
        """
        List credentials accessible to the principal.

        Which rows exist comes from the record: a known tenant's rows and the
        platform's, or every row for a caller without a tenant. Each row's
        metadata is read through Valkey.
        
        Args:
            principal_id: Principal ID for authorization checks
            tenant_id: Optional tenant ID filter
            project_id: Optional project ID filter
            credential_type: Optional credential type filter
            include_all: If True, bypass authorization checks and return all credentials
                        (useful for ops dashboard/admin views)
        
        Returns:
            List of credential metadata
        """
        try:
            homes: Optional[List[str]] = None
            if is_usable_tenant_id(tenant_id):
                homes = [normalize_tenant_id(tenant_id), PLATFORM_HOME]
            accessible_credentials = []
            for home, credential_id in self.record.list_ids(homes):
                found = self._read_row(home, credential_id)
                if found is None:
                    continue
                metadata_data = dict(found.metadata)
                
                # Skip authorization check if include_all is True
                if not include_all:
                    # Check if principal can access this credential
                    request = CredentialAccessRequest(
                        principal_id=principal_id,
                        tenant_id=tenant_id,
                        project_id=project_id,
                        credential_key=metadata_data.get("credential_id", "")
                    )
                    
                    if not self._check_authorization(request, metadata_data):
                        continue
                
                # Apply credential type filter if specified
                if credential_type is not None and metadata_data.get("credential_type") != credential_type.value:
                    continue
                
                # Clean up the metadata data for Pydantic parsing
                cleaned_data = self._clean_metadata_for_parsing(metadata_data)
                try:
                    accessible_credentials.append(CredentialMetadata(**cleaned_data))
                except ValidationError as exc:
                    # One row whose metadata does not validate is left out (logged), so it cannot hide the rest.
                    logger.warning("vault_list_row_metadata_invalid", home=home, credential_id=credential_id,
                                   errors=[e.get("msg") for e in exc.errors()])

            return accessible_credentials

        except RecordUnreadable:
            raise
        except Exception as e:
            # Valkey or the record unreachable: an outage, never "no credentials".
            logger.error("vault_list_unavailable",
                        principal_id=principal_id,
                        include_all=include_all,
                        error=str(e),
                        error_type=type(e).__name__,
                        exc_info=True)
            raise VaultUnavailable("(list)", tenant_id, f"{type(e).__name__}: {e}") from e
    
    def delete_credential(
        self,
        credential_id: str,
        principal_id: str,
        tenant_id: Optional[str] = None,
    ) -> bool:
        """Delete a credential: the record's row, then its Valkey copy, then every process's copy."""
        try:
            found = self._find_row(credential_id, tenant_id)
            if found is None:
                return False
            home, row = found
            metadata_data = row.metadata
            
            # Authorization check:
            # - Global credentials (empty stored principal_id) can be deleted by any authenticated user
            # - User-specific credentials can only be deleted by the creator
            stored_principal_id = metadata_data.get("principal_id", "")
            is_global_credential = stored_principal_id == "" or stored_principal_id is None
            is_owner = stored_principal_id == principal_id
            
            if not is_global_credential and not is_owner:
                logger.warning("Unauthorized credential deletion attempt",
                              credential_id=credential_id,
                              principal_id=principal_id,
                              stored_principal_id=stored_principal_id)
                return False
            
            self.record.delete(home, credential_id)
            invalidated = self._invalidate_row_retrying(home, credential_id)

            self._announce_change(home, credential_id, "deleted")
            if not invalidated:
                return False
            logger.info("Credential deleted successfully",
                       credential_id=credential_id,
                       home=home,
                       principal_id=principal_id)
            return True
                
        except Exception as e:
            logger.error("Failed to delete credential",
                        credential_id=credential_id,
                        principal_id=principal_id,
                        error=str(e),
                        exc_info=True)
            return False

    def forget_deleted_rows(self, home: str, credential_ids: Iterable[str]) -> int:
        """Rows of ``home`` were deleted from the record in bulk (a tenant delete): drop every copy of each.

        What ``delete_credential`` does after its record delete, per id: the
        Valkey copy (generation first), then ``vault.credential_changed`` so
        every process drops its in-process copy, a tenant's KEK included.
        Without it a deleted tenant's KEK stays cached in every API and
        platform process, and a tenant created again under the same id has
        its commands sealed with a key its seats cannot read. Returns how
        many Valkey copies could not be dropped (0 when all were).
        """
        refused = 0
        for credential_id in credential_ids:
            if not self._invalidate_row_retrying(home, credential_id):
                refused += 1
            self._announce_change(home, credential_id, "deleted")
        return refused


# Export main classes and functions
__all__ = [
    'DistributedVaultService',
    'CredentialType',
    'CredentialScope', 
    'CredentialMetadata',
    'CredentialAccessRequest',
    'CredentialAccessResponse',
    'VAULT_CHANGED_EVENT',
]

