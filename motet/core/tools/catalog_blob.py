"""
Motet - Platform discovery catalog blob

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    The platform discovery catalog (every ``origin: platform`` entry with
    its keyword fields and its float32 vector) as one versioned blob.
    The platform builds it from its catalog (``motet:fd:*`` and the
    platform manifest) whenever that catalog changes, stores it under
    ``motet:fd_blob:data`` with its version in ``motet:fd_blob:current``
    (one transaction), and every tenant holds a copy (``{tenant}:fd_blob``
    and ``{tenant}:fd_blob:version``, through ``tenancy.platform_copies``,
    whose reconcile repairs a copy that is behind) so a tenant's seats read
    only their tenant's keys. A seat loads the copy once per
    version and searches its vectors in memory (exact cosine); the
    tenant's own tools stay in the tenant's search index. The blob also
    carries the command and tool descriptors of the platform catalog's live
    bundle sources (``sources``), which a tenant's bundle seats register
    proxies from, so no seat reads the platform's source intents.

    The version is a digest of the content (embedding model, entries and
    vectors, bundle source descriptors), so an unchanged catalog
    republished by a restart is the same version and no tenant copy is
    rewritten.

Dependencies:
    - motet.core.distributed.redis_manager: the binary Valkey clients (the blob is bytes)
    - motet.core.distributed.tenant_keys: product and tenant key helpers
    - numpy (search only, imported where used): the in-memory cosine; the
      platform builds and copies the blob without it

Usage:
    from motet.core.tools.catalog_blob import copy_blob_to_tenants, load_tenant_blob, prepare_platform_blob

    prepared = prepare_platform_blob()                                   # platform: build and store
    copy_blob_to_tenants(["acme"])                                       # its copy in a tenant
    version, blob = load_tenant_blob("acme")                             # seat: the tenant's copy
    hits = blob.search(query_vector, 60)       # [(doc_id, cosine distance), ...] nearest first

Notes:
    - Wire format: ``FDB1``, a 4-byte big-endian header length, the gzipped
      JSON header (version, embedding model, dimension, runtime version,
      ids, entries, sources), then the vectors as raw float32, row after row.
    - The platform keeps one blob, the current one.
    - Distances are cosine distances (1 - cosine similarity), the metric
      the tenant index answers in, so the two vector halves merge by
      distance.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import struct
from array import array
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import structlog

from motet.core.distributed.tenant_keys import product_key
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

REDIS_CLIENT_ID = "function_discovery_blob"
MAGIC = b"FDB1"
PLATFORM_FD_PREFIX = "motet:fd:"
PLATFORM_MANIFEST_KEY = "motet:function_discovery:manifest"
_EMBEDDING_FIELD = "embedding"
BUNDLE_SOURCE_PREFIX = "bundle:"


# The platform's current blob and its version, written together; tenants hold copies (``platform_copies``).
PLATFORM_BLOB_KEY = product_key("fd_blob:data")
PLATFORM_BLOB_CURRENT_KEY = product_key("fd_blob:current")


def tenant_blob_key(tenant_id: str) -> str:
    """A tenant's copy of the current blob (``{tenant}:fd_blob``)."""
    from motet.core.tenancy.platform_copies import copy_key

    return copy_key(tenant_id, PLATFORM_BLOB_KEY)


def tenant_blob_version_key(tenant_id: str) -> str:
    """The version of a tenant's copy (``{tenant}:fd_blob:version``), written in the same transaction, last."""
    from motet.core.tenancy.platform_copies import copy_key

    return copy_key(tenant_id, PLATFORM_BLOB_CURRENT_KEY)


@dataclass
class CatalogBlob:
    """The platform catalog: entries, their ids in vector order, and the vectors (float32, row-major)."""

    version: str
    embedding_model: str
    dim: int
    ids: List[str]
    entries: Dict[str, Dict[str, Any]]
    vectors: bytes
    runtime_version: str = ""
    # Live bundle sources of the platform catalog: source id -> its command and tool descriptors.
    sources: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    _matrix: Any = field(default=None, repr=False, compare=False)

    def search(self, query_vector: Sequence[float], n_results: int) -> List[Tuple[str, float]]:
        """The ``n_results`` nearest entries to ``query_vector`` by cosine distance, nearest first."""
        import numpy as np

        if not self.ids or n_results <= 0:
            return []
        matrix = self._normalized()
        query = np.asarray(query_vector, dtype=np.float32)
        norm = float(np.linalg.norm(query))
        if norm == 0.0:
            return []
        scores = matrix @ (query / norm)
        count = min(int(n_results), len(self.ids))
        top = np.argpartition(-scores, count - 1)[:count]
        top = top[np.argsort(-scores[top], kind="stable")]
        return [(self.ids[int(i)], float(1.0 - scores[int(i)])) for i in top]

    def _normalized(self) -> Any:
        import numpy as np

        if self._matrix is None:
            matrix = np.frombuffer(self.vectors, dtype=np.float32).reshape(len(self.ids), self.dim)
            norms = np.linalg.norm(matrix, axis=1, keepdims=True)
            self._matrix = matrix / np.where(norms == 0.0, 1.0, norms)
        return self._matrix


def encode_blob(blob: CatalogBlob) -> bytes:
    """``blob`` in the wire format (see the module notes)."""
    header = gzip.compress(json.dumps({
        "version": blob.version, "embedding_model": blob.embedding_model, "dim": blob.dim,
        "runtime_version": blob.runtime_version, "ids": blob.ids, "entries": blob.entries, "sources": blob.sources,
    }, sort_keys=True).encode("utf-8"), compresslevel=6)
    return MAGIC + struct.pack(">I", len(header)) + header + blob.vectors


def decode_blob(raw: Any) -> CatalogBlob:
    """The inverse of ``encode_blob``; ``ValueError`` when ``raw`` is not a blob."""
    data = bytes(raw or b"")
    if data[:4] != MAGIC or len(data) < 8:
        raise ValueError("not a discovery catalog blob")
    (length,) = struct.unpack(">I", data[4:8])
    header = json.loads(gzip.decompress(data[8:8 + length]).decode("utf-8"))
    vectors = data[8 + length:]
    ids = [str(i) for i in header.get("ids") or []]
    dim = int(header.get("dim") or 0)
    if len(vectors) != len(ids) * dim * 4:
        raise ValueError(f"blob {header.get('version')!r}: {len(vectors)} vector bytes for {len(ids)} x {dim}")
    return CatalogBlob(version=str(header["version"]), embedding_model=str(header.get("embedding_model") or ""),
                       dim=dim, ids=ids, entries=dict(header.get("entries") or {}), vectors=vectors,
                       runtime_version=str(header.get("runtime_version") or ""),
                       sources={str(k): list(v or []) for k, v in dict(header.get("sources") or {}).items()})


def _binary_client() -> Any:
    from motet.core.distributed.redis_manager import get_sync_binary_redis_client

    return get_sync_binary_redis_client(REDIS_CLIENT_ID)


def build_platform_blob(redis_client: Optional[Any] = None) -> Optional[CatalogBlob]:
    """The blob of the platform catalog now in Valkey; None when there is no platform catalog."""
    from motet import __version__
    from .function_discovery_vector_store import FunctionDiscoveryVectorStore

    client = redis_client if redis_client is not None else _binary_client()
    manifest = FunctionDiscoveryVectorStore._decode_manifest(client.get(PLATFORM_MANIFEST_KEY))
    if not manifest:
        return None
    entries = {doc_id: {**dict(entry), "origin": "platform"}
               for doc_id, entry in dict(manifest.get("id_to_entry") or {}).items()}
    dim = 0
    ids: List[str] = []
    rows = array("f")
    pipe = client.pipeline(transaction=False)
    ordered = sorted(entries)
    for doc_id in ordered:
        pipe.hget(f"{PLATFORM_FD_PREFIX}{doc_id}", _EMBEDDING_FIELD)
    for doc_id, raw in zip(ordered, pipe.execute()):
        if not raw:
            logger.warning("catalog_blob_entry_without_vector", doc_id=doc_id)
            entries.pop(doc_id, None)
            continue
        vector = array("f")
        vector.frombytes(bytes(raw))
        if dim and len(vector) != dim:
            raise ValueError(f"platform catalog doc {doc_id!r} has {len(vector)} dimensions, not {dim}")
        dim = dim or len(vector)
        ids.append(doc_id)
        rows.extend(vector)
    vectors = rows.tobytes()
    model = str(manifest.get("embedding_model") or "")
    sources = platform_bundle_sources()
    digest = hashlib.sha256()
    digest.update(model.encode("utf-8"))
    digest.update(json.dumps({"ids": ids, "entries": entries, "sources": sources}, sort_keys=True).encode("utf-8"))
    digest.update(vectors)
    return CatalogBlob(version=digest.hexdigest()[:24], embedding_model=model, dim=dim, ids=ids,
                       entries={doc_id: entries[doc_id] for doc_id in ids}, vectors=vectors,
                       runtime_version=str(__version__), sources=sources)


def platform_bundle_sources() -> Dict[str, List[Dict[str, Any]]]:
    """The platform catalog's live bundle sources (``bundle:<id>``) and their command and tool descriptors."""
    from .catalog_publisher import live_source_intents

    return {
        sid: [d for d in (intent.get("descriptors") or [])
              if isinstance(d, dict) and str(d.get("kind") or "") in ("command", "tool")]
        for sid, intent in sorted(live_source_intents(None).items())
        if sid.startswith(BUNDLE_SOURCE_PREFIX)
    }


def current_platform_version(redis_client: Optional[Any] = None) -> str:
    """The version ``motet:fd_blob:current`` names, or ""."""
    client = redis_client if redis_client is not None else _binary_client()
    return redis_text(client.get(PLATFORM_BLOB_CURRENT_KEY))


def tenant_copy_version(tenant_id: str, *, redis_client: Optional[Any] = None) -> str:
    """The version of ``tenant_id``'s copy of the blob, or ""."""
    client = redis_client if redis_client is not None else _binary_client()
    return redis_text(client.get(tenant_blob_version_key(tenant_id)))


def copy_blob_to_tenants(tenant_ids: Optional[Iterable[str]] = None, *, redis_client: Optional[Any] = None) -> int:
    """Copy the platform's current blob into each tenant (default every tenant), the copy and its version as one."""
    from motet.core.tenancy.platform_copies import copy_platform_keys

    return copy_platform_keys([PLATFORM_BLOB_KEY, PLATFORM_BLOB_CURRENT_KEY], redis=redis_client,
                              tenant_ids=tenant_ids)


@dataclass
class PreparedBlob:
    """A built blob and its wire bytes, ready to copy into tenants."""

    blob: CatalogBlob
    encoded: bytes

    @property
    def version(self) -> str:
        return self.blob.version


def prepare_platform_blob(*, redis_client: Optional[Any] = None) -> Optional[PreparedBlob]:
    """Build the platform blob and store it as the current version when it is new; None with no platform catalog."""
    client = redis_client if redis_client is not None else _binary_client()
    blob = build_platform_blob(client)
    if blob is None:
        logger.warning("catalog_blob_no_platform_catalog")
        return None
    prepared = PreparedBlob(blob, encode_blob(blob))
    if current_platform_version(client) != blob.version:
        pipe = client.pipeline(transaction=True)
        pipe.set(PLATFORM_BLOB_KEY, prepared.encoded)
        pipe.set(PLATFORM_BLOB_CURRENT_KEY, blob.version)
        pipe.execute()
        logger.info("catalog_blob_published", version=blob.version, entries=len(blob.ids), dim=blob.dim,
                    bytes=len(prepared.encoded), runtime_version=blob.runtime_version)
    return prepared


def load_tenant_blob(tenant_id: str, *, known_version: str = "", redis_client: Optional[Any] = None
                     ) -> Tuple[str, Optional[CatalogBlob]]:
    """``(version, blob)`` of ``tenant_id``'s copy; the blob is None when absent or already ``known_version``."""
    from motet.core.distributed.redis_manager import get_portal_redis_client

    client = redis_client if redis_client is not None else get_portal_redis_client(REDIS_CLIENT_ID, binary=True)
    version = redis_text(client.get(tenant_blob_version_key(tenant_id)))
    if not version or version == known_version:
        return version, None
    raw = client.get(tenant_blob_key(tenant_id))
    if not raw:
        return "", None
    blob = decode_blob(raw)
    logger.info("catalog_blob_loaded", tenant_id=tenant_id, version=blob.version, entries=len(blob.ids))
    return blob.version, blob


__all__ = [
    "CatalogBlob", "PLATFORM_BLOB_CURRENT_KEY", "PLATFORM_BLOB_KEY", "PreparedBlob", "build_platform_blob",
    "copy_blob_to_tenants", "current_platform_version", "decode_blob", "encode_blob", "load_tenant_blob",
    "platform_bundle_sources", "prepare_platform_blob", "tenant_blob_key", "tenant_blob_version_key",
    "tenant_copy_version",
]
