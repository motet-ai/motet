"""
Motet - Unreadable stored records

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-23

Description:
    ``RecordUnreadable`` is what a store raises when a record exists but
    cannot be opened: its envelope does not decrypt (wrong key or AAD, a
    KEK that does not unwrap the DEK) or is malformed. A missing record is
    the store's own "absent" answer (``None``, ``KeyError``, 404); an
    unreadable one is never that. An outage (a KEK that could not be
    fetched, Valkey or Postgres down) is neither: it propagates as itself. ``unreadable_record`` logs the failure
    once, at error level, and returns the exception for the caller to
    raise.

    ``VaultUnavailable`` is the vault's outage: a credential read that could
    not reach the vault's store (Valkey, Postgres, the API a seat resolves
    through) after its retries. It is never "no credential", so no caller
    signs a user in again or writes a new value over a row it could not
    reach. ``UserGrantRefused`` is one: a read on a person's behalf the
    vault refused for its user grant (missing, expired, revoked, another
    seat's), which is not "the person has no entry" either.

Dependencies:
    - structlog: the ``stored_record_unreadable`` log line

Usage:
    from motet.core.security.record_errors import RecordUnreadable, VaultUnavailable, unreadable_record

    try:
        plaintext = open_sealed(...)
    except DECRYPT_FAILURES as exc:
        raise unreadable_record("memory", key, tenant_id, exc) from exc

Notes:
    - ``RecordUnreadable`` subclasses neither ``KeyError`` nor ``ValueError``,
      so a handler that maps those to "absent" cannot swallow it.
    - ``key`` is the record's logical or object key, never its payload.
    - Over HTTP it is the public error ``record_unreadable`` (500, not
      retryable); the key and reason stay in the log.
    - ``VaultUnavailable`` subclasses neither ``RecordUnreadable`` nor
      ``ValueError``: a handler that replaces an unreadable row cannot catch
      it. Over HTTP it is the public error ``unavailable`` (503, retryable).
"""

from __future__ import annotations

from typing import Optional, Tuple, Type

import structlog
from cryptography.exceptions import InvalidTag

logger = structlog.get_logger(__name__)


class RecordUnreadable(Exception):
    """A stored record that exists but does not open (decrypt failure or a malformed envelope)."""

    def __init__(self, store: str, key: str, tenant_id: Optional[str], reason: str) -> None:
        self.store = store
        self.key = key
        self.tenant_id = tenant_id or ""
        self.reason = reason or "unknown"
        super().__init__(f"{store} record {key!r} (tenant {self.tenant_id!r}) cannot be read: {self.reason}")


class VaultUnavailable(Exception):
    """A vault read that could not reach the vault's store (an outage), never "the row is not there"."""

    def __init__(self, credential_key: str, tenant_id: Optional[str], reason: str) -> None:
        self.credential_key = credential_key
        self.key = credential_key
        self.tenant_id = tenant_id or ""
        self.reason = reason or "unknown"
        super().__init__(f"vault unavailable reading {credential_key!r} (tenant {self.tenant_id!r}): {self.reason}")


class UserGrantRefused(VaultUnavailable):
    """A read on a person's behalf the vault refused for its user grant (missing, expired, revoked, another
    seat's): the read could not be made, which never means the person has no such entry."""


def decrypt_failures() -> Tuple[Type[BaseException], ...]:
    """Exceptions that mean "the record is there but does not open" (never an outage)."""
    from motet.core.security.encryption_service import SealedDataMismatch

    # ValueError: a malformed or missing envelope; KeyError from inside an
    # envelope (``encryption``/``iv`` absent) is malformed too, so callers that
    # use KeyError for "missing" must check existence before decrypting. A KEK
    # that could not be fetched (plain EncryptionError, a connection error) is
    # not here: it propagates as itself.
    return (SealedDataMismatch, InvalidTag, ValueError, KeyError)


def describe(exc: BaseException) -> str:
    """``Type: message``, or the type alone when the message is empty."""
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def unreadable_record(store: str, key: str, tenant_id: Optional[str], exc: BaseException) -> RecordUnreadable:
    """Log ``stored_record_unreadable`` and return the ``RecordUnreadable`` to raise."""
    if isinstance(exc, RecordUnreadable):
        return exc
    error = RecordUnreadable(store, key, tenant_id, describe(exc))
    logger.error(
        "stored_record_unreadable",
        store=store,
        key=key,
        tenant_id=tenant_id or "",
        error_type=type(exc).__name__,
        reason=error.reason,
    )
    return error


__all__ = ["RecordUnreadable", "UserGrantRefused", "VaultUnavailable", "decrypt_failures", "describe", "unreadable_record"]
