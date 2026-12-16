"""
Motet - Artifact listing indexes

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    The sorted sets both artifact stores (Redis and S3) list from: one
    rule for which sets an artifact is in, which set a listing reads, and
    how a page is read from it. Every set is a tenant's key
    (``{T}:idx:art:tenant:{T}{suffix}``), its members artifact ids scored by
    creation time:

    - ``""``: every artifact of the tenant
    - ``:kind:{K}``: every artifact of a kind
    - ``:source:{S}:kind:{K}``: what was derived from one artifact
    - ``:conversation:{C}:kind:{K}``: what one conversation made
    - ``:project:{P}:kind:{K}``: a project's artifacts of a kind
    - ``:project:{P}:principal:{U}`` and ``…:principal:{U}:kind:{K}``: one
      person's artifacts in a project, all kinds or one kind
    - ``:project:{P}:shared``: a project's files shared with it
      (``shared_suffix``), written by the stores' ``set_project_share``

    A listing reads the narrowest set its filters name, so one person's
    files are found whatever everyone else stored.

Dependencies:
    - motet.core.distributed.tenant_keys: decode_redis_id

Usage:
    from motet.core.artifacts.indexes import index_suffixes, read_index_page, read_suffix

    for suffix in index_suffixes(kind="user_upload", principal_id="u-1", project_id="default"):
        redis.zadd(index_key(tenant_id, suffix), {artifact_id: created_at})
    metas = read_index_page(redis, index_key(tenant_id, read_suffix(kind="user_upload", principal_id="u-1",
                                                                      project_id="default")),
                            offset=0, limit=50, load=load_meta, gone=is_gone)

Notes:
    - Index keys never expire. An artifact that expired leaves its id in
      the sets; ``read_index_page`` removes it from the set it reads when
      the artifact is gone, and reads on so the page stays full.
    - The person and project sets hold only artifacts stored with a
      project (and, for the person sets, an owner). A listing without a
      project reads the tenant's kind set and filters, as artifacts stored
      without a project (bundle packages, a bundle's own files) are found.
"""

from __future__ import annotations

from typing import Any, Callable, List, Optional

from motet.core.distributed.tenant_keys import decode_redis_id


def _text(value: Any) -> str:
    return str(getattr(value, "value", value) or "")


def index_suffixes(*, kind: Any = None, source_artifact_id: Optional[str] = None,
                   conversation_id: Optional[str] = None, principal_id: Optional[str] = None,
                   project_id: Optional[str] = None) -> List[str]:
    """Every set an artifact with these fields is in (the tenant's set is ``""``)."""
    kind_s, source, conversation = _text(kind), _text(source_artifact_id), _text(conversation_id)
    principal, project = _text(principal_id), _text(project_id)
    out = [""]
    if kind_s:
        out.append(f":kind:{kind_s}")
        if source:
            out.append(f":source:{source}:kind:{kind_s}")
        if conversation:
            out.append(f":conversation:{conversation}:kind:{kind_s}")
        if project:
            out.append(f":project:{project}:kind:{kind_s}")
    if project and principal:
        out.append(f":project:{project}:principal:{principal}")
        if kind_s:
            out.append(f":project:{project}:principal:{principal}:kind:{kind_s}")
    return out


def read_suffix(*, kind: Any = None, source_artifact_id: Optional[str] = None,
                conversation_id: Optional[str] = None, principal_id: Optional[str] = None,
                project_id: Optional[str] = None) -> str:
    """The narrowest set a listing with these filters reads."""
    kind_s, source, conversation = _text(kind), _text(source_artifact_id), _text(conversation_id)
    principal, project = _text(principal_id), _text(project_id)
    if source and kind_s:
        return f":source:{source}:kind:{kind_s}"
    if conversation and kind_s:
        return f":conversation:{conversation}:kind:{kind_s}"
    if project and principal:
        return f":project:{project}:principal:{principal}" + (f":kind:{kind_s}" if kind_s else "")
    if project and kind_s:
        return f":project:{project}:kind:{kind_s}"
    if kind_s:
        return f":kind:{kind_s}"
    return ""


def shared_suffix(project_id: str) -> str:
    """The set of a project's files shared with it, scored by each file's creation time."""
    return f":project:{project_id}:shared"


def read_index_page(redis: Any, idx_key: str, *, offset: int, limit: int,
                    load: Callable[[str], Optional[Any]], gone: Callable[[str], bool]) -> List[Any]:
    """The artifacts at ``limit`` positions of ``idx_key`` from ``offset``, newest first.

    ``load`` returns an id's metadata, or None when it is out of the caller's
    scope or filtered out (the position counts, as a page's offsets do);
    ``gone`` says whether a None was the artifact no longer existing, and
    such an id is removed from the set and does not count, so the read
    goes on past it and expired artifacts never shorten a page.
    """
    results: List[Any] = []
    pos = max(0, int(offset))
    covered = 0
    while covered < limit:
        want = limit - covered
        ids = [decode_redis_id(m) for m in (redis.zrevrange(idx_key, pos, pos + want - 1) or [])]
        removed = 0
        for aid in ids:
            aid = aid.decode("utf-8") if isinstance(aid, bytes) else str(aid)
            meta = load(aid)
            if meta is not None:
                results.append(meta)
            elif gone(aid):
                redis.zrem(idx_key, aid)
                removed += 1
        covered += len(ids) - removed
        pos += len(ids) - removed
        if len(ids) < want:
            break
    return results


__all__ = ["index_suffixes", "read_index_page", "read_suffix", "shared_suffix"]
