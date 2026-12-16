"""
Motet - Bundle disks in use, for the runtime bucket's retention

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-21

Description:
    A Firecracker seat binds a bundle disk (``bundle-<hex>.sqsh``) exported
    from a pinned image: a skills bundle's exec image, an ``mcp`` bundle
    version's server image, a hosted bundle worker image's packages, or a
    pinned workspace image stack. The disks live in the runtime S3 prefix
    (``MOTET_FC_RUNTIME_S3``), and the host that publishes the bake set
    removes the ones nothing names any more. What names them is the
    platform's: this module lists every disk a package version in any
    owner's bundle registry names (published or installed), and every pinned
    stack's, and writes the list to ``<prefix>/retention/bundle-disks.json``,
    which the host's retention reads.

Dependencies:
    - motet.core.bundles.bundle_record: every owner's package versions, from Postgres (no tenant Valkey is read)
    - motet.core.bundles.hosting: the disk names (the host derives the same strings)
    - motet.core.distributed.seats.stack_disks: the pinned image stacks
    - motet.core.artifacts.s3_transport: the write to the runtime bucket

Usage:
    from motet.core.bundles.disk_retention import bundle_disks_in_use, publish_bundle_disks_in_use

    disks = bundle_disks_in_use()            # {"bundle-0123456789abcdef.sqsh", ...}
    answer = publish_bundle_disks_in_use()   # imf.seats.bundle_disks, hourly

Notes:
    - A catalog names a disk through ``exec.oci_image_ref``,
      ``server.exec_image`` (``bundle_disk_name``) and
      ``exec.worker_image_ref`` (``bundle_packages_disk_name``). Every
      package version counts, whether or not an install runs it: a listing
      tenant runs its own publishes without one.
    - A read of the record that fails writes nothing: the host's retention
      skips the bundle disks while the list it holds is more than two days
      old, rather than judge from a part.
    - The body is ``{"at": <epoch>, "disks": [...], "versions": <count>}``.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, Iterable, Optional, Set

import structlog

logger = structlog.get_logger(__name__)

RETENTION_KEY = "retention/bundle-disks.json"


def catalog_disks(catalog: Dict[str, Any]) -> Set[str]:
    """The bundle disks one package version's catalog names."""
    from motet.core.bundles.hosting import bundle_disk_name, bundle_packages_disk_name

    exec_meta = catalog.get("exec") if isinstance(catalog.get("exec"), dict) else {}
    server = catalog.get("server") if isinstance(catalog.get("server"), dict) else {}
    out: Set[str] = set()
    for ref in (exec_meta.get("oci_image_ref"), server.get("exec_image")):
        if isinstance(ref, str) and ref.strip():
            out.add(bundle_disk_name(ref))
    worker = exec_meta.get("worker_image_ref")
    if isinstance(worker, str) and worker.strip():
        out.add(bundle_packages_disk_name(worker))
    return out


def bundle_disks_in_use(*, catalogs: Optional[Iterable[Dict[str, Any]]] = None,
                        stack_refs: Optional[Iterable[str]] = None) -> Set[str]:
    """Every bundle disk a package version in any owner's registry names, and each pinned image stack's."""
    from motet.core.bundles.hosting import bundle_disk_name

    if catalogs is None:
        from motet.core.bundles.bundle_record import get_bundle_record

        catalogs = (dict(record.get("catalog") or {}) for record in get_bundle_record().all_packages())
    if stack_refs is None:
        from motet.core.distributed.seats.stack_disks import pinned_stack_refs

        stack_refs = list(pinned_stack_refs())
    disks: Set[str] = set()
    for catalog in catalogs:
        disks |= catalog_disks(catalog)
    disks.update(bundle_disk_name(ref) for ref in stack_refs if ref)
    disks.discard("")
    return disks


def _runtime_bucket() -> Optional[tuple]:
    """(bucket, key prefix) of ``MOTET_FC_RUNTIME_S3``; None when no runtime bucket is configured."""
    uri = (os.environ.get("MOTET_FC_RUNTIME_S3") or "").strip().rstrip("/")
    if not uri.startswith("s3://"):
        return None
    bucket, _, prefix = uri[len("s3://"):].partition("/")
    return bucket, (prefix + "/") if prefix else ""


def publish_bundle_disks_in_use(*, transport: Any = None, now: Optional[float] = None) -> Dict[str, Any]:
    """Write the disks in use to ``<prefix>/retention/bundle-disks.json``; ``skipped`` without a runtime bucket."""
    where = _runtime_bucket()
    if where is None:
        return {"status": "skipped", "reason": "no runtime bucket (MOTET_FC_RUNTIME_S3)"}
    bucket, prefix = where
    from motet.core.bundles.bundle_record import get_bundle_record

    rows = get_bundle_record().all_packages()
    disks = bundle_disks_in_use(catalogs=(dict(r.get("catalog") or {}) for r in rows))
    body = {"at": float(now if now is not None else time.time()), "disks": sorted(disks), "versions": len(rows)}
    if transport is None:
        from motet.core.artifacts.s3_transport import make_s3_transport
        from motet.core.config import get_config

        transport = make_s3_transport(get_config(), bucket=bucket)
    transport.put(f"{prefix}{RETENTION_KEY}", json.dumps(body, indent=1).encode("utf-8"), content_type="application/json")
    logger.info("bundle_disks_in_use_published", bucket=bucket, disks=len(disks), versions=len(rows))
    return {"status": "success", "disks": len(disks), "versions": len(rows), "key": f"{prefix}{RETENTION_KEY}"}


__all__ = ["RETENTION_KEY", "bundle_disks_in_use", "catalog_disks", "publish_bundle_disks_in_use"]
