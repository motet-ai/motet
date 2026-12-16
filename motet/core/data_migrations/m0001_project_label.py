"""
Motet - Stored-data migration 0001: the motet_id label becomes project_id

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-12

Description:
    Rewrites data a stack stored before the project rename (the field
    ``motet_id`` became ``project_id``). The encrypted payload store's AAD
    names that field, so a record sealed under the old label does not open:
    this migration opens each such record under the old AAD, renames the
    field inside it, and seals it again under the current AAD at the same
    key. Records stored in clear get the field renamed:

    - S3 artifacts (bundle packages included): the payload object, its
      ``.metadata.json`` sidecar and the Valkey metadata hash.
    - Valkey artifacts (``{T}:art:{id}``) and memory items
      (``{T}:mem:{project}:{id}``, tool invocations among them; rewritten
      with ``RedisStore.upsert`` so the change log and indexes follow; the
      item's ``metadata`` is renamed too).
    - Bundle state: values sealed under the old AAD are resealed; values
      and key sets in the old project scope (letter ``m``) move to the
      project scope (letter ``p``) under their new keys, TTLs kept.
    - Bundle installs: ``targeting.motet_ids`` becomes ``project_ids``.
    - Conversation owners (``{T}:conv:owner:…``): the JSON field, logged.
    - Memory vector and artifact chunk documents that hold ``motet_id``:
      the field is renamed (memory vector rows logged). The runner's search
      index check then rebuilds each index whose schema still names it.
    - Vault rows (Postgres record and the Valkey copy): metadata
      ``motet_id`` becomes ``project_id`` (``default_motet`` becomes
      ``default``) and scope ``motet`` becomes ``project``; the ciphertext
      is not touched.
    - Task response stream entries (``{T}:task:{id}:response…``) that
      carry ``motet_id`` are deleted (the stream too when no newer entry
      remains): they are sealed under the old command-stream AAD, so
      nothing can read them.

    A record already in the current form reports ``current``, so a second
    run changes nothing.

Dependencies:
    - motet.core.security.encrypted_payload_store: opening and sealing under the current AAD
    - motet.core.security.envelope_helper: opening under the old AAD
    - motet.core.artifacts.s3_artifact_store: object, sidecar and metadata layout
    - motet.core.memory.redis_store: memory items, indexes and change log
    - motet.core.records.change_log: bundle-state, owner and vector changes
    - motet.core.bundles.bundle_registry: install rows and their projection
    - motet.core.security.vault_record / vault_service: vault rows and their copies

Usage:
    python -m motet.core.data_migrations plan --only 0001_project_label
    python -m motet.core.data_migrations apply

Notes:
    - The old AAD lives only here: the runtime reads only the current one.
    - A record that opens under neither AAD, or opens to bytes that are not
      UTF-8 JSON, is reported ``unreadable`` and left in place; nothing else about it is written. A store that cannot
      be reached (a KEK fetch, Valkey) fails the run: it is never counted
      as unreadable data.
    - Bundle state values are bundle data: their JSON is not rewritten,
      only resealed (and moved for the ``m`` scope).
    - Not rewritten: bundle install history (append-only; it records what
      was written then), and live queues (``worker.*``, ``{T}:events:stream``,
      MCP request and response streams), whose entries were consumed and
      trim or expire.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from motet.core.distributed.tenant_keys import stable_aad_logical_key
from motet.core.security.aad_helpers import _norm
from motet.core.security.encrypted_payload_store import IsolationContext, _EncryptedPayloadLogic
from motet.core.security.encryption_contexts import EncryptionContext
from motet.core.security.envelope_helper import envelope_decrypt_bytes, parse_sealed_json
from motet.core.security.record_errors import decrypt_failures
from motet.core.utils.redis_decode import normalize_redis_str_mapping, redis_text
from motet.core.tenancy.tenant_projection import scan_each_tenant

OLD_LABEL = "motet_id"
NEW_LABEL = "project_id"
_SEALED_FIELDS = ("_envelope", "tenant_id", "principal_id", OLD_LABEL, NEW_LABEL)
_STATE_FAMILY = "bundle_state"

Report = Dict[str, Any]


class UnreadableRecord(Exception):
    """A record that opens under neither the current nor the old AAD."""


def old_payload_store_aad(*, key: str, payload_context: str, tenant_id: str, project: str, principal: str) -> bytes:
    """The encrypted payload store's AAD as records sealed before the rename carry it."""
    material = json.dumps(
        {
            "v": 1,
            "context": "encrypted_payload_store",
            "key": _norm(key),
            "payload_context": _norm(payload_context),
            "tenant_id": _norm(tenant_id),
            OLD_LABEL: _norm(project),
            "principal_id": _norm(principal),
        },
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8", errors="ignore")
    return hashlib.sha256(material).digest()


def rename_label(record: Dict[str, Any]) -> bool:
    """Rename ``motet_id`` to ``project_id`` in ``record``; True when it held the old name."""
    if OLD_LABEL not in record:
        return False
    value = record.pop(OLD_LABEL)
    record.setdefault(NEW_LABEL, value)
    return True


class Resealer:
    """Opens a sealed mapping under either AAD and seals it under the current one."""

    def __init__(self, encryption_service: Any) -> None:
        self._service = encryption_service
        self._logic = _EncryptedPayloadLogic(encryption_service)

    def open(self, mapping: Dict[Any, Any], *, key: str, payload_context: str) -> Tuple[bytes, bool]:
        """``(plaintext, sealed_old)``; raises ``UnreadableRecord`` when neither AAD opens it.

        Only a record that does not open counts (``decrypt_failures``); an
        outage (a KEK that could not be fetched, Valkey down) propagates and
        fails the run instead of reporting every record as unreadable.
        """
        if not isinstance(mapping, dict) or "_envelope" not in normalize_redis_str_mapping(mapping):
            # Plain data where a sealed record belongs (bundle state written before it was sealed).
            raise UnreadableRecord("not a sealed record (no _envelope)")
        stored = normalize_redis_str_mapping(mapping)
        tenant = str(stored.get("tenant_id") or "")
        if OLD_LABEL not in stored:
            try:
                current = self._logic.open_envelope(key=key, normalized=stored, context=payload_context)
                return current.plaintext, False
            except decrypt_failures():
                pass  # the old AAD is tried next; a failure there is reported
        try:
            opened = envelope_decrypt_bytes(
                envelope=json.loads(stored["_envelope"]),
                encryption_service=self._service,
                context=EncryptionContext.ENCRYPTED_PAYLOAD_STORE.value,
                aad=old_payload_store_aad(
                    key=stable_aad_logical_key(key, tenant), payload_context=payload_context, tenant_id=tenant,
                    project=str(stored.get(OLD_LABEL) or ""), principal=str(stored.get("principal_id") or ""),
                ),
            )
        except decrypt_failures() as exc:  # reported per record, nothing is written
            raise UnreadableRecord(f"{type(exc).__name__}: {exc}") from exc
        return opened.plaintext, True

    def seal(self, mapping: Dict[Any, Any], plaintext: bytes, *, key: str, payload_context: str) -> Dict[str, str]:
        """``plaintext`` sealed at ``key`` with ``mapping``'s isolation and plaintext fields, under the current AAD."""
        stored = normalize_redis_str_mapping(mapping)
        rest = {k: v for k, v in stored.items() if k not in _SEALED_FIELDS}
        sealed, _ = self._logic.prepare_put(
            key=key,
            payload=plaintext,
            isolation=IsolationContext(
                tenant_id=str(stored.get("tenant_id") or ""),
                principal_id=stored.get("principal_id") or None,
                project_id=stored.get(NEW_LABEL) or stored.get(OLD_LABEL) or None,
            ),
            context=payload_context,
            plaintext_fields=rest or None,
        )
        return sealed


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8", errors="ignore")


def _opened_json(plaintext: bytes) -> Any:
    """The JSON a record opened to; ``UnreadableRecord`` when it is not UTF-8 JSON (nothing is dropped)."""
    try:
        return parse_sealed_json(plaintext)
    except ValueError as exc:
        raise UnreadableRecord(f"{type(exc).__name__}: {exc}") from exc


def _renamed_wrapper(plaintext: bytes, pick: Callable[[Dict[str, Any]], Dict[str, Any]] = lambda d: d) -> bytes:
    wrapper = _opened_json(plaintext)
    if isinstance(wrapper, dict):
        rename_label(pick(wrapper))
    return _json_bytes(wrapper)


def _verb(apply: bool, done: str, would: str) -> str:
    return done if apply else would


# --- S3 artifacts ---


def reseal_s3_artifacts(store: Any, tenant_id: str, resealer: Resealer, *, apply: bool) -> List[Report]:
    """Every artifact of ``tenant_id`` on S3: payload resealed, sidecar and metadata hash renamed."""
    reports: List[Report] = []
    prefix = f"{store._prefix}/tenant/{tenant_id.strip('/')}/"
    for sidecar_key in [k for k in store._transport.list_keys(prefix) if k.endswith(".metadata.json")]:
        meta = store._read_metadata_sidecar(sidecar_key)
        if not meta or not meta.get("id"):
            reports.append({"store": "s3_artifact", "key": sidecar_key, "status": "unreadable", "reason": "sidecar"})
            continue
        object_key = str(meta.get("object_key") or "")
        body: Optional[bytes] = None
        try:
            if str(meta.get("payload_format") or "envelope") != "raw":
                mapping = json.loads(store._transport.get(object_key).decode("utf-8", errors="ignore"))
                plaintext, sealed_old = resealer.open(mapping, key=object_key,
                                                      payload_context=EncryptionContext.TOOL_ARTIFACT.value)
                if sealed_old:
                    body = _json_bytes(resealer.seal(mapping, _renamed_wrapper(plaintext), key=object_key,
                                                     payload_context=EncryptionContext.TOOL_ARTIFACT.value))
        except UnreadableRecord as exc:
            reports.append({"store": "s3_artifact", "key": object_key, "status": "unreadable", "reason": str(exc)})
            continue
        renamed = dict(meta)
        meta_changed = rename_label(renamed)
        if body is None and not meta_changed:
            reports.append({"store": "s3_artifact", "key": object_key, "status": "current"})
            continue
        if apply:
            if body is not None:
                store._put_object(object_key, body, content_type="application/json", metadata={
                    "artifact-id": str(meta["id"]), "tenant-id": str(meta.get("tenant_id") or tenant_id),
                    "kind": str(meta.get("kind") or ""), "checksum-sha256": str(meta.get("checksum_sha256") or ""),
                })
            if meta_changed:
                store._store_metadata_sidecar({str(k): str(v) for k, v in renamed.items()})
                meta_key = store._meta_key(str(meta["id"]), tenant_id)
                if store._redis.exists(meta_key):
                    store._redis.hdel(meta_key, OLD_LABEL)
                    store._redis.hset(meta_key, mapping={NEW_LABEL: str(renamed.get(NEW_LABEL) or "")})
        reports.append({"store": "s3_artifact", "key": object_key,
                        "status": _verb(apply, "resealed", "would_reseal") if body is not None
                        else _verb(apply, "renamed", "would_rename")})
    return reports


def s3_tenants(store: Any) -> List[str]:
    """The tenants with artifact objects on S3."""
    prefix = f"{store._prefix}/tenant/"
    return sorted({key[len(prefix):].split("/", 1)[0] for key in store._transport.list_keys(prefix)} - {""})


# --- Valkey: artifacts and memory items ---


def _tenant_and_logical(key: str) -> Tuple[str, str]:
    tenant, _, logical = redis_text(key).partition(":")
    return tenant, logical


def _ttl(redis: Any, key: str) -> Optional[int]:
    """Seconds ``key`` has left, or None when it does not expire."""
    ttl = int(redis.ttl(key))
    return ttl if ttl > 0 else None


def _restore_ttl(pipe: Any, key: str, ttl: Optional[int]) -> None:
    if ttl:
        pipe.expire(key, int(ttl))


def reseal_valkey_artifact(redis: Any, key: str, resealer: Resealer, *, apply: bool) -> Report:
    """A Valkey-held artifact hash (``{T}:art:{id}``)."""
    mapping = redis.hgetall(key) or {}
    try:
        plaintext, sealed_old = resealer.open(mapping, key=key, payload_context=EncryptionContext.TOOL_ARTIFACT.value)
        renamed = _renamed_wrapper(plaintext) if sealed_old else b""
    except UnreadableRecord as exc:
        return {"store": "valkey_artifact", "key": key, "status": "unreadable", "reason": str(exc)}
    if not sealed_old:
        return {"store": "valkey_artifact", "key": key, "status": "current"}
    if apply:
        sealed = resealer.seal(mapping, renamed, key=key,
                               payload_context=EncryptionContext.TOOL_ARTIFACT.value)
        ttl = _ttl(redis, key)
        pipe = redis.pipeline()
        pipe.delete(key)
        pipe.hset(key, mapping=sealed)
        _restore_ttl(pipe, key, ttl)
        pipe.execute()
    return {"store": "valkey_artifact", "key": key, "status": _verb(apply, "resealed", "would_reseal")}


def _memory_renamed(memory: Dict[str, Any]) -> bool:
    """Rename the field on a memory item and in its ``metadata``; True when either held it."""
    top = rename_label(memory)
    metadata = memory.get("metadata")
    nested = rename_label(metadata) if isinstance(metadata, dict) else False
    return top or nested


def reseal_memory_item(redis: Any, key: str, resealer: Resealer, encryption_service: Any, *, apply: bool) -> Report:
    """A memory item hash (``{T}:mem:{project}:{id}``), written back through ``RedisStore.upsert``."""
    from motet.core.memory.redis_store import RedisStore
    from motet.core.types import MemoryItem

    mapping = redis.hgetall(key) or {}
    try:
        plaintext, sealed_old = resealer.open(mapping, key=key, payload_context=EncryptionContext.MEMORY.value)
        payload = _opened_json(plaintext)
    except UnreadableRecord as exc:
        return {"store": "memory", "key": key, "status": "unreadable", "reason": str(exc)}
    memory = payload.get("memory", payload) if isinstance(payload, dict) else None
    if not isinstance(memory, dict):
        return {"store": "memory", "key": key, "status": "unreadable", "reason": "not a memory payload"}
    renamed = _memory_renamed(memory)
    if not sealed_old and not renamed:
        return {"store": "memory", "key": key, "status": "current"}
    if apply:
        tenant_id, logical = _tenant_and_logical(key)
        project_id = logical.split(":")[1]
        redis.hdel(key, OLD_LABEL)
        RedisStore(redis, project_id=project_id, tenant_id=tenant_id,
                   encryption_service=encryption_service).upsert(MemoryItem(**memory))
    return {"store": "memory", "key": key,
            "status": _verb(apply, "resealed", "would_reseal") if sealed_old else _verb(apply, "renamed", "would_rename")}


def _is_memory_item(logical: str) -> bool:
    """``mem:{project}:{item id}``; an item id may hold colons (``tool_invocation:{conv}:{call}``)."""
    parts = logical.split(":")
    return len(parts) >= 3 and parts[0] == "mem" and parts[2] != "idx"


def reseal_valkey(redis: Any, resealer: Resealer, encryption_service: Any, *, apply: bool,
                  tenants: Optional[Iterable[str]] = None) -> List[Report]:
    """SCAN Valkey for sealed artifact and memory hashes."""
    only = list(tenants) if tenants else None
    reports: List[Report] = []
    for pattern in ("art:*", "mem:*"):
        for raw in scan_each_tenant(redis, pattern, platform=True, count=1000, tenant_ids=only):
            key = redis_text(raw)
            tenant_id, logical = _tenant_and_logical(key)
            if redis_text(redis.type(key)) != "hash" or not redis.hexists(key, "_envelope"):
                continue
            if logical.startswith("art:") and logical.count(":") == 1:
                reports.append(reseal_valkey_artifact(redis, key, resealer, apply=apply))
            elif _is_memory_item(logical):
                reports.append(reseal_memory_item(redis, key, resealer, encryption_service, apply=apply))
    return reports


# --- bundle state ---


def _state_parts(logical: str) -> Optional[Tuple[str, str, List[str]]]:
    """``(bundle segment, letter, rest)`` of ``bundle_state:{B}:{letter}:...``; None for another key."""
    parts = logical.split(":")
    if len(parts) < 4 or parts[0] != "bundle_state":
        return None
    return parts[1], parts[2], parts[3:]


def _moved(logical: str) -> str:
    """The project-scope name of an old project-scope value key or key set."""
    bundle, letter, rest = _state_parts(logical) or ("", "", [])
    if letter == "m":
        return ":".join(["bundle_state", bundle, "p", *rest])
    if letter == "i" and rest and rest[0] == "m":
        return ":".join(["bundle_state", bundle, "i", "p", *rest[1:]])
    return logical


def _expires_at(ttl: Optional[int]) -> Optional[float]:
    return time.time() + ttl if ttl else None


def reseal_bundle_state(redis: Any, resealer: Resealer, *, apply: bool,
                        tenants: Optional[Iterable[str]] = None) -> List[Report]:
    """Bundle state values sealed under the old AAD, and the old project scope moved to ``p``."""
    from motet.core.records import change_log

    reports: List[Report] = []
    sets: List[str] = []
    for raw in scan_each_tenant(redis, "bundle_state:*", platform=True, count=1000, tenant_ids=list(tenants) if tenants else None):
        key = redis_text(raw)
        tenant_id, logical = _tenant_and_logical(key)
        parts = _state_parts(logical)
        if parts is None:
            continue
        if parts[1] == "i":
            sets.append(key)
            continue
        value = redis.get(key)
        if value is None:
            continue
        target_logical = _moved(logical)
        target = f"{tenant_id}:{target_logical}"
        try:
            mapping = json.loads(redis_text(value))
            plaintext, sealed_old = resealer.open(mapping, key=key, payload_context=EncryptionContext.BUNDLE_STATE.value)
        except (UnreadableRecord, ValueError) as exc:
            reports.append({"store": "bundle_state", "key": key, "status": "unreadable", "reason": str(exc)})
            continue
        if not sealed_old and target == key:
            reports.append({"store": "bundle_state", "key": key, "status": "current"})
            continue
        if apply:
            sealed = json.dumps(resealer.seal(mapping, plaintext, key=target,
                                              payload_context=EncryptionContext.BUNDLE_STATE.value),
                                separators=(",", ":"))
            ttl = _ttl(redis, key)
            pipe = redis.pipeline()
            pipe.set(target, sealed, **({"ex": ttl} if ttl else {}))
            change_log.put_string(pipe, tenant_id, target_logical, sealed, family=_STATE_FAMILY,
                                  expires_at=_expires_at(ttl))
            if target != key:
                pipe.delete(key)
                change_log.delete(pipe, tenant_id, logical, family=_STATE_FAMILY, kind=change_log.KIND_STRING)
            pipe.execute()
        status = ("moved", "would_move") if target != key else ("resealed", "would_reseal")
        reports.append({"store": "bundle_state", "key": key, "status": _verb(apply, *status),
                        **({"to": target} if target != key else {})})
    for key in sets:
        tenant_id, logical = _tenant_and_logical(key)
        target_logical = _moved(logical)
        if target_logical == logical:
            continue
        target = f"{tenant_id}:{target_logical}"
        members = sorted(redis_text(m) for m in (redis.smembers(key) or set()))
        if apply:
            ttl = _ttl(redis, key)
            pipe = redis.pipeline()
            for member in members:
                pipe.sadd(target, member)
                change_log.add_member(pipe, tenant_id, target_logical, member, family=_STATE_FAMILY,
                                      expires_at=_expires_at(ttl))
                change_log.delete(pipe, tenant_id, logical, family=_STATE_FAMILY, member=member,
                                  kind=change_log.KIND_MEMBER)
            pipe.delete(key)
            _restore_ttl(pipe, target, ttl)
            pipe.execute()
        reports.append({"store": "bundle_state", "key": key, "status": _verb(apply, "moved", "would_move"),
                        "to": target, "members": len(members)})
    return reports


# --- bundle installs ---


def rename_install_targeting(redis: Any, owners: Iterable[str], *, apply: bool) -> List[Report]:
    """Every install whose targeting names ``motet_ids``: renamed to ``project_ids`` (no history entry)."""
    from motet.core.bundles import bundle_registry as registry

    reports: List[Report] = []
    for owner in sorted(set(owners)):
        for install in registry.list_installs(redis, owner):
            if OLD_LABEL + "s" not in (install.targeting or {}):
                continue
            if apply:
                def _rename(tx: Any, name: str = install.name, tenant: str = owner) -> None:
                    current = registry._tx_install(tx, tenant, name)
                    if current is None:
                        return
                    targeting = dict(current.targeting or {})
                    values = targeting.pop(OLD_LABEL + "s")
                    targeting.setdefault(NEW_LABEL + "s", values)
                    current.targeting = targeting
                    tx.put_install(name, current.model_dump())

                registry._write(redis, owner, _rename)
            reports.append({"store": "bundle_install", "key": f"{owner}/{install.name}",
                            "status": _verb(apply, "renamed", "would_rename")})
    return reports


# --- conversation owners ---


def rename_conversation_owners(redis: Any, *, apply: bool, tenants: Optional[Iterable[str]] = None) -> List[Report]:
    """``{T}:conv:owner:…`` JSON with the old field: renamed and logged (family ``conversation``)."""
    from motet.core.records import change_log

    reports: List[Report] = []
    for raw in scan_each_tenant(redis, "conv:owner:*", platform=True, count=1000, tenant_ids=list(tenants) if tenants else None):
        key = redis_text(raw)
        tenant_id, logical = _tenant_and_logical(key)
        if redis_text(redis.type(key)) != "string":
            continue
        try:
            record = json.loads(redis_text(redis.get(key) or ""))
        except ValueError:
            reports.append({"store": "conversation_owner", "key": key, "status": "unreadable", "reason": "not JSON"})
            continue
        if not isinstance(record, dict) or not rename_label(record):
            continue
        if apply:
            value = json.dumps(record, separators=(",", ":"))
            ttl = _ttl(redis, key)
            pipe = redis.pipeline()
            pipe.set(key, value, **({"ex": ttl} if ttl else {}))
            change_log.put_string(pipe, tenant_id, logical, value, family="conversation", expires_at=_expires_at(ttl))
            pipe.execute()
        reports.append({"store": "conversation_owner", "key": key, "status": _verb(apply, "renamed", "would_rename")})
    return reports


# --- search index documents ---


def _ft_info(redis: Any, name: str) -> Dict[str, Any]:
    reply = redis.execute_command("FT.INFO", name)
    return {redis_text(reply[i]): reply[i + 1] for i in range(0, len(reply) - 1, 2)}


def _index_prefixes(info: Dict[str, Any]) -> List[str]:
    definition = info.get("index_definition") or []
    pairs = {redis_text(definition[i]): definition[i + 1] for i in range(0, len(definition) - 1, 2)}
    return [redis_text(p) for p in (pairs.get("prefixes") or [])]


def rename_search_documents(redis: Any, *, apply: bool, memory_base: str, chunk_base: str,
                            tenants: Optional[Iterable[str]] = None, binary: Any = None) -> List[Report]:
    """Memory vector and chunk documents holding the old field: renamed (memory vector rows logged).

    A document holds its embedding as raw bytes, so it is read and written
    through ``binary`` (a client that returns bytes; ``redis`` when unset).
    The index itself is left to the runner's schema check, which rebuilds
    an index whose schema still names the old field.
    """
    docs = binary if binary is not None else redis
    from motet.core.records import change_log

    wanted = set(tenants) if tenants else None
    reports: List[Report] = []
    for raw in redis.execute_command("FT._LIST") or []:
        name = redis_text(raw)
        base, _, tenant_id = name.partition(":")
        if base not in (memory_base, chunk_base) or not tenant_id or (wanted is not None and tenant_id not in wanted):
            continue
        documents = 0
        for prefix in _index_prefixes(_ft_info(redis, name)):
            for doc_raw in redis.scan_iter(match=f"{prefix}*", count=1000):
                doc = redis_text(doc_raw)
                if redis_text(redis.type(doc)) != "hash" or not redis.hexists(doc, OLD_LABEL):
                    continue
                documents += 1
                if not apply:
                    continue
                mapping = {redis_text(k): v for k, v in (docs.hgetall(doc) or {}).items()}
                mapping[NEW_LABEL] = mapping.pop(OLD_LABEL)
                pipe = docs.pipeline()
                pipe.hset(doc, mapping={NEW_LABEL: mapping[NEW_LABEL]})
                pipe.hdel(doc, OLD_LABEL)
                if base == memory_base:
                    doc_tenant, doc_logical = _tenant_and_logical(doc)
                    change_log.put_hash(pipe, doc_tenant, doc_logical, mapping, family="vector")
                pipe.execute()
        if documents:
            reports.append({"store": "search_document", "key": name,
                            "status": _verb(apply, "renamed", "would_rename"), "documents": documents})
    return reports


# --- vault ---

_OLD_SCOPE, _NEW_SCOPE = "motet", "project"
_OLD_DEFAULT, _NEW_DEFAULT = "default_motet", "default"


def renamed_vault_metadata(metadata: Dict[str, str]) -> Optional[Dict[str, str]]:
    """A vault row's metadata fields in the current names, or None when they already are."""
    out = dict(metadata)
    changed = False
    if OLD_LABEL in out:
        value = out.pop(OLD_LABEL)
        out.setdefault(NEW_LABEL, _NEW_DEFAULT if value == _OLD_DEFAULT else value)
        changed = True
    if out.get("scope") == _OLD_SCOPE:
        out["scope"] = _NEW_SCOPE
        changed = True
    return out if changed else None


def rename_vault_rows(record: Any, *, apply: bool, invalidate: Callable[[str, str], None],
                      tenants: Optional[Iterable[str]] = None) -> List[Report]:
    """Vault rows whose metadata uses the old field or scope: the record row rewritten, then every copy dropped.

    The ciphertext is written back unchanged. ``invalidate(home, id)`` drops
    the Valkey copy (generation first) and announces the change, as a vault
    write does.
    """
    from motet.core.security.vault_record import VaultRow

    wanted = set(tenants) if tenants else None
    reports: List[Report] = []
    for home, credential_id in record.list_ids():
        if wanted is not None and home not in wanted:
            continue
        row = record.get(home, credential_id)
        metadata = renamed_vault_metadata(row.metadata) if row is not None else None
        if metadata is None:
            continue
        if apply:
            record.put(VaultRow(home=row.home, credential_id=row.credential_id, encrypted_data=row.encrypted_data,
                                metadata=metadata, expires_at=row.expires_at))
            invalidate(home, credential_id)
        reports.append({"store": "vault", "key": f"{home}/{credential_id}",
                        "status": _verb(apply, "renamed", "would_rename")})
    return reports


# --- task response streams ---


def delete_old_task_streams(redis: Any, *, apply: bool, tenants: Optional[Iterable[str]] = None) -> List[Report]:
    """Task response stream entries written before the rename (under the old field): deleted.

    A stream whose every entry is old is deleted; a stream with newer
    entries keeps them and loses only the old ones.
    """
    reports: List[Report] = []
    for raw in scan_each_tenant(redis, "task:*", platform=True, count=1000, tenant_ids=list(tenants) if tenants else None):
        key = redis_text(raw)
        tenant_id, logical = _tenant_and_logical(key)
        if ":response" not in logical:
            continue
        if redis_text(redis.type(key)) != "stream":
            continue
        entries = redis.xrange(key)
        old = [entry_id for entry_id, fields in entries if OLD_LABEL in {redis_text(f) for f in (fields or {})}]
        if not old:
            continue
        whole = len(old) == len(entries)
        if apply:
            if whole:
                redis.delete(key)
            else:
                redis.xdel(key, *old)
        reports.append({"store": "task_stream", "key": key,
                        "status": _verb(apply, "deleted", "would_delete") if whole
                        else _verb(apply, "trimmed", "would_trim"), "entries": len(old)})
    return reports


def install_owners(redis: Any) -> List[str]:
    """Every tenant in the catalog and every publisher that has somewhere to hold installs.

    A tenant without a Valkey of its own yet (seeded, not provisioned) has
    no installs; the platform's own tenants keep theirs in the platform's.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.distributed.plane_router import tenants_with_valkeys
    from motet.core.distributed.tenant_keys import PLATFORM_OWN_TENANTS, PLATFORM_TENANT_ID
    from motet.core.tenancy.tenant_registry import TenantRegistry

    owners = {PLATFORM_TENANT_ID, *(t.id for t in TenantRegistry().list_tenants()), *registry.publishers(redis)}
    mapped = tenants_with_valkeys()
    if mapped is not None:
        owners = {o for o in owners if o in mapped or o in PLATFORM_OWN_TENANTS}
    return sorted(owners)


def run(ctx: Any, apply: bool) -> List[Report]:
    """Every store this rename touched, in order; one report row per record looked at."""
    from motet.core.artifacts.s3_artifact_store import S3ArtifactStore
    from motet.core.data_migrations.search_index_schema import index_bases

    redis, service, tenants = ctx.redis, ctx.encryption_service, ctx.tenants
    resealer = Resealer(service)
    reports: List[Report] = []
    store = ctx.artifact_store
    if isinstance(store, S3ArtifactStore):
        for tenant_id in tenants or s3_tenants(store):
            reports.extend(reseal_s3_artifacts(store, tenant_id, resealer, apply=apply))
    reports.extend(reseal_valkey(redis, resealer, service, apply=apply, tenants=tenants))
    reports.extend(reseal_bundle_state(redis, resealer, apply=apply, tenants=tenants))
    reports.extend(rename_install_targeting(redis, tenants or install_owners(redis), apply=apply))
    reports.extend(rename_conversation_owners(redis, apply=apply, tenants=tenants))
    reports.extend(delete_old_task_streams(redis, apply=apply, tenants=tenants))
    memory_base, chunk_base = index_bases()
    reports.extend(rename_search_documents(redis, apply=apply, memory_base=memory_base, chunk_base=chunk_base,
                                           tenants=tenants, binary=ctx.redis_binary))
    if ctx.vault_record is not None:
        vault = ctx.vault_service

        def _invalidate(home: str, credential_id: str) -> None:
            if not vault._invalidate_row_retrying(home, credential_id):
                raise RuntimeError(f"Valkey refused to drop the vault copy of {home}/{credential_id}")
            vault._announce_change(home, credential_id, "stored")

        reports.extend(rename_vault_rows(ctx.vault_record, apply=apply, invalidate=_invalidate, tenants=tenants))
    return reports


def _migration() -> Any:
    from motet.core.data_migrations.base import DataMigration

    return DataMigration(
        id="0001_project_label",
        description="Reseal and rename data stored under the motet_id label as project_id",
        run=run,
    )


MIGRATION = _migration()
