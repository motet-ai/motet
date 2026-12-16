"""
Motet - Bundle Artifact Packing

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    The bundle package format: a bundle's files (``{relative_path: bytes}``)
    packed into an in-memory tar.gz (``_package_artifact``; the same files
    always pack to the same bytes, so an upload's version, the artifact's
    SHA-256, changes only with the files), read back into
    memory (``_artifact_to_bundle_files``) or extracted to a directory
    (``_unpack_artifact``), and an uploaded zip read into a file set
    (``_zip_to_bundle_files``, with a single top-level directory taken as the
    bundle root).

    The deployer packs at publish and reads packages back for image builds,
    installs and rollbacks; a worker's sync unpacks the package it fetched
    from its registry into the bundle tree it loads.

Dependencies:
    - tarfile / zipfile / io: in-memory archives, no temp files
    - gzip: the artifact's compression, with a header that carries no time
    - structlog: a skipped path conflict is logged

Usage:
    from motet.core.bundles.bundle_artifact import (
        _artifact_to_bundle_files, _package_artifact, _unpack_artifact,
    )

    artifact = _package_artifact({"manifest.yaml": b"name: sales\n"})
    assert _artifact_to_bundle_files(artifact) == {"manifest.yaml": b"name: sales\n"}
    _unpack_artifact(artifact, Path("/var/motet/bundles/sales"))

Notes:
    - Packing is deterministic: members in path order, each a regular file
      with mode 0644, owner 0/0, no names and time 0, PAX format, and a gzip
      header with time 0 and no file name.
    - Archive members with an absolute path or a ``..`` component are
      skipped on read and extract.
    - A file entry that is also a directory prefix of other entries (a zip's
      symlink placeholder, for one) is dropped in favour of the files below
      it, on pack, on zip read and on extract.
    - A zip without ``manifest.yaml``, ``manifest.yml`` or ``bundle.json`` at
      the bundle root is refused.
"""

from __future__ import annotations

import gzip
import io
import tarfile
import zipfile
from pathlib import Path
from typing import Dict, Set

import structlog
from motet_sdk.bundle_types import MANIFEST_NAMES

logger = structlog.get_logger(__name__)

# What tarfile's ``w:gz`` used: the archive is unchanged but for the header's time.
ARTIFACT_GZIP_LEVEL = 9
# Every member is a plain readable file; a bundle's code is never executed from its mode.
ARTIFACT_FILE_MODE = 0o644


# ---------------------------------------------------------------------------
# Artifact packaging / extraction
# ---------------------------------------------------------------------------

def _package_artifact(bundle_files: Dict[str, bytes]) -> bytes:
    """Pack all bundle files into an in-memory tar.gz archive: the same files always give the same bytes.

    The upload path names the version by the artifact's SHA-256, so nothing
    but the files' paths and bytes may reach the archive: members go in path
    order with fixed metadata (``_member_info``), and the gzip header carries
    no time (``mtime=0``) and no file name.
    """
    bundle_files = _drop_path_prefix_conflicts(bundle_files)
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, compresslevel=ARTIFACT_GZIP_LEVEL, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for rel_path, content in sorted(bundle_files.items()):
                tar.addfile(_member_info(rel_path, len(content)), io.BytesIO(content))
    return buf.getvalue()


def _member_info(rel_path: str, size: int) -> tarfile.TarInfo:
    """A regular file's tar header with nothing taken from the packing machine or the clock."""
    info = tarfile.TarInfo(name=rel_path)
    info.size = size
    info.type = tarfile.REGTYPE
    info.mtime = 0
    info.mode = ARTIFACT_FILE_MODE
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def _artifact_to_bundle_files(artifact_bytes: bytes) -> Dict[str, bytes]:
    """In-memory inverse of :func:`_package_artifact` — returns ``{rel_path: bytes}``.

    Used by :func:`publish_bundle` to feed the deployer-side OCI image
    builder (ADR-0100 §"Deployer build orchestration") without paying the cost
    of round-tripping the artifact to a tempdir on disk.
    """
    files: Dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(artifact_bytes), mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            if member.name.startswith("/") or ".." in member.name.split("/"):
                continue
            f = tar.extractfile(member)
            if f is None:
                continue
            try:
                files[member.name] = f.read()
            finally:
                f.close()
    return files


def _unpack_artifact(artifact_bytes: bytes, dest_dir: Path) -> None:
    """Extract a tar.gz artifact into dest_dir."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(artifact_bytes), mode="r:gz") as tar:
        # Security: filter out absolute paths and '..' components.
        members = [
            m
            for m in tar.getmembers()
            if m.isfile() and not m.name.startswith("/") and ".." not in m.name.split("/")
        ]
        member_names = {m.name.rstrip("/") for m in members}
        for member in members:
            member_name = member.name.rstrip("/")
            if _path_has_descendant(member_name, member_names):
                logger.warning(
                    "bundle_artifact_skipping_prefix_conflict",
                    path=member_name,
                    reason="archive also contains files below this path",
                )
                continue
            tar.extract(member, path=str(dest_dir))


def _path_has_descendant(path: str, all_paths: Set[str]) -> bool:
    """Return True when an archive file path also appears as a directory prefix."""
    prefix = path.rstrip("/") + "/"
    return any(candidate.startswith(prefix) for candidate in all_paths)


def _drop_path_prefix_conflicts(bundle_files: Dict[str, bytes]) -> Dict[str, bytes]:
    """Drop file entries that conflict with descendant paths.

    Some zip creators include directory symlinks or link placeholders as regular
    file entries while also including the resolved files beneath that path. A
    real filesystem cannot contain both, so keep the concrete descendant files.
    """
    paths = set(bundle_files)
    return {
        path: content
        for path, content in bundle_files.items()
        if not _path_has_descendant(path, paths)
    }


def _zip_to_bundle_files(zip_bytes: bytes) -> Dict[str, bytes]:
    """
    Extract a zip archive to a bundle_files dict (relative_path -> bytes).
    If the zip has a single top-level directory, treat that as the bundle root
    so that manifest.yaml is at the top level of the returned dict.
    """
    bundle_files: Dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        names = [n for n in zf.namelist() if not n.startswith("/") and ".." not in n and not n.endswith("/")]
        if not names:
            raise ValueError("Zip archive is empty or contains no files")
        # Check for single top-level directory (e.g. "calculator/manifest.yaml" -> root = "calculator/")
        parts = [n.split("/") for n in names]
        first_parts = [p[0] for p in parts if len(p) > 1]
        if first_parts and all(len(p) > 1 for p in parts) and len(set(p[0] for p in parts)) == 1:
            prefix = parts[0][0] + "/"
            prefix_len = len(prefix)
            for n in names:
                if n.startswith(prefix) and not n == prefix:
                    rel = n[prefix_len:]
                    bundle_files[rel] = zf.read(n)
        else:
            # Preserve full relative path so commands/, tools/, workflows/ structure is kept
            for n in names:
                rel = n
                if rel:
                    bundle_files[rel] = zf.read(n)
    bundle_files = _drop_path_prefix_conflicts(bundle_files)
    if not any(name in bundle_files for name in MANIFEST_NAMES):
        raise ValueError("Zip must contain manifest.yaml (or manifest.yml / bundle.json) at the bundle root")
    return bundle_files
