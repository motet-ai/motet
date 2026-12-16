"""
Motet - Bundle Artifact Packaging Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Unit tests for deploy artifact zip normalization and tar extraction. These
    guard redeploys of persisted bundle roots where vendored archives can
    contain a path placeholder and concrete files below the same path. The
    same files always pack to the same artifact (and so the same upload
    version), and the CLI zips the same tree to the same bytes, whatever
    the clock or the files' times.
"""

from __future__ import annotations

import io
import tarfile
import zipfile
from pathlib import Path

from motet.core.bundles.bundle_artifact import (
    _package_artifact,
    _unpack_artifact,
    _zip_to_bundle_files,
)


CONFLICT_PATH = "skills/claude-api/python/agent-sdk"
DESCENDANT_PATH = f"{CONFLICT_PATH}/README.md"


def test_zip_to_bundle_files_drops_prefix_conflict() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.yaml", 'name: "demo"\nversion: "0.1.0"\n')
        zf.writestr(CONFLICT_PATH, b"placeholder")
        zf.writestr(DESCENDANT_PATH, b"nested")

    bundle_files = _zip_to_bundle_files(buf.getvalue())

    assert CONFLICT_PATH not in bundle_files
    assert bundle_files[DESCENDANT_PATH] == b"nested"


def test_package_artifact_drops_prefix_conflict_before_tar_creation(tmp_path: Path) -> None:
    artifact = _package_artifact(
        {
            "manifest.yaml": b'name: "demo"\nversion: "0.1.0"\n',
            CONFLICT_PATH: b"placeholder",
            DESCENDANT_PATH: b"nested",
        }
    )

    dest = tmp_path / "bundle"
    _unpack_artifact(artifact, dest)

    assert not (dest / CONFLICT_PATH).is_file()
    assert (dest / DESCENDANT_PATH).read_bytes() == b"nested"


def test_unpack_artifact_skips_prefix_conflict_in_existing_artifact(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        conflict = tarfile.TarInfo(name=CONFLICT_PATH)
        conflict_payload = b"placeholder"
        conflict.size = len(conflict_payload)
        tar.addfile(conflict, io.BytesIO(conflict_payload))

        nested = tarfile.TarInfo(name=DESCENDANT_PATH)
        nested_payload = b"nested"
        nested.size = len(nested_payload)
        tar.addfile(nested, io.BytesIO(nested_payload))

    dest = tmp_path / "bundle"
    _unpack_artifact(buf.getvalue(), dest)

    assert not (dest / CONFLICT_PATH).is_file()
    assert (dest / DESCENDANT_PATH).read_bytes() == b"nested"


FILES = {
    "manifest.yaml": b'name: "demo"\nversion: "0.1.0"\n',
    "commands/lookup.py": b"# lookup\n",
    "worker/requirements.txt": b"six==1.16.0\n",
}


def test_the_same_files_pack_to_the_same_bytes_whatever_the_clock(monkeypatch) -> None:
    """CI re-running one commit published a new version: the gzip header carried the time."""
    import gzip
    import time

    first = _package_artifact(dict(FILES))
    later = time.time() + 3600
    monkeypatch.setattr(time, "time", lambda: later)
    # The insertion order of the files is not the archive's either.
    second = _package_artifact(dict(reversed(list(FILES.items()))))
    assert first == second
    assert gzip.decompress(first)  # still a gzip a worker unpacks
    with tarfile.open(fileobj=io.BytesIO(first), mode="r:gz") as tar:
        members = tar.getmembers()
    assert [m.name for m in members] == sorted(FILES)
    assert {(m.mtime, m.mode, m.uid, m.gid, m.uname, m.gname) for m in members} == {(0, 0o644, 0, 0, "", "")}


def test_an_upload_of_the_same_files_is_the_same_version() -> None:
    """The upload path's version is the SHA-256 of the repacked artifact; zip times never reach it."""
    import hashlib

    def _zip(when: tuple) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, data in reversed(list(FILES.items())):
                zf.writestr(zipfile.ZipInfo(name, date_time=when), data)
        return buf.getvalue()

    def _version(zip_bytes: bytes) -> str:
        return hashlib.sha256(_package_artifact(_zip_to_bundle_files(zip_bytes))).hexdigest()

    assert _version(_zip((2026, 10, 12, 9, 0, 0))) == _version(_zip((2026, 10, 13, 17, 30, 0)))
    changed = _zip_to_bundle_files(_zip((2026, 10, 12, 9, 0, 0)))
    changed["commands/lookup.py"] = b"# lookup v2\n"
    assert hashlib.sha256(_package_artifact(changed)).hexdigest() != _version(_zip((2026, 10, 12, 9, 0, 0)))


def test_the_cli_zips_the_same_tree_to_the_same_bytes(tmp_path: Path) -> None:
    import os

    from motet_sdk.cli.deploy import _zip_bundle_root

    for name, data in FILES.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    first = _zip_bundle_root(tmp_path)
    for name in FILES:
        os.utime(tmp_path / name, (1_900_000_000, 1_900_000_000))  # a fresh checkout's times
    assert _zip_bundle_root(tmp_path) == first
    assert sorted(_zip_to_bundle_files(first)) == sorted(FILES)
