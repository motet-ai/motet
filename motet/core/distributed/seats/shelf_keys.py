"""
Motet - Seat shelf keys: what a seat's warm snapshot in the bucket is sealed under

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    A Firecracker host keeps each hibernated seat's warm snapshot on its own
    encrypted shelf and pushes a copy to the runtime S3 bucket. That copy is
    sealed under a shelf key: one random 256-bit key per seat identity
    (the alias the host's shelf names the seat's versions by), minted by the
    platform the first time it starts a seat of that alias, and wrapped under
    the seat's tenant KEK with an AAD that binds the tenant, the alias and a
    random key id (``compute_shelf_key_aad``).

    The platform sends the unwrapped key with every start of a tenant's seat
    (``shelf_key: {key_id, key, wrapped}``); the host agent never holds a
    tenant KEK. The wrapped form is kept on the seat's registry record
    (``fields["shelf_key"]``), so it is in the record's
    ``catalog.seat_snapshots`` rows too, and in every manifest the host
    writes to the bucket.

    ``resolve_for_start`` finds the key a start sends, trying in order the
    seat's own record, the record of the same alias that holds the hinted
    version, the alias's other records (a tenant's workers share one), the
    alias's mint slot, and (a workspace or a tenant Valkey) the volume's
    manifest in the bucket; the first that opens is the key. With none, a
    new key is minted and set in the alias's mint slot by compare-and-set,
    so two first starts at once share one key. Every stored key that does
    not open is logged at error; with none opening, a role whose warm state
    is a cache gets a new key, and a volume role none, logged at error (its
    start then fails on its volume rather than lose it). A KEK, registry or bucket outage
    sends no key: the host restores a local copy, refuses a pull, and
    pushes nothing for that seat.

    A key opened under a tenant KEK that is not the current one is wrapped
    again under the current one (same key and key id), and that wrap is
    what the start's record and the bucket's next manifests keep, so a
    second rotation never strands it.

    A workspace's or tenant Valkey's volume has seal generations, kept per
    volume (``volume_seal_key``), so every seat record of the volume shares
    them: the confirmed one (a host reported the bucket's sealed copy at it)
    and a pending one (a release's push is going up at it). Every start
    sends both (``volume_seal_gen``, ``volume_seal_pending``) and the host
    accepts a copy between them, so a push that never lands leaves the
    confirmed copy readable. A host's observation confirms a generation
    (``confirm_volume_seal``); the seat's record keeps a copy for a Valkey
    rebuild.

Dependencies:
    - motet.core.security.encryption_service: wrap_key / unwrap_key under the tenant KEK
    - motet.core.security.aad_helpers: compute_shelf_key_aad
    - motet.core.distributed.seats.roles: the role names an alias is made of
    - motet.core.distributed.seats.snapshot_record: a volume's manifest in the bucket

Usage:
    from motet.core.distributed.seats.shelf_keys import resolve_for_start

    grant = resolve_for_start(registry, payload)          # the start's {seat_id, shelf, tenant_id, ...}
    if grant is not None:
        payload["shelf_key"] = grant.wire()               # to the host agent, with the vault lease
        fields["shelf_key"] = grant.stored()              # onto the seat's record

Notes:
    - The key lives as long as the alias's records: a discard retires one,
      and the next seat of an alias with no record left gets a new key (the
      mint slot keeps a just-minted key for ``MINT_SLOT_TTL_SECONDS``). A
      tenant KEK rotation rewraps a key at its seat's next start; a record
      not started across two rotations no longer opens.
    - Goldens get no key; a blank worker woken for no tenant gets none.
    - A tenant's KEK row is cached in that tenant's own Valkey; while the
      Valkey sleeps (a tenant Valkey's own start) the vault reads the row
      from its record instead (``DistributedVaultService``), so a Valkey's
      key is minted and opened like any other.
    - ``ShelfKeyGrant`` keeps its key out of ``repr``; nothing here logs a key.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, Iterator, Mapping, Optional, Tuple

import structlog

from motet.core.distributed.seats.roles import (
    MCP_SERVER_ROLE,
    VALKEY_SEAT_ROLE,
    WORKER_ROLE,
    WORKSPACE_ROLE,
)

logger = structlog.get_logger(__name__)

#: Where a seat's registry record keeps its wrapped shelf key (a JSON string).
SHELF_KEY_FIELD = "shelf_key"
SEAL_VERSION = 1
KEY_BYTES = 32
#: The roles whose warm state is a volume: a key that does not open is never replaced for them.
VOLUME_ROLES = frozenset({WORKSPACE_ROLE, VALKEY_SEAT_ROLE})
_SHELF_ROLE = {"blank": WORKER_ROLE, "tenant": WORKER_ROLE}
_WRAPPED_FIELDS = ("wrapped_key", "iv", "kek_fingerprint_sha256")
#: A volume role's record: ``{"gen": N}``, the generation of the volume's last sealed push.
VOLUME_SEAL_FIELD = "volume_seal"
#: How long a just-minted key stays in its alias's mint slot (two first starts at once share it).
MINT_SLOT_TTL_SECONDS = 600


class ShelfKeyMismatch(Exception):
    """A stored shelf key that does not open for this tenant and alias (another seat's, or damaged)."""


def shelf_alias(role: str, tenant_id: str, *, service_id: str = "", instance_key: str = "", volume_id: str = "") -> str:
    """The seat identity a shelf key belongs to: what the host's shelf alias for the role is made of."""
    if role == WORKER_ROLE:
        parts = [role, tenant_id]
    elif role == MCP_SERVER_ROLE:
        parts = [role, tenant_id, service_id, instance_key]
    elif role in VOLUME_ROLES:
        parts = [role, tenant_id, volume_id]
    else:  # a bundle, media or device broker seat: its own warm alias, keyed by its seat id
        parts = [role, tenant_id, instance_key]
    return "|".join(str(p or "") for p in parts)


def alias_for_payload(payload: Mapping[str, Any]) -> str:
    """The alias a host start payload names; "" when it names no tenant (a golden, a blank for nobody)."""
    from motet.core.distributed.tenant_keys import is_platform_tenant_id

    tenant_id = str(payload.get("tenant_id") or "")
    if not tenant_id or is_platform_tenant_id(tenant_id):
        return ""
    shelf = str(payload.get("shelf") or "")
    role = _SHELF_ROLE.get(shelf, shelf)
    return shelf_alias(role, tenant_id, service_id=str(payload.get("service_id") or ""),
                       instance_key=str(payload.get("instance_key") or ""),
                       volume_id=str(payload.get("volume_id") or ""))


def alias_for_record(record: Any) -> str:
    """The alias a seat registry record's seat belongs to."""
    fields = dict(getattr(record, "fields", None) or {})
    return shelf_alias(str(record.role), str(record.tenant_id or ""), service_id=str(record.service_id or ""),
                       instance_key=str(record.instance_key or ""), volume_id=str(fields.get("volume_id") or ""))


@dataclass(frozen=True)
class ShelfKeyGrant:
    """One alias's shelf key, unwrapped for a start, with its wrapped form."""

    tenant_id: str
    alias: str
    key_id: str
    key: bytes = field(repr=False)
    wrapped: Dict[str, str] = field(default_factory=dict, repr=False)

    def stored_dict(self) -> Dict[str, Any]:
        """The wrapped form: what the record, the inventory and the bucket's manifests keep."""
        return {"v": SEAL_VERSION, "key_id": self.key_id, "tenant_id": self.tenant_id, "alias": self.alias,
                **{k: self.wrapped[k] for k in _WRAPPED_FIELDS if self.wrapped.get(k)}}

    def stored(self) -> str:
        return json.dumps(self.stored_dict(), sort_keys=True, separators=(",", ":"))

    def wire(self) -> Dict[str, Any]:
        """What a start carries to the host agent: the key, its id and its wrapped form (never the KEK)."""
        return {"key_id": self.key_id, "key": base64.b64encode(self.key).decode("ascii"), "wrapped": self.stored_dict()}


def _aad(tenant_id: str, alias: str, key_id: str) -> bytes:
    from motet.core.security.aad_helpers import compute_shelf_key_aad

    return compute_shelf_key_aad(tenant_id=tenant_id, alias=alias, key_id=key_id)


def _service(service: Any) -> Any:
    if service is not None:
        return service
    from motet.core.security.encryption_service import get_encryption_service

    return get_encryption_service()


def mint(tenant_id: str, alias: str, *, service: Any = None) -> ShelfKeyGrant:
    """A new random shelf key for ``alias``, wrapped under ``tenant_id``'s KEK; raises when the KEK cannot be had."""
    key_id = secrets.token_hex(8)
    key = os.urandom(KEY_BYTES)
    blob = _service(service).wrap_key(key, tenant_id, aad=_aad(tenant_id, alias, key_id))
    logger.info("shelf_key_minted", tenant_id=tenant_id, alias=alias, key_id=key_id)
    return ShelfKeyGrant(tenant_id=tenant_id, alias=alias, key_id=key_id, key=key,
                         wrapped={k: str(blob[k]) for k in _WRAPPED_FIELDS if blob.get(k)})


def parse_stored(stored: Any) -> Dict[str, Any]:
    """A stored wrapped key (JSON text or a dict); ShelfKeyMismatch when it is not one."""
    try:
        data = json.loads(stored) if isinstance(stored, str) else dict(stored or {})
    except (TypeError, ValueError) as exc:
        raise ShelfKeyMismatch(f"stored shelf key is not JSON: {exc}") from None
    if int(data.get("v") or 0) != SEAL_VERSION or not data.get("key_id") or not data.get("wrapped_key") or not data.get("iv"):
        raise ShelfKeyMismatch("stored shelf key is incomplete or of an unknown version")
    return data


def open_stored(stored: Any, tenant_id: str, alias: str, *, service: Any = None) -> ShelfKeyGrant:
    """Unwrap a stored shelf key for ``tenant_id`` and ``alias``.

    ShelfKeyMismatch when it does not open under them (another seat's key,
    another tenant's, or damaged); any other exception is the KEK not
    being had (a vault outage), raised as itself.
    """
    from motet.core.security.encryption_service import SealedDataMismatch

    data = parse_stored(stored)
    key_id = str(data["key_id"])
    blob = {"wrapped_key": data["wrapped_key"], "iv": data["iv"], "tenant_id": tenant_id,
            "encryption_version": "aes-256-gcm-v1"}
    if data.get("kek_fingerprint_sha256"):
        blob["kek_fingerprint_sha256"] = data["kek_fingerprint_sha256"]
    svc = _service(service)
    try:
        key = svc.unwrap_key(blob, aad=_aad(tenant_id, alias, key_id))
    except SealedDataMismatch as exc:
        raise ShelfKeyMismatch(f"shelf key {key_id} does not open for tenant {tenant_id} alias {alias}: {exc}") from exc
    if len(key) != KEY_BYTES:
        raise ShelfKeyMismatch(f"shelf key {key_id} is {len(key)} bytes")
    wrapped = {k: str(data[k]) for k in _WRAPPED_FIELDS if data.get(k)}
    current = hashlib.sha256(svc.get_tenant_key(tenant_id)).hexdigest()
    if wrapped.get("kek_fingerprint_sha256") != current:
        # Opened under an earlier KEK: wrap the same key again under the current one, so the
        # record and the next manifests carry a wrap the next rotation keeps readable.
        try:
            again = svc.wrap_key(key, tenant_id, aad=_aad(tenant_id, alias, key_id))
            wrapped = {k: str(again[k]) for k in _WRAPPED_FIELDS if again.get(k)}
            logger.info("shelf_key_rewrapped", tenant_id=tenant_id, alias=alias, key_id=key_id)
        except Exception as exc:
            logger.error("shelf_key_rewrap_failed", tenant_id=tenant_id, alias=alias, key_id=key_id, error=str(exc),
                         error_type=type(exc).__name__)
    return ShelfKeyGrant(tenant_id=tenant_id, alias=alias, key_id=key_id, key=key, wrapped=wrapped)


def stored_from_wire(wire: Mapping[str, Any]) -> str:
    """The stored form of a key a start carried (its wrapped part), for the record."""
    return json.dumps(dict(wire.get("wrapped") or {}), sort_keys=True, separators=(",", ":"))


def stored_from_seal(sealed: Any) -> str:
    """The stored form from a bucket manifest's ``sealed`` block (``{v, key_id, wrapped}``); "" when it has none."""
    if not isinstance(sealed, dict) or not isinstance(sealed.get("wrapped"), dict):
        return ""
    wrapped = dict(sealed["wrapped"])
    if not wrapped.get("key_id"):
        wrapped["key_id"] = str(sealed.get("key_id") or "")
    wrapped.setdefault("v", SEAL_VERSION)
    return json.dumps(wrapped, sort_keys=True, separators=(",", ":"))


VolumeSeal = Callable[[str], Optional[str]]


def _siblings(records: Iterable[Any], seat_id: str, alias: str, hint: str) -> list:
    """Stored keys of the alias's other records: the one holding the hinted version first, then newest first."""
    found = [r for r in records if r.seat_id != seat_id and str((r.fields or {}).get(SHELF_KEY_FIELD) or "")
             and alias_for_record(r) == alias]
    found.sort(key=lambda r: (not (hint and r.snapshot_id == hint), -float(r.updated_at or 0.0)))
    return [str(r.fields[SHELF_KEY_FIELD]) for r in found]


def mint_slot_key(alias: str) -> str:
    """The registry store key an alias's just-minted shelf key is set under (by compare-and-set)."""
    from motet.core.distributed.tenant_keys import product_key

    return product_key("seats:shelfkey:" + hashlib.sha256(alias.encode("utf-8")).hexdigest()[:32])


def _store(registry: Any) -> Any:
    return getattr(registry, "store", None)


def resolve_for_start(
    registry: Any, payload: Mapping[str, Any], *, service: Any = None, volume_seal: Optional[VolumeSeal] = None,
) -> Optional[ShelfKeyGrant]:
    """The shelf key a host start sends, or None (a start for no tenant, or the key cannot be had now)."""
    alias = alias_for_payload(payload)
    if not alias:
        return None
    tenant_id = str(payload["tenant_id"])
    seat_id = str(payload.get("seat_id") or "")
    role = alias.split("|", 1)[0]
    try:
        store = _store(registry)
    except Exception as exc:
        logger.error("shelf_key_unavailable", tenant_id=tenant_id, alias=alias, seat_id=seat_id, stage="registry",
                     error=str(exc), error_type=type(exc).__name__)
        return None
    volume_id = str(payload.get("volume_id") or "")
    stage = {"now": "registry"}

    def _candidates() -> Iterator[Tuple[str, str]]:
        # Read lazily: a start whose own record holds a key that opens reads nothing else.
        own = registry.get(seat_id) if seat_id else None
        if own is not None and (own.fields or {}).get(SHELF_KEY_FIELD):
            yield "record", str(own.fields[SHELF_KEY_FIELD])
        for stored in _siblings(registry.list(tenant_id=tenant_id), seat_id, alias,
                                str(payload.get("snapshot_hint") or "")):
            yield "alias", stored
        if store is not None:
            slot = store.get(mint_slot_key(alias))
            if slot:
                yield "mint_slot", str(slot)
        if role in VOLUME_ROLES and volume_id and not payload.get("fresh_volume"):
            stage["now"] = "bucket"
            stored = (volume_seal or bucket_volume_seal)(volume_id) or ""
            if stored:
                yield "bucket", stored

    found_any = False
    tried: set = set()
    sources: list = []
    try:
        for source, stored in _candidates():
            found_any = True
            sources.append(source)
            if stored in tried:
                continue
            tried.add(stored)
            try:
                return open_stored(stored, tenant_id, alias, service=service)
            except ShelfKeyMismatch as exc:
                logger.error("shelf_key_mismatch", tenant_id=tenant_id, alias=alias, seat_id=seat_id, source=source,
                             error=str(exc))
            except Exception as exc:
                logger.error("shelf_key_unavailable", tenant_id=tenant_id, alias=alias, seat_id=seat_id, stage="unwrap",
                             error=str(exc), error_type=type(exc).__name__)
                return None
    except Exception as exc:
        # The registry or the bucket unreadable: a key minted now could orphan the alias's copies. No key this start.
        logger.error("shelf_key_unavailable", tenant_id=tenant_id, alias=alias, seat_id=seat_id, stage=stage["now"],
                     volume_id=volume_id or None, error=str(exc), error_type=type(exc).__name__)
        return None
    if found_any and role in VOLUME_ROLES:
        # The volume may be sealed under one of them: nothing is replaced, and the start goes without a key.
        logger.error("shelf_key_unavailable", tenant_id=tenant_id, alias=alias, seat_id=seat_id, stage="none_opens",
                     volume_id=volume_id or None, sources=sources)
        return None
    try:
        grant = mint(tenant_id, alias, service=service)
    except Exception as exc:
        logger.error("shelf_key_unavailable", tenant_id=tenant_id, alias=alias, seat_id=seat_id, stage="wrap",
                     error=str(exc), error_type=type(exc).__name__)
        return None
    if store is None:
        return grant
    try:
        slot_key = mint_slot_key(alias)
        if store.cas(slot_key, None, grant.stored(), ttl_seconds=MINT_SLOT_TTL_SECONDS):
            return grant
        # Another start minted this alias's key first: use that one.
        theirs = store.get(slot_key)
        if theirs:
            logger.info("shelf_key_mint_lost", tenant_id=tenant_id, alias=alias, seat_id=seat_id)
            return open_stored(theirs, tenant_id, alias, service=service)
        return grant
    except Exception as exc:
        logger.error("shelf_key_unavailable", tenant_id=tenant_id, alias=alias, seat_id=seat_id, stage="mint_slot",
                     error=str(exc), error_type=type(exc).__name__)
        return None


def volume_seal_key(volume_id: str) -> str:
    """The registry store key of a volume's seal generations: per volume, so every seat record of it shares them."""
    from motet.core.distributed.tenant_keys import product_key

    return product_key("seats:volume_seal:" + hashlib.sha256(volume_id.encode("utf-8")).hexdigest()[:32])


def _parse_seal(raw: Any) -> Tuple[int, int]:
    if not raw:
        return 0, 0
    try:
        data = json.loads(raw)
        return max(0, int(data.get("gen") or 0)), max(0, int(data.get("pending") or 0))
    except (TypeError, ValueError, AttributeError):
        logger.error("volume_seal_unreadable", raw=str(raw)[:80])
        raise


def volume_seal_field(gen: int, pending: int = 0) -> str:
    """The stored form of a volume's seal generations: ``{"gen": confirmed, "pending": going up}``."""
    body: Dict[str, int] = {"gen": int(gen)}
    if pending > gen:
        body["pending"] = int(pending)
    return json.dumps(body, separators=(",", ":"))


def volume_seal_state(registry: Any, volume_id: str, record: Any = None) -> Tuple[int, int]:
    """(confirmed, pending) for a volume: its own entry, else (Valkey lost it) the copy a seat record keeps; raises when unreadable."""
    store = _store(registry)
    raw = store.get(volume_seal_key(volume_id)) if store is not None and volume_id else None
    if not raw and record is not None:
        raw = (getattr(record, "fields", None) or {}).get(VOLUME_SEAL_FIELD)
    return _parse_seal(raw)


def _change_volume_seal(registry: Any, volume_id: str, change: Callable[[int, int], Tuple[int, int]],
                        seat_id: str = "") -> Tuple[int, int]:
    """Apply ``change`` to a volume's (confirmed, pending) by compare-and-set; mirror it onto the seat's record."""
    store = _store(registry)
    if store is None or not volume_id:
        return 0, 0
    key = volume_seal_key(volume_id)
    for _attempt in range(8):
        raw = store.get(key)
        before = _parse_seal(raw)
        after = change(*before)
        after = (after[0], after[1] if after[1] > after[0] else 0)
        if after == before:
            return before
        if store.cas(key, raw, volume_seal_field(*after)):
            if seat_id:
                # A durable copy: hibernated records reach catalog.seat_snapshots, which a lost Valkey is rebuilt from.
                registry.set_fields(seat_id, {VOLUME_SEAL_FIELD: volume_seal_field(*after)})
            logger.info("volume_seal_changed", volume_id=volume_id, before=list(before), after=list(after))
            return after
    raise RuntimeError(f"volume seal of {volume_id} changed under 8 writes")


def note_volume_push(registry: Any, volume_id: str, state: str, gen: int, *, seat_id: str = "") -> Tuple[int, int]:
    """A release's ``volume_push``: ``queued`` at ``gen`` is pending until a host confirms it; ``unchanged`` confirms it."""
    gen = int(gen or 0)
    if gen <= 0 or state not in ("queued", "unchanged"):
        return volume_seal_state(registry, volume_id)
    if state == "unchanged":
        return confirm_volume_seal(registry, volume_id, gen, seat_id=seat_id)
    return _change_volume_seal(registry, volume_id, lambda lo, hi: (lo, max(hi, gen) if gen > lo else hi), seat_id)


def confirm_volume_seal(registry: Any, volume_id: str, gen: int, *, seat_id: str = "") -> Tuple[int, int]:
    """A host has the bucket's sealed copy at ``gen`` (it pushed or pulled it and has not written since)."""
    gen = int(gen or 0)

    def change(lo: int, hi: int) -> Tuple[int, int]:
        if gen <= lo:
            return lo, hi
        return gen, 0 if gen >= hi else hi

    return _change_volume_seal(registry, volume_id, change, seat_id)


def forget_volume_seal(registry: Any, volume_id: str) -> None:
    """The volume is gone (forgotten with its bucket copy): its generations go too; a new volume of the id starts at none."""
    store = _store(registry)
    if store is not None and volume_id:
        store.delete(volume_seal_key(volume_id))


def key_for_record(record: Any, *, service: Any = None) -> Optional[ShelfKeyGrant]:
    """A released record's key, unwrapped (a move asks its host to push under it); None when it has none or it does not open."""
    stored = str((getattr(record, "fields", None) or {}).get(SHELF_KEY_FIELD) or "")
    if not stored or not record.tenant_id:
        return None
    alias = alias_for_record(record)
    try:
        return open_stored(stored, str(record.tenant_id), alias, service=service)
    except Exception as exc:
        logger.error("shelf_key_unavailable", tenant_id=record.tenant_id, alias=alias, seat_id=record.seat_id,
                     stage="record", error=str(exc), error_type=type(exc).__name__)
        return None


def bucket_volume_seal(volume_id: str) -> Optional[str]:
    """The stored key a volume's manifest in the runtime bucket names; None when the bucket has no sealed copy.

    Raises when the bucket cannot be read: "absent" is only a manifest
    that is not there.
    """
    from motet.core.artifacts.s3_transport import is_not_found
    from motet.core.distributed.seats.snapshot_record import _bucket_transport, _runtime_shelf

    shelf = _runtime_shelf()
    if shelf is None:
        return None
    bucket, shelf_prefix = shelf
    try:
        body = _bucket_transport(bucket).get(f"{shelf_prefix}volumes/{volume_id}/manifest.json")
    except Exception as exc:
        if is_not_found(exc):
            return None
        raise
    if body is None:
        return None
    manifest = json.loads(body)
    return stored_from_seal(manifest.get("sealed")) or None


def public_fields(fields: Mapping[str, str]) -> Dict[str, str]:
    """A record's fields without its wrapped shelf key (listings, reports)."""
    return {k: v for k, v in fields.items() if k != SHELF_KEY_FIELD}


__all__ = [
    "KEY_BYTES", "MINT_SLOT_TTL_SECONDS", "SHELF_KEY_FIELD", "ShelfKeyGrant", "ShelfKeyMismatch", "VOLUME_ROLES",
    "VOLUME_SEAL_FIELD", "alias_for_payload", "alias_for_record", "bucket_volume_seal", "key_for_record", "mint",
    "mint_slot_key", "open_stored", "parse_stored", "public_fields", "resolve_for_start", "shelf_alias",
    "stored_from_seal", "stored_from_wire", "confirm_volume_seal", "forget_volume_seal", "note_volume_push",
    "volume_seal_field", "volume_seal_key", "volume_seal_state",
]
