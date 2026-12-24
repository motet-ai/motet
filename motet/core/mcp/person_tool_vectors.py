"""
Motet - Vectors of the tools a person's own MCP server adds

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    A person's own MCP server can list a tool its service's stored list
    lacks (an *added* tool, kept in that person's view:
    ``motet.core.mcp.tool_lists``). The tool search ranks an added tool
    beside the organization's catalog, so it needs the tool's embedding.
    This module keeps those embeddings, shared by content:

    - ``added_tool_text`` builds the text embedded for an added tool exactly
      as the catalog builds a registered MCP tool's
      (``fd_indexing.tool_embedded_text`` over the canonical name, the
      description, the keywords the worker infers for an MCP tool, and the
      parameters);
    - ``content_hash`` is the catalog's digest of that text with the
      embedding model and its dimension
      (``catalog_publisher.embedding_input_hash``: SHA-256 of the canonical
      JSON of the three);
    - ``ensure_vectors`` reads which hashes the project already holds,
      embeds only the missing texts as documents (requests of at most
      ``EMBED_BATCH`` texts) and stores each under the keyed vector
      transform (``retrieval.vector_transform``, surface ``tool``);
    - ``load_vectors`` reads stored vectors back for the search.

    One hash per tenant and project, ``{tenant}:mcp:tool_vectors:{project}``:
    field the content hash, value ``{vt}:{dv}:{base64}``: the transform
    version, the tenant's key version the transform derives from (the
    derivation version) and the base64 of the transformed vector's FLOAT32
    bytes. A vendor's tool has
    the same text for everyone, so the first person in a project whose
    server lists it pays for the embedding and everyone after reuses it.
    Sharing stops at the project because the transform's key is derived per
    project and surface: a vector stored for one project is not comparable
    in another. A value written under another transform version or another
    derivation version is a miss and is embedded and written again; an
    emergency rotation's re-key step (``motet.core.retrieval.rekey``) moves
    every value to the new derivation version first.

Dependencies:
    - motet.core.tools.fd_indexing: tool_embedded_text, a tool's embedded text
    - motet.core.tools.catalog_publisher: embedding_input_hash, the content digest
    - motet.core.workers.mcp_watcher: the keywords inferred for an MCP tool
    - motet.core.retrieval.vector_transform: the keyed transform and its version
    - motet.core.workers.tasks: the worker's embedding service (its cached context)
    - motet.core.distributed.redis_manager: the tenant's Valkey

Usage:
    from motet.core.mcp.person_tool_vectors import added_tool_text, content_hash, ensure_vectors

    embed_batch, model, dim = worker_embedding()
    text = added_tool_text("github", tool)
    digest = content_hash(text, model=model, dim=dim)
    ensure_vectors("acme", "default", {digest: text}, embed_batch=embed_batch, dim=dim)
    vectors = load_vectors("acme", "default", [digest], dim=dim)   # {digest: transformed vector}

Notes:
    - A person's tool listing is tenant text: no key holds the embedding
      model's own vector of it, and the view seals the listing itself
      (``tool_lists``).
    - The value is text (base64), since the tenant's sync Valkey client
      decodes replies.
    - Nothing here removes a vector: one is a few kilobytes, shared by
      everyone whose server lists the same tool, and a later listing of the
      same text reuses it.
"""

from __future__ import annotations

import base64
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import structlog

from motet.core.distributed.valkey_search import float32_bytes, float32_values

logger = structlog.get_logger(__name__)

#: Texts per embedding request (the embedding service's own request size).
EMBED_BATCH = 8
REDIS_CLIENT_ID = "mcp_tool_vectors"

EmbedBatch = Callable[[List[str]], List[Sequence[float]]]


def tool_vectors_key(tenant_id: str, project_id: Optional[str]) -> str:
    """``{tenant}:mcp:tool_vectors:{project}``: one project's vectors of added tools, by content hash."""
    from motet.core.distributed.tenant_keys import normalize_tenant_id
    from motet.core.mcp.tool_lists import DEFAULT_PROJECT

    owner = normalize_tenant_id(tenant_id)
    if not owner:
        raise ValueError("tool vectors are a tenant's: no tenant")
    return f"{owner}:mcp:tool_vectors:{str(project_id or '').strip() or DEFAULT_PROJECT}"


def added_tool_keywords(service_id: str, tool: Dict[str, Any]) -> List[str]:
    """The keywords a worker infers for this MCP tool when it registers one."""
    from motet.core.workers.mcp_watcher import _infer_mcp_tool_capabilities

    keywords, _data_types = _infer_mcp_tool_capabilities(
        service_id, str(tool.get("name") or ""), str(tool.get("description") or ""))
    return list(keywords)


def added_tool_text(service_id: str, tool: Dict[str, Any]) -> str:
    """The text embedded for ``tool`` (as MCP spells it) of ``service_id``: what the catalog embeds for the same tool."""
    from motet.core.tools.fd_indexing import tool_embedded_text

    return tool_embedded_text(
        f"mcp.{service_id}.{tool.get('name')}", description=str(tool.get("description") or ""),
        keywords=added_tool_keywords(service_id, tool), tool_schema=tool,
    )


def content_hash(text: str, *, model: str, dim: int) -> str:
    """The digest a vector is kept under: the embedded text, the embedding model and its dimension."""
    from motet.core.tools.catalog_publisher import embedding_input_hash

    return embedding_input_hash(text, model=model, dim=dim)


def worker_embedding() -> Tuple[EmbedBatch, str, int]:
    """This worker's document embedding (a batch call), its model and its dimension.

    The embedding service is the one the worker's context holds (what its
    discovery and memory stores embed with). Raises when this process has
    none.
    """
    from motet.core.config import get_config
    from motet.core.workers.tasks import get_usable_cached_worker_context

    context = get_usable_cached_worker_context() or {}
    service = context.get("embedding_service")
    if service is None:
        raise RuntimeError("this process has no embedding service: a person's added tools cannot be embedded")
    return (lambda texts: service.embed_batch(list(texts), kind="document"),
            str(get_config().embedding_model), int(service.get_embedding_dimension()))


def _transform(tenant_id: str, project_id: Optional[str], dim: int, encryption_service: Any) -> Any:
    from motet.core.mcp.tool_lists import DEFAULT_PROJECT
    from motet.core.retrieval.vector_transform import SURFACE_TOOL, transform_for

    return transform_for(encryption_service, tenant_id, project_id=str(project_id or "").strip() or DEFAULT_PROJECT,
                         surface=SURFACE_TOOL, dim=dim)


def transformed_query(vector: Sequence[float], *, tenant_id: str, project_id: Optional[str],
                      encryption_service: Any = None) -> List[float]:
    """A question's vector in the space this project's tool vectors are stored in."""
    return list(_transform(tenant_id, project_id, len(vector), encryption_service).apply(vector))


def encode_value(vector: Sequence[float], derivation_version: int) -> str:
    """A stored value: ``{vt}:{dv}:{base64 of the FLOAT32 bytes}``."""
    from motet.core.retrieval.vector_transform import VECTOR_TRANSFORM_VERSION

    packed = float32_bytes(vector)
    return f"{VECTOR_TRANSFORM_VERSION}:{int(derivation_version)}:{base64.b64encode(packed).decode('ascii')}"


def decode_value(raw: Any) -> Optional[Tuple[int, List[float]]]:
    """``(derivation version, vector)`` of a stored value; None for a missing one or another transform version."""
    from motet.core.retrieval.vector_transform import VECTOR_TRANSFORM_VERSION

    if raw is None:
        return None
    text = raw.decode("ascii", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    parts = text.split(":", 2)
    if len(parts) != 3 or parts[0] != str(VECTOR_TRANSFORM_VERSION) or not parts[1].isdigit() or not parts[2]:
        return None
    try:
        return int(parts[1]), float32_values(base64.b64decode(parts[2], validate=True))
    except ValueError:
        return None


def _decoded(raw: Any, dim: int, derivation_version: int) -> Optional[List[float]]:
    """A stored value as a vector; None for a missing one, another transform or derivation version, or another
    dimension."""
    found = decode_value(raw)
    if found is None or found[0] != derivation_version or len(found[1]) != dim:
        return None
    return found[1]


def _derivation_version(tenant_id: str, encryption_service: Any) -> int:
    if encryption_service is None:
        from motet.core.security.encryption_service import get_encryption_service

        encryption_service = get_encryption_service()
    return int(encryption_service.derivation_key(tenant_id)[0])


def _client(redis_client: Any) -> Any:
    if redis_client is not None:
        return redis_client
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client(REDIS_CLIENT_ID)


def load_vectors(tenant_id: str, project_id: Optional[str], hashes: Iterable[str], *, dim: int,
                 redis_client: Any = None, encryption_service: Any = None) -> Dict[str, List[float]]:
    """The stored (transformed) vectors of ``hashes`` in this project under the tenant's derivation version, one
    read; a hash with none is left out."""
    wanted = [h for h in dict.fromkeys(str(h) for h in hashes) if h]
    if not wanted:
        return {}
    version = _derivation_version(tenant_id, encryption_service)
    found = _client(redis_client).hmget(tool_vectors_key(tenant_id, project_id), *wanted)
    out: Dict[str, List[float]] = {}
    for digest, raw in zip(wanted, found or []):
        vector = _decoded(raw, dim, version)
        if vector is not None:
            out[digest] = vector
    return out


def ensure_vectors(tenant_id: str, project_id: Optional[str], texts_by_hash: Dict[str, str], *,
                   embed_batch: EmbedBatch, dim: int, encryption_service: Any = None,
                   redis_client: Any = None) -> int:
    """Store a vector for every hash of ``texts_by_hash`` this project lacks; how many texts were embedded.

    One read for what exists, then the missing texts embedded as documents
    in requests of at most ``EMBED_BATCH``, transformed and written in one
    command. Raises when the embedding or the write fails: nothing partial
    is recorded as done.
    """
    if not texts_by_hash:
        return 0
    client = _client(redis_client)
    key = tool_vectors_key(tenant_id, project_id)
    held = load_vectors(tenant_id, project_id, texts_by_hash, dim=dim, redis_client=client,
                        encryption_service=encryption_service)
    missing = [digest for digest in texts_by_hash if digest not in held]
    if not missing:
        return 0
    transform = _transform(tenant_id, project_id, dim, encryption_service)
    stored: Dict[str, str] = {}
    for start in range(0, len(missing), EMBED_BATCH):
        batch = missing[start:start + EMBED_BATCH]
        vectors = embed_batch([texts_by_hash[digest] for digest in batch])
        if len(vectors) != len(batch):
            raise RuntimeError(f"the embedding service answered {len(vectors)} vectors for {len(batch)} texts")
        for digest, vector in zip(batch, vectors):
            values = vector.tolist() if hasattr(vector, "tolist") else list(vector)
            stored[digest] = encode_value(transform.apply(values), transform.derivation_version)
    client.hset(key, mapping=stored)
    logger.info("mcp_tool_vectors_stored", key=key, embedded=len(stored), reused=len(held))
    return len(stored)


__all__ = ["EMBED_BATCH", "added_tool_keywords", "added_tool_text", "content_hash", "decode_value", "encode_value",
           "ensure_vectors", "load_vectors", "tool_vectors_key", "transformed_query", "worker_embedding"]
