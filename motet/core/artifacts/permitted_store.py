"""
Motet - Permitted Artifact Store

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-10

Description:
    The artifact store a bundle's code sees through ``motet.artifact_store``:
    the command's scoped store, with the bundle's ``artifacts`` permission
    applied to every call. ``read_write`` reaches everything the scope
    holds; ``read`` reads it; ``own`` reads and writes only what the bundle
    itself stored (``put`` stamps ``bundle_id`` into the artifact's metadata,
    and ``list`` under ``own`` returns only those); ``none`` refuses all.

Dependencies:
    - motet.core.artifacts.scoped_store.ScopedArtifactStore: the store it wraps
    - motet.core.bundles.permissions: the check (``require``) and the declared block
    - motet_sdk.permissions: the levels

Usage:
    store = PermittedArtifactStore(scoped_store, motet)   # built by MotetContext.artifact_store
    artifact_id = store.put(b"data", content_type="text/plain")

Notes:
    - The metadata stamp is ``bundle_id``; an artifact stored by runtime
      code or another bundle carries a different one or none, so ``own``
      never reaches it.
    - Under ``MOTET_BUNDLE_PERMISSION_MODE=log`` a refused call is logged
      and goes on, as every permission check does.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from motet_sdk.permissions import OWN, READ, READ_WRITE

from motet.core.bundles.permissions import require

BUNDLE_STAMP = "bundle_id"


class PermittedArtifactStore:
    """``ScopedArtifactStore`` under the running bundle's ``artifacts`` permission."""

    def __init__(self, store: Any, motet: Any) -> None:
        self._store = store
        self._motet = motet

    @property
    def bundle_id(self) -> str:
        from motet.core.commands.context.state import running_bundle_id

        return str(running_bundle_id(self._motet) or "")

    def _owner_of(self, artifact_id: str) -> Optional[str]:
        meta = self._store.get_metadata(artifact_id)
        extra = getattr(meta, "metadata", None) if meta is not None else None
        return str((extra or {}).get(BUNDLE_STAMP) or "") if isinstance(extra, dict) else None

    def _require(self, level: str, artifact_id: Optional[str] = None) -> None:
        own = bool(artifact_id) and self._owner_of(str(artifact_id)) == self.bundle_id
        require(self._motet, "artifacts", level=level, own=own)

    # --- writes ---

    def put(self, payload: Any, content_type: str = "application/json", metadata: Optional[Dict[str, Any]] = None,
            **kwargs: Any) -> str:
        require(self._motet, "artifacts", level=READ_WRITE, own=True)
        stamped = dict(metadata or {})
        stamped.setdefault(BUNDLE_STAMP, self.bundle_id)
        return self._store.put(payload, content_type=content_type, metadata=stamped, **kwargs)

    def update_metadata(self, artifact_id: str, *args: Any, **kwargs: Any) -> Any:
        self._require(READ_WRITE, artifact_id)
        return self._store.update_metadata(artifact_id, *args, **kwargs)

    def delete(self, artifact_id: str) -> bool:
        self._require(READ_WRITE, artifact_id)
        return self._store.delete(artifact_id)

    # --- reads ---

    def get(self, artifact_id: str) -> Optional[Any]:
        self._require(READ, artifact_id)
        return self._store.get(artifact_id)

    def get_range(self, artifact_id: str, start: int, end: int) -> Optional[bytes]:
        self._require(READ, artifact_id)
        return self._store.get_range(artifact_id, start, end)

    def get_metadata(self, artifact_id: str) -> Any:
        self._require(READ, artifact_id)
        return self._store.get_metadata(artifact_id)

    def find_derived(self, source_artifact_id: str, *args: Any, **kwargs: Any) -> Any:
        self._require(READ, source_artifact_id)
        return self._store.find_derived(source_artifact_id, *args, **kwargs)

    def list(self, *args: Any, **kwargs: Any) -> List[Any]:
        from motet.core.bundles.permissions import declared

        rows = self._store.list(*args, **kwargs)
        if declared(self.bundle_id).level("artifacts") == OWN:
            mine = self.bundle_id
            return [r for r in rows if isinstance(getattr(r, "metadata", None), dict)
                    and r.metadata.get(BUNDLE_STAMP) == mine]
        require(self._motet, "artifacts", level=READ)
        return rows

    # --- identity, unchanged ---

    @property
    def tenant_id(self) -> Optional[str]:
        return self._store.tenant_id

    @property
    def principal_id(self) -> Optional[str]:
        return self._store.principal_id

    @property
    def project_id(self) -> Optional[str]:
        return self._store.project_id

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)


__all__ = ["BUNDLE_STAMP", "PermittedArtifactStore"]
