"""
Motet - Stored-data migrations: search index schema drift

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    Compares each tenant's memory vector index (``imf_memory_vectors_idx:{T}``)
    and artifact chunk index (``artifact_chunks:{T}``) with the schema the
    code would create, by attribute name and type. An index that differs is
    dropped without its documents (``FT.DROPINDEX`` with no ``DD``) and
    created again with the current schema, at the vector dimension it had,
    so Valkey re-indexes the hashes already under its prefix. Nothing is
    re-embedded and nothing is read from Postgres: the hashes are the
    documents (memory vector rows are also in the change log).

    The stored-data migration runner calls ``check_search_indexes`` on every
    run (after any pending migration), so a field added to an index schema
    reaches every tenant's index on the next deploy. It is not a recorded
    migration: the comparison is the record.

Dependencies:
    - motet.core.memory.valkey_vector_store: the memory index's current schema
    - motet.core.rag.repository: the chunk index's current schema
    - motet.core.utils.redis_decode: FT.INFO replies as text

Usage:
    from motet.core.data_migrations.search_index_schema import check_search_indexes

    reports = check_search_indexes(redis, apply=False)   # what has drifted
    reports = check_search_indexes(redis, apply=True)    # rebuild what has

Notes:
    - Only indexes that exist are checked; creating a missing one is the
      platform's boot and tenant provision (``ensure_tenant_search_indexes``).
    - An index is missing between its drop and its creation: a search in
      that window fails as ``SearchIndexNotProvisioned``.
    - With a tenant list, each listed tenant's indexes are listed on that
      tenant's own Valkey (``FT._LIST`` there), so the check reaches no
      other tenant's Valkey, a sleeping one included.
    - ``schema_fingerprint`` names the code's index schemas in one string:
      the runner records it, and a tenant that slept through a run with a
      new fingerprint is recorded as needing the check.
    - ``log_drift`` is what the platform's boot uses: it logs
      ``search_index_schema_drift`` for each drifted index and changes
      nothing.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import structlog

from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

Report = Dict[str, Any]
# (base, tenant, dim) -> FT.CREATE arguments of the current schema
Definition = Callable[[str, str, int], List[Any]]

_FLAGS = {"SORTABLE", "UNF", "NOINDEX", "CASESENSITIVE", "NOSTEM", "WITHSUFFIXTRIE", "INDEXEMPTY", "INDEXMISSING"}
_VALUED = {"SEPARATOR", "WEIGHT", "PHONETIC", "AS"}


def schema_of_create_args(args: List[Any]) -> Dict[str, str]:
    """Attribute name -> type (``TAG``, ``NUMERIC``, ``TEXT``, ``VECTOR``) from FT.CREATE arguments."""
    tokens = [str(a) for a in args]
    i = tokens.index("SCHEMA") + 1
    schema: Dict[str, str] = {}
    while i < len(tokens):
        name, kind = tokens[i], tokens[i + 1].upper()
        schema[name] = kind
        i += 2
        if kind == "VECTOR":
            i += 2 + int(tokens[i + 1])  # algorithm, count, then that many arguments
            continue
        while i < len(tokens) and tokens[i].upper() in _FLAGS | _VALUED:
            i += 2 if tokens[i].upper() in _VALUED else 1
    return schema


def _pairs(reply: Any) -> Dict[str, Any]:
    items = list(reply or [])
    return {redis_text(items[i]): items[i + 1] for i in range(0, len(items) - 1, 2)
            if isinstance(items[i], (str, bytes))}


def _dim(value: Any) -> Optional[int]:
    """The ``dim`` / ``dimensions`` of a VECTOR attribute's FT.INFO description, searched recursively."""
    if isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            if isinstance(item, (str, bytes)) and redis_text(item).lower() in ("dim", "dimensions") \
                    and i + 1 < len(value):
                return int(redis_text(value[i + 1]))
            found = _dim(item)
            if found is not None:
                return found
    return None


def live_schema(redis: Any, name: str) -> Tuple[Dict[str, str], Optional[int]]:
    """``(attribute -> type, vector dimension)`` of a live index, from FT.INFO."""
    info = _pairs(redis.execute_command("FT.INFO", name))
    schema: Dict[str, str] = {}
    dim: Optional[int] = None
    for attribute in info.get("attributes") or []:
        fields = _pairs(attribute)
        attr = redis_text(fields.get("identifier") or fields.get("attribute") or "")
        schema[attr] = redis_text(fields.get("type") or "").upper()
        if schema[attr] == "VECTOR":
            dim = _dim(attribute)
    return schema, dim


def live_dimension(redis: Any, name: str) -> Optional[int]:
    """The vector dimension of a live index, or None when the index cannot be read (its caller recreates it)."""
    try:
        _schema, dim = live_schema(redis, name)
    except Exception as exc:  # noqa: BLE001 - an index that cannot be read has no dimension
        logger.warning("search_index_unreadable", index=name, error=str(exc), error_type=type(exc).__name__)
        return None
    return dim


def drift_of(live: Dict[str, str], current: Dict[str, str]) -> Dict[str, List[str]]:
    """What differs between a live schema and the current one; empty when nothing does."""
    drift: Dict[str, List[str]] = {}
    missing = sorted(set(current) - set(live))
    extra = sorted(set(live) - set(current))
    retyped = sorted(a for a in set(live) & set(current) if live[a] != current[a])
    if missing:
        drift["missing"] = missing
    if extra:
        drift["extra"] = extra
    if retyped:
        drift["retyped"] = [f"{a}:{live[a]}->{current[a]}" for a in retyped]
    return drift


def index_bases() -> Tuple[str, str]:
    """``(memory vector index base, artifact chunk index base)`` as this stack names them."""
    from motet.core.memory.valkey_vector_store import ValkeyVectorStore
    from motet.core.rag.repository import ArtifactChunkRepository

    memory_base = ValkeyVectorStore(embedding_fn=lambda _text: [0.0], embedding_dim=1)._index_name
    return memory_base, ArtifactChunkRepository.index_name("").rstrip(":")


def current_definition(memory_base: str, chunk_base: str) -> Definition:
    """The code's FT.CREATE arguments for a tenant's memory or chunk index at ``dim``."""

    def _definition(base: str, tenant_id: str, dim: int) -> List[Any]:
        if base == memory_base:
            from motet.core.memory.valkey_vector_store import ValkeyVectorStore

            store = ValkeyVectorStore(embedding_fn=lambda _text: [0.0] * dim, embedding_dim=dim)
            return store.tenant_index_create_args(tenant_id)
        from motet.core.rag.repository import ArtifactChunkRepository

        repository = ArtifactChunkRepository(embedding_dim=dim)
        return repository.create_index_args(tenant_id=tenant_id, index_name=repository.index_name(tenant_id))

    return _definition


def _index_names(redis: Any, wanted: Optional[set], bases: Tuple[str, str]) -> List[str]:
    """Every index name to check: ``FT._LIST`` on every instance, or on each wanted tenant's own Valkey.

    A routing client sends a bare ``FT._LIST`` to every Valkey it has
    reached, a sleeping tenant's included; with a tenant list it is sent to
    those tenants' Valkeys only. A plain client (one instance) lists once.
    """
    router = getattr(redis, "_router", None)
    if wanted is None or router is None:
        return sorted(redis_text(n) for n in (redis.execute_command("FT._LIST") or []))
    from motet.core.valkey_gateway.planes import INDEX, PLATFORM_PLANE, TENANT, Plane, tenant_segment

    names: set = set()
    seen: set = set()
    for tenant_id in sorted(wanted):
        # The platform's own tenants (``platform``, the shared discovery identity) keep their indexes on its Valkey.
        plane = Plane(TENANT, tenant_id) if tenant_segment(tenant_id) else PLATFORM_PLANE
        client = router.client_for("FT._LIST", INDEX, [plane])
        if id(client) in seen:
            continue
        seen.add(id(client))
        names.update(redis_text(n) for n in (client.execute_command("FT._LIST") or []))
    return sorted(names)


def schema_fingerprint(bases: Optional[Tuple[str, str]] = None, definition: Optional[Definition] = None) -> str:
    """One string naming the code's memory and chunk index schemas (attribute names and types)."""
    import hashlib
    import json

    memory_base, chunk_base = bases or index_bases()
    definition = definition or current_definition(memory_base, chunk_base)
    schemas = {base: schema_of_create_args(definition(base, "fingerprint", 8)) for base in (memory_base, chunk_base)}
    return hashlib.sha256(json.dumps(schemas, sort_keys=True).encode()).hexdigest()[:16]


def check_search_indexes(
    redis: Any,
    *,
    apply: bool,
    tenants: Optional[Iterable[str]] = None,
    bases: Optional[Tuple[str, str]] = None,
    definition: Optional[Definition] = None,
) -> List[Report]:
    """Every tenant memory and chunk index compared with the current schema; rebuilt on drift when ``apply``."""
    memory_base, chunk_base = bases or index_bases()
    definition = definition or current_definition(memory_base, chunk_base)
    wanted = set(tenants) if tenants else None
    reports: List[Report] = []
    for raw in _index_names(redis, wanted, (memory_base, chunk_base)):
        base, _, tenant_id = raw.partition(":")
        if base not in (memory_base, chunk_base) or not tenant_id or (wanted is not None and tenant_id not in wanted):
            continue
        live, dim = live_schema(redis, raw)
        if dim is None:
            reports.append({"store": "search_index", "key": raw, "status": "unreadable",
                            "reason": "FT.INFO names no vector dimension"})
            continue
        args = definition(base, tenant_id, dim)
        drift = drift_of(live, schema_of_create_args(args))
        if not drift:
            reports.append({"store": "search_index", "key": raw, "status": "current"})
            continue
        if apply:
            redis.execute_command("FT.DROPINDEX", raw)
            redis.execute_command(*args)
            logger.info("search_index_rebuilt", index=raw, dim=dim, **drift)
        reports.append({"store": "search_index", "key": raw, "status": "rebuilt" if apply else "would_rebuild",
                        **{k: ",".join(v) for k, v in drift.items()}})
    return reports


def log_drift(redis: Any, tenants: Iterable[str]) -> None:
    """Log ``search_index_schema_drift`` (error) for each of ``tenants``' indexes that differs; change nothing."""
    try:
        for row in check_search_indexes(redis, apply=False, tenants=list(tenants)):
            if row["status"] == "would_rebuild":
                logger.error("search_index_schema_drift", index=row["key"],
                             **{k: row[k] for k in ("missing", "extra", "retyped") if k in row},
                             note="the next stored-data migration run rebuilds it")
    except Exception as e:
        logger.error("search_index_schema_drift_check_failed", error=str(e), error_type=type(e).__name__,
                     exc_info=True)


__all__ = ["check_search_indexes", "drift_of", "live_schema", "log_drift", "schema_of_create_args"]
