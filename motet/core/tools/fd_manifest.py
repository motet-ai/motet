"""
Motet - Function Discovery Manifest and Adoption

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    How a ``FunctionDiscoveryVectorStore`` shares its index with every other
    worker, as a mixin of the store. The manifest (the store's doc id to
    entry map, with the entry schema version) lives in Redis next to the
    index it describes; the copy under ``persist_dir`` is a per-container
    cache. It is encoded gzip + base64 JSON (``_encode_manifest`` /
    ``_decode_manifest``), published by merging into the shared copy under
    optimistic concurrency (``_publish_shared_manifest_blocking``, a
    worker's removals since its last publish not resurrected), and adopted
    instead of rebuilt (``_load_existing_index``, ``adopt_published_catalog``,
    which no-ops when the published blob is byte-identical to the last one
    adopted).

    ``ensure_tenant_index`` adopts a tenant's catalog (its own tools' manifest
    and its copy of the platform blob), waits briefly for the platform to
    write it, and on a platform process writes it here
    (``materialize_tenant_catalog``); a seat never writes one.

Dependencies:
    - motet.core.distributed.redis_manager / motet.core.utils.async_helpers:
      the shared manifest reads and WATCH/MULTI publishes run off the event
      loop (imported where used)
    - motet.core.tools.tenant_catalog: a tenant copy's materialization
    - gzip / base64 / json / hashlib: the manifest codec and blob digest

Usage:
    class FunctionDiscoveryVectorStore(FunctionDiscoveryManifestMixin, ...):
        ...

    outcome = store.ensure_tenant_index(
        tool_registry, WorkflowRegistry, lock_factory=acquire_writer_lock,
    )  # "loaded", "loaded_after_wait", "materialized" or "missing"
    store.adopt_published_catalog()  # "adopted" or "missing"

Notes:
    - ``_ENTRY_SCHEMA_VERSION`` is checked on load: a manifest written with
      an older entry shape is rejected so the writer rebuilds, since entry
      changes do not alter document content hashes. A source publish into
      such a catalog rebuilds it from its platform entries and every stored
      source (``catalog_publisher.rebuild_catalog``).
    - Adopting a tenant catalog also loads the tenant's copy of the platform
      blob (the store's ``refresh_catalog_blob``).
    - The mixin reads the store's ``_id_to_entry``, ``_removed_doc_ids``,
      ``_shared_manifest_key``, ``_manifest_path`` and ``tenant_id``, and
      takes its Valkey client from ``_valkey()`` on each read and publish.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Dict, Optional
import base64
import gzip
import hashlib
import json
import os
import time

import structlog

logger = structlog.get_logger(__name__)


class FunctionDiscoveryManifestMixin:
    """Shared-manifest publish and adoption for FunctionDiscoveryVectorStore."""

    if TYPE_CHECKING:
        # The host store's blob refresh (FunctionDiscoveryVectorStore), run with each adopt.
        def refresh_catalog_blob(self, *, force: bool = False) -> str: ...

    # Shape version for `_id_to_entry` records persisted in the manifest.
    # Bump when the entry payload changes so existing shared manifests are
    # rebuilt instead of loaded with a stale shape. v2 added `description` /
    # `keywords` to tool entries; before that the keyword half of hybrid search
    # matched tool *names* only. v3 prefers command implementation docstrings
    # over data-class docs for entry `description` (#194). v4 adds the same
    # description/keywords fields to workflow entries so composed workflows
    # (playwright.navigate_screenshot) are not name-only on the keyword half. v5: device
    # tool schemas come from motet.core.devices.tools.
    _ENTRY_SCHEMA_VERSION = 5

    # Optimistic-concurrency retries when merging into the shared manifest.
    _MANIFEST_PUBLISH_ATTEMPTS = 5

    def adopt_published_catalog(self) -> str:
        """
        Attach the already-published catalog. Never embeds or deletes.

        Returns ``adopted`` when a usable manifest/index is present, else
        ``missing``. When the store is already initialized and the published
        blob is byte-identical to the one last adopted, this is a single
        Redis GET plus a hash — no manifest decode and no retriever re-init.
        """
        from ..utils.async_helpers import run_blocking_io

        blob = run_blocking_io(self._read_shared_manifest_raw_blocking)
        digest = self._manifest_blob_digest(blob)
        if (
            self._initialized
            and digest is not None
            and digest == self._adopted_manifest_digest
        ):
            self.refresh_catalog_blob(force=True)
            logger.info(
                "function_discovery_adopt_noop",
                tenant_id=self.tenant_id,
                doc_count=len(self._id_to_entry),
            )
            return "adopted"
        if self._load_existing_index(
            shared_payload=self._decode_manifest(blob), shared_digest=digest
        ):
            return "adopted"
        return "missing"

    def _manifest_payload(self, entries: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        """Manifest document describing a set of indexed entries."""
        return {
            "embedding_model": getattr(self, "embedding_model", ""),
            "entry_schema_version": self._ENTRY_SCHEMA_VERSION,
            "index_name": getattr(self, "_valkey_index_name", ""),
            "index_version": len(entries),
            "id_to_entry": entries,
        }

    @staticmethod
    def _encode_manifest(payload: Dict[str, Any]) -> str:
        """
        Serialize a manifest for Redis: JSON, gzipped, base64.

        The shared Redis client decodes responses to str, so the value has to be
        text. A live manifest is ~160 KB of JSON and every worker reads it at
        startup and again on each incremental publish, so it is compressed.
        """
        raw = json.dumps(payload, sort_keys=True).encode("utf-8")
        return base64.b64encode(gzip.compress(raw, compresslevel=6)).decode("ascii")

    @staticmethod
    def _decode_manifest(blob: Any) -> Optional[Dict[str, Any]]:
        """Inverse of _encode_manifest; None when the value is absent or unreadable."""
        if not blob:
            return None
        try:
            data = blob.encode("ascii") if isinstance(blob, str) else bytes(blob)
            payload = json.loads(gzip.decompress(base64.b64decode(data)).decode("utf-8"))
            return payload if isinstance(payload, dict) else None
        except Exception as e:
            logger.warning(
                "function_discovery_shared_manifest_decode_failed",
                error=str(e),
                error_type=type(e).__name__,
            )
            return None

    def _read_shared_manifest_raw_blocking(self) -> Any:
        """The encoded manifest blob from Redis, or None when absent/unavailable."""
        key = getattr(self, "_shared_manifest_key", None)
        if not key:
            return None
        try:
            # _shared_manifest_key is the fully resolved physical key
            # (platform ``motet:…`` or tenant ``{tenant}:…``).
            return self._valkey().get(str(key))
        except Exception as e:
            logger.warning(
                "function_discovery_shared_manifest_read_failed",
                key=key,
                error=str(e),
                error_type=type(e).__name__,
            )
            return None

    @staticmethod
    def _manifest_blob_digest(blob: Any) -> Optional[str]:
        """SHA-256 of the encoded manifest blob; None when absent."""
        if not blob:
            return None
        data = blob.encode("ascii") if isinstance(blob, str) else bytes(blob)
        return hashlib.sha256(data).hexdigest()

    def _manifest_is_current(self, payload: Optional[Dict[str, Any]]) -> bool:
        """
        Whether a manifest describes an index this worker can use as-is.

        Guards the embedding model (vectors are not comparable across models),
        the entry schema version (entry changes do not alter document content
        hashes, so a stale shape would look unchanged to incremental sync
        forever), and the index name (a reconfigured index is a different one).
        """
        if not payload:
            return False
        stored_model = str(payload.get("embedding_model") or "")
        if stored_model and stored_model != self.embedding_model:
            logger.warning(
                "function_discovery_manifest_embedding_mismatch",
                stored_model=stored_model,
                requested_model=self.embedding_model,
                note="Existing shared index will be rebuilt by writer.",
            )
            return False
        if int(payload.get("entry_schema_version") or 1) != self._ENTRY_SCHEMA_VERSION:
            logger.warning(
                "function_discovery_manifest_entry_schema_mismatch",
                stored_entry_schema=int(payload.get("entry_schema_version") or 1),
                expected_entry_schema=self._ENTRY_SCHEMA_VERSION,
                note="Existing shared index will be rebuilt by writer.",
            )
            return False
        stored_index = str(payload.get("index_name") or "")
        expected_index = str(getattr(self, "_valkey_index_name", "") or "")
        if stored_index and expected_index and stored_index != expected_index:
            logger.warning(
                "function_discovery_manifest_index_mismatch",
                stored_index=stored_index,
                expected_index=expected_index,
            )
            return False
        return True

    def _save_manifest(self, *, authoritative: bool = False) -> None:
        """
        Persist entry metadata to Redis (shared) and to the local file (cache).

        Args:
            authoritative: True only for a full reindex, whose entry set replaces
                whatever was published. Incremental updates merge instead: a
                worker's `_id_to_entry` holds only the catalog it knows about, so
                publishing it wholesale would drop other workers' MCP tools from
                the manifest even though their vectors remain in the index.
        """
        self._publish_shared_manifest(authoritative=authoritative)
        self._save_manifest_file()

    def _save_manifest_file(self) -> None:
        """Write the local cache copy; best-effort, never fatal."""
        try:
            manifest_path = getattr(self, "_manifest_path", None)
            if not manifest_path:
                return
            tmp_path = f"{manifest_path}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self._manifest_payload(self._id_to_entry), f, sort_keys=True)
            os.replace(tmp_path, manifest_path)
        except Exception as e:
            logger.warning(
                "function_discovery_manifest_save_failed",
                error=str(e),
                error_type=type(e).__name__,
            )

    def _publish_shared_manifest(self, *, authoritative: bool) -> None:
        """
        Publish this worker's entries to the shared manifest key.

        Non-authoritative writes are a read-modify-write, so they run inside
        WATCH/MULTI and retry on contention rather than clobbering a concurrent
        publisher. The merged result is adopted locally as well, which is how a
        worker comes to rank tools that only other workers registered.

        The WATCH/MULTI shape has no direct async-client twin, so the whole
        publish runs via run_blocking_io (asyncio.to_thread on a command
        portal; inline otherwise).
        """
        from ..utils.async_helpers import run_blocking_io

        run_blocking_io(self._publish_shared_manifest_blocking, authoritative=authoritative)

    def _publish_shared_manifest_blocking(self, *, authoritative: bool) -> None:
        key = getattr(self, "_shared_manifest_key", None)
        if not key:
            return

        for attempt in range(self._MANIFEST_PUBLISH_ATTEMPTS):
            try:
                redis_client = self._valkey()
                if authoritative:
                    redis_client.set(key, self._encode_manifest(self._manifest_payload(self._id_to_entry)))
                    return

                with redis_client.pipeline() as pipe:
                    pipe.watch(key)
                    existing = self._manifest_payload({})
                    current = self._decode_manifest(pipe.get(key))
                    if self._manifest_is_current(current) and current is not None:
                        existing = current
                    merged = dict(existing.get("id_to_entry") or {})
                    merged.update(self._id_to_entry)
                    for doc_id in self._removed_doc_ids:
                        merged.pop(doc_id, None)
                    pipe.multi()
                    pipe.set(key, self._encode_manifest(self._manifest_payload(merged)))
                    pipe.execute()

                self._id_to_entry = merged
                self._index_version = len(merged)
                self._removed_doc_ids.clear()
                return
            except Exception as e:
                # redis.WatchError is the expected retry case; treat any failure
                # the same way, since the local file copy still gets written and
                # the next mutation republishes.
                if attempt == self._MANIFEST_PUBLISH_ATTEMPTS - 1:
                    logger.warning(
                        "function_discovery_shared_manifest_publish_failed",
                        key=key,
                        attempts=attempt + 1,
                        authoritative=authoritative,
                        error=str(e),
                        error_type=type(e).__name__,
                    )
                    return

    _UNSET: Any = object()

    def _load_existing_index(
        self,
        shared_payload: Any = _UNSET,
        shared_digest: Optional[str] = None,
    ) -> bool:
        """
        Adopt an already-published index rather than rebuilding one.

        Reads the shared manifest from Redis first, since that is the only copy
        every worker can see; the on-disk manifest is a per-container cache and
        is consulted only if Redis is unreachable. Trusting the file first is
        what let a restarting worker conclude no index existed and rebuild the
        shared one from its own partial catalog (#156).

        ``shared_payload`` / ``shared_digest`` let a caller that already read
        and decoded the shared blob (adopt_published_catalog) skip a second
        Redis GET. The digest of the adopted blob is recorded so later adopts
        of an unchanged catalog can no-op.

        Returns True when a usable existing index was loaded.
        """
        if shared_payload is self._UNSET:
            from ..utils.async_helpers import run_blocking_io

            blob = run_blocking_io(self._read_shared_manifest_raw_blocking)
            shared_digest = self._manifest_blob_digest(blob)
            shared_payload = self._decode_manifest(blob)
        payload = shared_payload
        digest = shared_digest
        source = "redis"
        if payload is None:
            payload = self._read_manifest_file()
            digest = None
            source = "file"
        if not self._manifest_is_current(payload) or payload is None:
            return False

        try:
            self._initialize_hybrid_retriever()
        except Exception as e:
            logger.warning(
                "function_discovery_retriever_init_failed_on_load",
                error=str(e),
                error_type=type(e).__name__,
            )
            return False

        self._id_to_entry = dict(payload.get("id_to_entry") or {})
        self._index_version = payload.get("index_version") or len(self._id_to_entry)
        self._removed_doc_ids.clear()
        self._initialized = True
        self._adopted_manifest_digest = digest
        self.refresh_catalog_blob(force=True)
        logger.info(
            "function_discovery_loaded_existing_index",
            source=source,
            persist_dir=self.persist_dir,
            doc_count=len(self._id_to_entry),
        )
        return True

    def _read_manifest_file(self) -> Optional[Dict[str, Any]]:
        """Read the local cache copy of the manifest, or None when unusable."""
        manifest_path = getattr(self, "_manifest_path", None)
        if not manifest_path or not os.path.exists(manifest_path):
            return None
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            return payload if isinstance(payload, dict) else None
        except Exception as e:
            logger.warning(
                "function_discovery_manifest_load_failed",
                manifest_path=manifest_path,
                error=str(e),
                error_type=type(e).__name__,
                exc_info=True,
            )
            return None

    def _adopt_in_background(self, *, interval_seconds: float = 20.0, max_seconds: float = 1800.0) -> None:
        """Keep trying to adopt the tenant catalog the platform publishes (provision or platform boot)."""
        from ..workers.concurrency_primitives import WorkerThread, worker_sleep

        def _loop() -> None:
            deadline = time.monotonic() + max_seconds
            while time.monotonic() < deadline and not self._initialized:
                worker_sleep(interval_seconds)
                try:
                    if self._load_existing_index():
                        logger.info("function_discovery_tenant_catalog_adopted_late", tenant_id=self.tenant_id)
                        return
                except Exception as e:
                    logger.warning("function_discovery_tenant_adopt_retry_failed", tenant_id=self.tenant_id, error=str(e))
            if not self._initialized:
                logger.error("function_discovery_tenant_catalog_never_published", tenant_id=self.tenant_id)

        try:
            WorkerThread(target=_loop, daemon=True).start()
        except Exception as e:
            logger.error("function_discovery_tenant_adopt_thread_failed", tenant_id=self.tenant_id, error=str(e))

    def ensure_tenant_index(
        self,
        tool_registry: Any,
        workflow_registry: Any,
        *,
        lock_factory: Callable[[], Any],
        include_commands: bool = True,
        wait_timeout_seconds: float = 15.0,
        poll_interval_seconds: float = 2.0,
        sleep_fn: Optional[Callable[[float], None]] = None,
    ) -> str:
        """
        Adopt-or-materialize boot path for a tenant-scoped store.

        The fast, normal path is *adopt*: read the tenant manifest
        (``{tenant}:function_discovery:manifest``, the tenant's own tools)
        and the tenant's copy of the platform blob, both written by the
        platform at tenant provision, and ``FT.INFO`` the tenant index. When
        they are not written yet, wait briefly for the platform, then (on a
        platform process only) write them here. A seat adopts in the
        background instead.

        Returns one of "loaded", "loaded_after_wait", "materialized" or "missing".
        """
        if not self.tenant_id:
            raise RuntimeError("ensure_tenant_index requires a tenant-scoped store")
        if sleep_fn is None:
            from ..workers.concurrency_primitives import worker_sleep as sleep_fn  # type: ignore[assignment]
        assert sleep_fn is not None

        if self._load_existing_index():
            return "loaded"

        # Wait briefly: the platform publisher (tenant provision) may be
        # materializing the copy right now.
        deadline = time.monotonic() + max(float(wait_timeout_seconds), 0.0)
        while time.monotonic() < deadline:
            sleep_fn(poll_interval_seconds)
            if self._load_existing_index():
                return "loaded_after_wait"

        # Materializing (copy + FT.CREATE) is the platform's job at tenant
        # provision; a seat only adopts what the platform published.
        from motet.core.workers.worker_assignment import serves_whole_fleet

        if not serves_whole_fleet():
            logger.error(
                "function_discovery_tenant_catalog_missing",
                tenant_id=self.tenant_id,
                note="Not published by the platform yet; adopting in the background. Seats do not create indexes.",
            )
            self._adopt_in_background()
            return "missing"

        # Write the tenant catalog: its index, its manifest, its blob copy.
        try:
            from .tenant_catalog import materialize_tenant_catalog

            stats = materialize_tenant_catalog(
                self.tenant_id,
                redis_client=self._redis_client,
                embedding_dim=self._embedding_dim,
            )
            if self._load_existing_index():
                logger.info(
                    "function_discovery_tenant_catalog_materialized_on_boot",
                    tenant_id=self.tenant_id,
                    **stats,
                )
                return "materialized"
        except Exception as e:
            logger.warning(
                "function_discovery_tenant_materialize_failed",
                tenant_id=self.tenant_id,
                error=str(e),
                error_type=type(e).__name__,
            )

        logger.warning(
            "function_discovery_tenant_catalog_missing",
            tenant_id=self.tenant_id,
            note=(
                "No tenant catalog to adopt and writing it failed. "
                "Not rebuilding from this worker's registry."
            ),
        )
        return "missing"
