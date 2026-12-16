"""
Motet - Docker seat runtime volume unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The pack script lays the seat-runtime image's Python, the libraries its ELF
    files load from outside ``/usr/local`` (the loader among them) and
    Motet's code into the volume, writing the manifest last. The platform
    side names the volume by project and image id, packs it once through
    a container of the seat-runtime image with no network, remembers it, prunes
    the project's runtime volumes of other images and starts a seat
    through the volume's loader.

Dependencies:
    - motet.core.distributed.seats.docker_seat_runtime_pack: pack, parse_ldd, main
    - motet.core.distributed.seats.docker_seat_runtime: SeatRuntimeVolumes, parse_manifest

Usage:
    pytest tests/unit/distributed/test_docker_seat_runtime.py -q

Notes:
    - The image is a tree under ``tmp_path`` with fake ELF files and a fake
      ``ldd``; the Docker CLI is a recording stand-in.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import List, Optional

import pytest

from motet.core.distributed.seats import docker_seat_runtime as dsr
from motet.core.distributed.seats import docker_seat_runtime_pack as pack

pytestmark = pytest.mark.unit

ELF = b"\x7fELF" + b"\0" * 12
LOADER = "/lib/ld-linux-aarch64.so.1"


def _image(root: Path) -> Path:
    """A manager image: /usr/local Python with one extension module, glibc libs, /app."""
    bin_dir = root / "usr/local/bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "python3.14").write_bytes(ELF)
    (bin_dir / "python3").symlink_to("python3.14")
    dynload = root / "usr/local/lib/python3.14/lib-dynload"
    dynload.mkdir(parents=True)
    (dynload / "_ssl.so").write_bytes(ELF)
    (dynload / "notes.txt").write_text("not an ELF file")
    (root / "usr/local/lib/libpython3.14.so.1.0").write_bytes(ELF)
    (root / "usr/local/lib/python3.14/__pycache__").mkdir()
    (root / "usr/local/lib/python3.14/__pycache__/os.cpython-314.pyc").write_bytes(b"x")
    gnu = root / "usr/lib/aarch64-linux-gnu"
    gnu.mkdir(parents=True)
    for name in ("libc.so.6", "libssl.so.3", "libgcc_s.so.1"):
        (gnu / name).write_bytes(ELF)
    (root / "lib").mkdir()
    (root / "lib/ld-linux-aarch64.so.1").write_bytes(ELF)
    for member in ("motet/core", "config", "motet-sdk/src/motet_sdk", "motet-sdk/examples"):
        (root / "app" / member).mkdir(parents=True)
    (root / "app/motet/__init__.py").write_text("")
    (root / "app/motet/core/__pycache__").mkdir()
    (root / "app/pyproject.toml").write_text("[project]\nname='motet'\n")
    (root / "app/motet-sdk/pyproject.toml").write_text("[project]\nname='motet-sdk'\n")
    return root


def _ldd(path: str) -> str:
    """What ldd prints in the image: libpython from /usr/local, glibc and OpenSSL from outside it."""
    lines = ["\tlinux-vdso.so.1 (0x0000ffff9a000000)"]
    if path.endswith("python3.14"):
        lines.append("\tlibpython3.14.so.1.0 => /usr/local/lib/libpython3.14.so.1.0 (0x0000ffff99000000)")
    if path.endswith("_ssl.so"):
        lines.append("\tlibssl.so.3 => /usr/lib/aarch64-linux-gnu/libssl.so.3 (0x0000ffff98000000)")
        lines.append("\tlibmissing.so.1 => not found")
    lines.append("\tlibc.so.6 => /usr/lib/aarch64-linux-gnu/libc.so.6 (0x0000ffff97000000)")
    lines.append(f"\t{LOADER} (0x0000ffff96000000)")
    return "\n".join(lines) + "\n"


def test_ldd_output_gives_the_libraries_and_the_loader_and_skips_vdso_and_unresolved() -> None:
    libs, loader = pack.parse_ldd(_ldd("/usr/local/lib/python3.14/lib-dynload/_ssl.so"))
    assert libs == {"libssl.so.3": "/usr/lib/aarch64-linux-gnu/libssl.so.3",
                    "libc.so.6": "/usr/lib/aarch64-linux-gnu/libc.so.6"}
    assert loader == LOADER
    assert pack.parse_ldd("\tstatically linked\n") == ({}, None)


def test_the_pack_lays_the_runtime_its_outside_libraries_and_the_app(tmp_path: Path) -> None:
    root, out = _image(tmp_path / "image"), tmp_path / "out"
    out.mkdir()
    manifest = pack.pack(out, image_root=root, ldd=_ldd, image_id="sha256:abc")
    assert manifest == {
        "format": 1, "image_id": "sha256:abc", "loader": "runtime/lib/ld-linux-aarch64.so.1",
        "library_path": "runtime/lib", "python": "runtime/bin/python3.14", "app": "app",
        "pythonpath": ["app", "app/motet-sdk/src"],
        "libraries": ["ld-linux-aarch64.so.1", "libc.so.6", "libgcc_s.so.1", "libssl.so.3"],
    }
    lib = out / "runtime/lib"
    # glibc, OpenSSL, the loader and the dlopened libgcc_s are files, not links into the image.
    for name in ("libc.so.6", "libssl.so.3", "ld-linux-aarch64.so.1", "libgcc_s.so.1"):
        assert (lib / name).is_file() and not (lib / name).is_symlink()
    assert (lib / "libpython3.14.so.1.0").is_file()  # from /usr/local, with the rest of it
    assert (out / "runtime/bin/python3").is_symlink()
    assert not (out / "runtime/lib/python3.14/__pycache__").exists()
    assert (out / "app/motet/__init__.py").is_file() and not (out / "app/motet/core/__pycache__").exists()
    assert (out / "app/motet-sdk/src/motet_sdk").is_dir() and not (out / "app/motet-sdk/examples").exists()
    assert json.loads((out / "manifest.json").read_text()) == manifest


def test_a_pack_that_died_midway_is_cleared_and_packed_again(tmp_path: Path) -> None:
    root, out = _image(tmp_path / "image"), tmp_path / "out"
    (out / "runtime/lib").mkdir(parents=True)
    (out / "runtime/lib/half-written.so").write_bytes(b"x")
    pack.pack(out, image_root=root, ldd=_ldd)
    assert not (out / "runtime/lib/half-written.so").exists()


def test_an_image_with_no_motet_or_no_loader_fails_the_pack(tmp_path: Path) -> None:
    root, out = _image(tmp_path / "image"), tmp_path / "out"
    out.mkdir()
    with pytest.raises(RuntimeError, match="dynamic loader"):
        pack.pack(out, image_root=root, ldd=lambda path: "")
    import shutil

    shutil.rmtree(root / "app/motet")
    with pytest.raises(RuntimeError, match="motet"):
        pack.pack(out, image_root=root, ldd=_ldd)
    assert not (out / "manifest.json").exists()


def test_main_prints_a_manifest_already_written_without_packing_again(tmp_path: Path,
                                                                     capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "manifest.json").write_text('{"format": 1}')
    assert pack.main([str(tmp_path)]) == 0
    assert capsys.readouterr().out.strip() == '{"format": 1}'
    assert not (tmp_path / "runtime").exists()


# ---- the platform side ----

MANIFEST = {"format": 1, "image_id": "sha256:0123456789abcdef", "loader": "runtime/lib/ld-linux-aarch64.so.1",
            "library_path": "runtime/lib", "python": "runtime/bin/python3.14", "app": "app",
            "pythonpath": ["app", "app/motet-sdk/src"], "libraries": ["libc.so.6"]}


class _Docker:
    """Answers the CLI calls the volume code makes and records them."""

    def __init__(self, *, volumes: tuple = (), pack_fails: bool = False) -> None:
        self.calls: List[List[str]] = []
        self.inputs: List[str] = []
        self.volumes = set(volumes)
        self.pack_fails = pack_fails
        self.in_use = {"motet_dev-seat-runtime-ffffffffffff"}

    def __call__(self, args: List[str], *, timeout: int, input: Optional[str] = None) -> subprocess.CompletedProcess:
        self.calls.append(args)
        out, code = "", 0
        if args[:3] == ["docker", "image", "inspect"]:
            out = "sha256:0123456789abcdef\n"
        elif args[:3] == ["docker", "volume", "inspect"]:
            code = 0 if args[3] in self.volumes else 1
        elif args[:3] == ["docker", "volume", "create"]:
            self.volumes.add(args[-1])
        elif args[:2] == ["docker", "run"]:
            self.inputs.append(input or "")
            out, code = ("", 1) if self.pack_fails else ("packing\n" + json.dumps(MANIFEST) + "\n", 0)
        elif args[:3] == ["docker", "volume", "ls"]:
            out = "\n".join(sorted(self.volumes)) + "\n"
        elif args[:3] == ["docker", "volume", "rm"]:
            code = 1 if args[3] in self.in_use else 0
            if code == 0:
                self.volumes.discard(args[3])
        return subprocess.CompletedProcess(args, code, out, "volume is in use" if code else "")

    def runs(self) -> List[List[str]]:
        return [c for c in self.calls if c[:2] == ["docker", "run"]]


def test_the_volume_is_named_by_project_and_image_id() -> None:
    assert dsr.runtime_volume_name("motet_dev", "sha256:0123456789abcdef00") == "motet_dev-seat-runtime-0123456789ab"
    assert dsr.runtime_volume_name("", "0123456789abcdef") == "motet-seat-runtime-0123456789ab"
    with pytest.raises(ValueError):
        dsr.runtime_volume_name("p", "sha256:")


def test_a_first_ensure_packs_in_a_networkless_container_of_the_manager_image() -> None:
    docker = _Docker(volumes=["motet_dev-seat-runtime-aaaaaaaaaaaa", "motet_dev-seat-runtime-ffffffffffff"])
    runtime = dsr.SeatRuntimeVolumes().ensure("motet_dev-seat-runtime", project="motet_dev", run=docker)
    assert runtime.volume == "motet_dev-seat-runtime-0123456789ab"
    create = next(c for c in docker.calls if c[:3] == ["docker", "volume", "create"])
    assert "motet.seat.runtime.image=sha256:0123456789abcdef" in create
    assert "com.docker.compose.project=motet_dev" in create
    (run,) = docker.runs()
    assert run[run.index("--network") + 1] == "none" and "-i" in run
    assert run[run.index("--entrypoint") + 1] == "python3"
    assert f"{runtime.volume}:/out" in run and run[-4:] == ["motet_dev-seat-runtime", "-", "/out",
                                                            "sha256:0123456789abcdef"]
    assert docker.inputs == [dsr.PACK_SCRIPT.read_text()]  # the platform's own script, on stdin
    # The project's other runtime volume is removed; the one a seat still mounts stays.
    assert docker.volumes == {runtime.volume, "motet_dev-seat-runtime-ffffffffffff"}


def test_a_known_volume_is_not_packed_again_and_a_vanished_one_is() -> None:
    docker = _Docker()
    volumes = dsr.SeatRuntimeVolumes()
    first = volumes.ensure("mgr", project="p", run=docker)
    assert volumes.ensure("mgr", project="p", run=docker) == first and len(docker.runs()) == 1
    docker.volumes.discard(first.volume)  # someone removed it
    volumes.ensure("mgr", project="p", run=docker)
    assert len(docker.runs()) == 2


def test_a_failed_pack_or_a_missing_image_raises() -> None:
    with pytest.raises(RuntimeError, match="packing the seat runtime"):
        dsr.SeatRuntimeVolumes().ensure("mgr", project="p", run=_Docker(pack_fails=True))

    def no_image(args: List[str], *, timeout: int, input: Optional[str] = None) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(args, 1, "", "No such image")

    with pytest.raises(RuntimeError, match="not on this daemon"):
        dsr.SeatRuntimeVolumes().ensure("mgr", project="p", run=no_image)


@pytest.mark.parametrize("stdout", ["", "not json\n", json.dumps({"format": 2}), json.dumps({"format": 1})])
def test_a_pack_with_no_usable_manifest_fails(stdout: str) -> None:
    with pytest.raises(RuntimeError):
        dsr.parse_manifest(stdout, "v")


def test_a_seat_starts_through_the_volumes_loader() -> None:
    runtime = dsr.parse_manifest(json.dumps(MANIFEST), "v1")
    assert runtime.mount_arg() == "v1:/opt/motet:ro"
    assert runtime.loader_path == "/opt/motet/runtime/lib/ld-linux-aarch64.so.1"
    assert runtime.entry_args() == ["--library-path", "/opt/motet/runtime/lib", "/opt/motet/runtime/bin/python3.14",
                                    "-u", "-m", "motet.core.seat.entry"]
    assert runtime.env() == {"PYTHONPATH": "/opt/motet/app:/opt/motet/app/motet-sdk/src",
                             "PYTHONDONTWRITEBYTECODE": "1"}
    assert runtime.env_args() == ["-e", "PYTHONDONTWRITEBYTECODE=1",
                                  "-e", "PYTHONPATH=/opt/motet/app:/opt/motet/app/motet-sdk/src"]


def test_the_pack_script_imports_nothing_from_motet() -> None:
    """It runs in the seat-runtime image before Motet is importable there."""
    source = dsr.PACK_SCRIPT.read_text()
    assert "import motet" not in source and "from motet" not in source
