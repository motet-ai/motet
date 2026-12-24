"""
Motet - Vault Record: the vault's rows in Postgres

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    The system of record for vault rows, tenant KEKs among them. A row is
    keyed by its home (a tenant id, or ``motet`` for the platform's rows:
    the first segment of its Valkey keys) and its credential id, and holds
    exactly what Valkey holds for it: the ciphertext of the
    ``vault:credential`` hash (AES-256-GCM, bound to the row's home, id and
    access fields) and the ``vault:metadata`` hash as its string fields. ``DistributedVaultService`` writes here first and reads Valkey
    first, filling Valkey from here on a miss.

    Two backends, chosen from the environment by ``get_vault_record``:

    - ``PostgresVaultRecord`` (``MOTET_VAULT_DATABASE_URL``): the API, the
      platform worker and vault-init, through the ``motet_vault_service``
      login (``motet_vault_rw``: rows of ``vault.credentials`` only).
    - ``ApiVaultRecord`` (``MOTET_VAULT_RECORD_URL``): a process that holds
      the vault master key but no database URL (Compose workers, the
      scheduler) asks the API's
      ``POST /api/v1/vault/record``. Each request is signed with a key
      derived from the master key (``sign_record_request``), so the call
      grants nothing the master key and the platform's Valkey login did not
      already grant. Rows travel as ciphertext.

    A process with neither has no vault: ``get_vault_record`` raises
    ``VaultRecordUnavailable``. Seats hold no master key and reach the vault
    through ``/api/v1/vault/resolve``; they never use this module.

Dependencies:
    - motet.core.records.postgres: the Postgres connection pool
    - motet.core.tools.portal_http: the API record call, portal-aware
    - motet.core.security.platform_seal: the master-key-derived signing key

Usage:
    from motet.core.security.vault_record import VaultRow, get_vault_record
    record = get_vault_record()
    record.put(VaultRow(home="acme", credential_id="zoom_oauth",
                        encrypted_data=ciphertext, metadata=fields, expires_at=None))
    row = record.get("acme", "zoom_oauth")

Notes:
    - ``get`` and ``locate`` and ``list_ids`` see live rows only (no
      ``expires_at``, or one in the future); ``exists`` sees any row, so a
      KEK row past its expiry still blocks minting a second KEK.
    - ``delete_home`` removes every row of one home (a deleted tenant's,
      its KEK among them); the platform's home is refused.
    - ``put(..., if_absent=True)`` inserts only when no row exists (the
      tenant KEK is minted this way, so two processes cannot both mint one).
    - ``fixed_home`` / ``write_home`` are the one statement of which home a
      credential lives in (the vault service and the vault client's caching
      rule both use them).
    - ``ApiVaultRecord`` keeps retrying a call the API does not answer for
      30 s (a Compose restart starts the API last), then fails fast for 30 s.
    - The process's record is snapshot-unsafe state (a pool of sockets):
      ``snapshot_state`` drops it, and the next use builds it again.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import structlog

from motet.core.records.postgres import PostgresPool, RecordError, jsonb, string_fields
from motet.core.records.slot import RecordSlot
from motet.core.distributed.tenant_keys import normalize_tenant_id

logger = structlog.get_logger(__name__)

PLATFORM_HOME = "motet"
TABLE = "vault.credentials"
# Published on the row's home channel after every vault store and delete.
VAULT_CHANGED_EVENT = "vault.credential_changed"
RECORD_AUTH_HEADER = "X-Motet-Vault-Record"
RECORD_AUTH_PURPOSE = "vault.record"
RECORD_AUTH_SKEW_SECONDS = 120


class VaultRecordUnavailable(RuntimeError):
    """This process has no vault record: neither a database URL nor a record URL."""


class VaultRecordError(RecordError):
    """The vault record could not be read or written."""


@dataclass(frozen=True)
class VaultRow:
    """One vault row as Valkey holds it: ciphertext and the metadata hash's string fields."""

    home: str
    credential_id: str
    encrypted_data: str
    metadata: Dict[str, str]
    expires_at: Optional[datetime] = None

    def to_wire(self) -> Dict[str, Any]:
        return {
            "home": self.home,
            "credential_id": self.credential_id,
            "encrypted_data": self.encrypted_data,
            "metadata": dict(self.metadata),
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
        }

    @classmethod
    def from_wire(cls, data: Dict[str, Any]) -> "VaultRow":
        return cls(
            home=str(data["home"]),
            credential_id=str(data["credential_id"]),
            encrypted_data=str(data["encrypted_data"]),
            metadata={str(k): str(v) for k, v in (data.get("metadata") or {}).items()},
            expires_at=parse_expires_at(data.get("expires_at")),
        )


def fixed_home(credential_id: str, tenant_id: Optional[str]) -> Optional[str]:
    """The one home a caller reads ``credential_id`` from, or None when the locator decides.

    Platform-shared credentials (``PLATFORM_VAULT_CREDENTIAL_IDS``) have one
    home, ``motet``, whatever the caller's tenant. A caller with a tenant reads
    only that tenant's row. A caller without one reads a ``platform:…`` id from
    ``motet`` only; for any other id the credential-id locator decides (None).
    """
    from motet.core.distributed.tenant_keys import (
        is_platform_private_credential,
        is_platform_shared_credential,
        is_usable_tenant_id,
    )

    if is_platform_shared_credential(credential_id):
        return PLATFORM_HOME
    if is_usable_tenant_id(tenant_id):
        return normalize_tenant_id(tenant_id)
    if is_platform_private_credential(credential_id):
        return PLATFORM_HOME
    return None


def write_home(credential_id: str, tenant_id: Optional[str]) -> str:
    """The home a write lands in: the fixed home, else ``motet`` (a tenantless platform write)."""
    return fixed_home(credential_id, tenant_id) or PLATFORM_HOME


def parse_expires_at(value: Any) -> Optional[datetime]:
    """An ``expires_at`` (datetime or ISO text, naive meaning UTC) as an aware datetime; None for none."""
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value).strip()
        if not text or text in ("None", "null"):
            return None
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def is_live(expires_at: Optional[datetime], now: Optional[datetime] = None) -> bool:
    return expires_at is None or expires_at > (now or datetime.now(timezone.utc))


class VaultRecord:
    """The operations ``DistributedVaultService`` needs from the record."""

    def get(self, home: str, credential_id: str) -> Optional[VaultRow]:
        raise NotImplementedError

    def put(self, row: VaultRow, *, if_absent: bool = False) -> bool:
        raise NotImplementedError

    def delete(self, home: str, credential_id: str) -> bool:
        raise NotImplementedError

    def delete_home(self, home: str) -> int:
        """Delete every row of ``home`` (a deleted tenant's, its KEK among them); the rows deleted."""
        raise NotImplementedError

    def list_ids(self, homes: Optional[Sequence[str]] = None) -> List[Tuple[str, str]]:
        raise NotImplementedError

    def locate(self, credential_id: str) -> Optional[str]:
        raise NotImplementedError

    def exists(self, home: str, credential_id: str) -> bool:
        raise NotImplementedError


# --- Postgres -------------------------------------------------------------

_GET_SQL = (
    f"SELECT home, credential_id, encrypted_data, metadata, expires_at FROM {TABLE} "
    "WHERE home = %s AND credential_id = %s AND (expires_at IS NULL OR expires_at > now())"
)
_UPSERT_SQL = (
    f"INSERT INTO {TABLE} (home, credential_id, encrypted_data, metadata, expires_at) "
    "VALUES (%s, %s, %s, %s, %s) "
    "ON CONFLICT (home, credential_id) DO UPDATE SET encrypted_data = EXCLUDED.encrypted_data, "
    "metadata = EXCLUDED.metadata, expires_at = EXCLUDED.expires_at, updated_at = now()"
)
_INSERT_SQL = (
    f"INSERT INTO {TABLE} (home, credential_id, encrypted_data, metadata, expires_at) "
    "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (home, credential_id) DO NOTHING"
)
_DELETE_SQL = f"DELETE FROM {TABLE} WHERE home = %s AND credential_id = %s"
_LIST_SQL = (
    f"SELECT home, credential_id FROM {TABLE} "
    "WHERE (expires_at IS NULL OR expires_at > now()) {where} ORDER BY home, credential_id"
)
_LOCATE_SQL = (
    f"SELECT home FROM {TABLE} WHERE credential_id = %s AND home <> %s "
    "AND (expires_at IS NULL OR expires_at > now()) ORDER BY updated_at DESC LIMIT 1"
)
_EXISTS_SQL = f"SELECT 1 FROM {TABLE} WHERE home = %s AND credential_id = %s"


def row_from_db(values: Sequence[Any]) -> VaultRow:
    """A ``(home, credential_id, encrypted_data, metadata, expires_at)`` row of the table."""
    home, credential_id, encrypted_data, metadata, expires_at = values
    return VaultRow(
        home=home,
        credential_id=credential_id,
        encrypted_data=encrypted_data,
        metadata=string_fields(metadata) or {},
        expires_at=parse_expires_at(expires_at),
    )


class PostgresVaultRecord(VaultRecord):
    """``vault.credentials`` through the ``motet_vault_service`` login."""

    def __init__(self, dsn: str) -> None:
        if not dsn:
            raise VaultRecordUnavailable("PostgresVaultRecord needs a database URL")
        self._pool = PostgresPool(dsn, name="vault")

    def get(self, home: str, credential_id: str) -> Optional[VaultRow]:
        def _fn(cur: Any) -> Optional[VaultRow]:
            cur.execute(_GET_SQL, (home, credential_id))
            found = cur.fetchone()
            return row_from_db(found) if found else None

        return self._pool.run("get", _fn)

    def put(self, row: VaultRow, *, if_absent: bool = False) -> bool:
        params = (row.home, row.credential_id, row.encrypted_data, jsonb(row.metadata), row.expires_at)

        def _fn(cur: Any) -> bool:
            cur.execute(_INSERT_SQL if if_absent else _UPSERT_SQL, params)
            return cur.rowcount == 1

        return bool(self._pool.run("put", _fn))

    def delete(self, home: str, credential_id: str) -> bool:
        def _fn(cur: Any) -> bool:
            cur.execute(_DELETE_SQL, (home, credential_id))
            return cur.rowcount > 0

        return bool(self._pool.run("delete", _fn))

    def delete_home(self, home: str) -> int:
        if not home or home == PLATFORM_HOME:
            raise ValueError(f"refusing to delete every vault row of home {home!r}")

        def _fn(cur: Any) -> int:
            cur.execute(f"DELETE FROM {TABLE} WHERE home = %s", (home,))
            return max(cur.rowcount, 0)

        return int(self._pool.run("delete_home", _fn))

    def list_ids(self, homes: Optional[Sequence[str]] = None) -> List[Tuple[str, str]]:
        def _fn(cur: Any) -> List[Tuple[str, str]]:
            if homes is None:
                cur.execute(_LIST_SQL.format(where=""))
            else:
                cur.execute(_LIST_SQL.format(where="AND home = ANY(%s)"), (list(homes),))
            return [(str(h), str(c)) for h, c in cur.fetchall()]

        return self._pool.run("list", _fn)

    def locate(self, credential_id: str) -> Optional[str]:
        def _fn(cur: Any) -> Optional[str]:
            cur.execute(_LOCATE_SQL, (credential_id, PLATFORM_HOME))
            found = cur.fetchone()
            return str(found[0]) if found else None

        return self._pool.run("locate", _fn)

    def exists(self, home: str, credential_id: str) -> bool:
        def _fn(cur: Any) -> bool:
            cur.execute(_EXISTS_SQL, (home, credential_id))
            return cur.fetchone() is not None

        return bool(self._pool.run("exists", _fn))


# --- The API, for master-key holders without a database URL ---------------


def _record_signing_key() -> bytes:
    from motet.core.security.platform_seal import purpose_key

    return purpose_key(RECORD_AUTH_PURPOSE)


def sign_record_request(body: bytes, *, now: Optional[float] = None) -> str:
    """The ``X-Motet-Vault-Record`` value for ``body``: ``{unix seconds}.{hex HMAC}``."""
    stamp = str(int(now if now is not None else time.time()))
    digest = hashlib.sha256(body).hexdigest()
    mac = hmac.new(_record_signing_key(), f"{stamp}\n{digest}".encode("ascii"), hashlib.sha256).hexdigest()
    return f"{stamp}.{mac}"


def verify_record_request(header: Optional[str], body: bytes, *, now: Optional[float] = None) -> bool:
    """True when ``header`` signs ``body`` with this process's master key, within the clock skew."""
    stamp, _, mac = (header or "").partition(".")
    if not stamp.isdigit() or not mac:
        return False
    current = now if now is not None else time.time()
    if abs(current - int(stamp)) > RECORD_AUTH_SKEW_SECONDS:
        return False
    digest = hashlib.sha256(body).hexdigest()
    try:
        expected = hmac.new(_record_signing_key(), f"{stamp}\n{digest}".encode("ascii"), hashlib.sha256).hexdigest()
    except Exception:
        return False
    return hmac.compare_digest(expected, mac)


class ApiVaultRecord(VaultRecord):
    """The record through the API's ``POST /api/v1/vault/record`` (master-key-signed)."""

    def __init__(self, url: str, *, timeout: float = 10.0, connect_budget: float = 30.0) -> None:
        if not url:
            raise VaultRecordUnavailable("ApiVaultRecord needs MOTET_VAULT_RECORD_URL")
        self._url = url
        self._timeout = timeout
        self._connect_budget = connect_budget
        self._down_until = 0.0

    def _post(self, op: str, body: bytes) -> Any:
        """One signed POST; while the API does not answer, retried for ``connect_budget`` seconds.

        At a Compose restart the API comes up after the processes that use
        it. Once a call has given up, later calls fail at once for the same
        budget, so an API that is really down costs one wait, not one per read.
        """
        from motet.core.tools.portal_http import portal_request
        from motet.core.workers.concurrency_primitives import worker_sleep

        deadline = time.monotonic() + (0.0 if time.monotonic() < self._down_until else self._connect_budget)
        delay = 0.5
        while True:
            try:
                return portal_request(
                    "POST",
                    self._url,
                    timeout=self._timeout,
                    headers={"Content-Type": "application/json", RECORD_AUTH_HEADER: sign_record_request(body)},
                    content=body,
                )
            except Exception as exc:
                if time.monotonic() + delay > deadline:
                    self._down_until = time.monotonic() + self._connect_budget
                    logger.error("vault_record_api_unreachable", op=op, url=self._url, error=str(exc))
                    raise VaultRecordError(f"vault record {op}: the API did not answer: {exc}") from exc
                logger.warning("vault_record_api_waiting", op=op, url=self._url, error=str(exc), retry_in=delay)
                worker_sleep(delay)
                delay = min(delay * 2, 5.0)

    def _call(self, op: str, **args: Any) -> Any:
        body = json.dumps({"op": op, **args}, separators=(",", ":"), sort_keys=True).encode("utf-8")
        response = self._post(op, body)
        if response.status_code != 200:
            logger.error("vault_record_api_refused", op=op, status=response.status_code,
                         detail=(response.text or "")[:200])
            raise VaultRecordError(f"vault record {op}: the API answered {response.status_code}")
        return json.loads(response.text or "{}").get("result")

    def get(self, home: str, credential_id: str) -> Optional[VaultRow]:
        found = self._call("get", home=home, credential_id=credential_id)
        return VaultRow.from_wire(found) if found else None

    def put(self, row: VaultRow, *, if_absent: bool = False) -> bool:
        return bool(self._call("put", row=row.to_wire(), if_absent=if_absent))

    def delete(self, home: str, credential_id: str) -> bool:
        return bool(self._call("delete", home=home, credential_id=credential_id))

    def list_ids(self, homes: Optional[Sequence[str]] = None) -> List[Tuple[str, str]]:
        found = self._call("list", homes=list(homes) if homes is not None else None)
        return [(str(h), str(c)) for h, c in (found or [])]

    def locate(self, credential_id: str) -> Optional[str]:
        found = self._call("locate", credential_id=credential_id)
        return str(found) if found else None

    def exists(self, home: str, credential_id: str) -> bool:
        return bool(self._call("exists", home=home, credential_id=credential_id))


def serve_record_request(record: VaultRecord, payload: Dict[str, Any]) -> Any:
    """Run one ``ApiVaultRecord`` request against ``record``; the JSON-ready result."""
    op = str(payload.get("op") or "")
    if op == "get":
        row = record.get(str(payload["home"]), str(payload["credential_id"]))
        return row.to_wire() if row else None
    if op == "put":
        return record.put(VaultRow.from_wire(payload["row"]), if_absent=bool(payload.get("if_absent")))
    if op == "delete":
        return record.delete(str(payload["home"]), str(payload["credential_id"]))
    if op == "list":
        homes = payload.get("homes")
        return [list(pair) for pair in record.list_ids([str(h) for h in homes] if homes is not None else None)]
    if op == "locate":
        return record.locate(str(payload["credential_id"]))
    if op == "exists":
        return record.exists(str(payload["home"]), str(payload["credential_id"]))
    raise ValueError(f"unknown vault record op: {op!r}")


# --- Which record this process uses ----------------------------------------

def record_from_env() -> VaultRecord:
    """The record this process's environment names; ``VaultRecordUnavailable`` when it names none."""
    dsn = (os.environ.get("MOTET_VAULT_DATABASE_URL") or "").strip()
    if dsn:
        return PostgresVaultRecord(dsn)
    url = (os.environ.get("MOTET_VAULT_RECORD_URL") or "").strip()
    if url:
        return ApiVaultRecord(url)
    raise VaultRecordUnavailable(
        "This process has no vault record: set MOTET_VAULT_DATABASE_URL on a platform service, "
        "or MOTET_VAULT_RECORD_URL (the API's /api/v1/vault/record) on a process holding the master key"
    )


record_slot: RecordSlot[VaultRecord] = RecordSlot(record_from_env)
get_vault_record = record_slot.get
set_vault_record = record_slot.set


def _close_record(record: VaultRecord) -> None:
    """Close the record's pooled connections before a snapshot; the next use reconnects."""
    if isinstance(record, PostgresVaultRecord):
        record._pool.close()


record_slot.register_snapshot_unsafe("vault_record", close=_close_record)


__all__ = [
    "ApiVaultRecord",
    "PLATFORM_HOME",
    "PostgresVaultRecord",
    "RECORD_AUTH_HEADER",
    "VAULT_CHANGED_EVENT",
    "TABLE",
    "VaultRecord",
    "VaultRecordError",
    "VaultRecordUnavailable",
    "VaultRow",
    "fixed_home",
    "get_vault_record",
    "is_live",
    "parse_expires_at",
    "record_from_env",
    "record_slot",
    "row_from_db",
    "serve_record_request",
    "set_vault_record",
    "sign_record_request",
    "verify_record_request",
    "write_home",
]
