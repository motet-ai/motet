"""
Motet - Docker seat runtime volume

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    The read-only volume a Docker MCP server seat mounts into its server's
    own image: the seat-runtime image's Python with its own glibc and loader,
    and Motet's code, packed once per seat-runtime image. The Docker seat
    backend asks ``ensure_seat_runtime`` for it before it starts the seat;
    the answer names the volume and the command and environment that
    start the seat runtime through the volume's loader, whatever libc the
    server's image has.

Dependencies:
    - motet.core.distributed.seats.docker_seat_runtime_pack: the pack
      script, piped into the seat-runtime image's ``python3``
    - motet.core.workers.concurrency_primitives: one pack per image per
      process (``WorkerLock``)
    - the Docker CLI, through the caller's runner

Usage:
    runtime = ensure_seat_runtime(seat_runtime_image, project="motet_dev", run=_run_docker_cli)
    args = ["-v", runtime.mount_arg(), *runtime.env_args(), "--entrypoint", runtime.loader_path,
            image, *runtime.entry_args()]

Notes:
    - The volume is named ``<project>-seat-runtime-<12 hex of the image
      id>`` and labelled with the project and the image id, so a deploy
      (a new seat-runtime image) packs a new volume and two Compose projects on
      one daemon never share one.
    - A pack runs in a container of the seat-runtime image with no network. The
      script takes an exclusive lock in the volume and writes the manifest
      last, so concurrent packers on one daemon pack it once; this process
      also packs an image only once (``WorkerLock`` per image id) and keeps
      the manifest after the volume is seen.
    - After a pack, the project's runtime volumes of other images are
      removed; one a running seat still mounts is refused by Docker and
      kept until a later pack.
    - The seat mounts the volume read-only at ``/opt/motet``.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import structlog

from motet.core.workers.concurrency_primitives import WorkerLock

logger = structlog.get_logger(__name__)

RUNTIME_MOUNT = "/opt/motet"
RUNTIME_LABEL = "motet.seat.runtime"
RUNTIME_IMAGE_LABEL = "motet.seat.runtime.image"
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
PACK_SCRIPT = Path(__file__).with_name("docker_seat_runtime_pack.py")
PACK_TIMEOUT_S = 300
MANIFEST_FORMAT = 1
SEAT_ENTRY_MODULE = "motet.core.seat.entry"

Run = Callable[..., "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class SeatRuntime:
    """A packed runtime volume and how a seat starts from it."""

    volume: str
    image_id: str
    loader: str
    library_path: str
    python: str
    pythonpath: Tuple[str, ...]
    libraries: Tuple[str, ...] = field(default=())

    @property
    def loader_path(self) -> str:
        """The loader, as the seat sees it: the container's entrypoint."""
        return f"{RUNTIME_MOUNT}/{self.loader}"

    def mount_arg(self) -> str:
        """The ``-v`` value: the volume, read-only, at ``/opt/motet``."""
        return f"{self.volume}:{RUNTIME_MOUNT}:ro"

    def entry_args(self) -> List[str]:
        """The loader's arguments that run the seat runtime: library path, interpreter, entry module."""
        return ["--library-path", f"{RUNTIME_MOUNT}/{self.library_path}", f"{RUNTIME_MOUNT}/{self.python}",
                "-u", "-m", SEAT_ENTRY_MODULE]

    def env(self) -> Dict[str, str]:
        """What the seat runtime needs in its environment to import Motet from the volume."""
        return {"PYTHONPATH": ":".join(f"{RUNTIME_MOUNT}/{p}" for p in self.pythonpath),
                "PYTHONDONTWRITEBYTECODE": "1"}

    def env_args(self) -> List[str]:
        return [arg for key, value in sorted(self.env().items()) for arg in ("-e", f"{key}={value}")]


def runtime_volume_name(project: str, image_id: str) -> str:
    """``<project>-seat-runtime-<12 hex>`` for an image id (``sha256:…`` or bare hex)."""
    digest = image_id.split(":", 1)[-1][:12]
    if not digest:
        raise ValueError("a runtime volume needs the seat-runtime image's id")
    return f"{project or 'motet'}-seat-runtime-{digest}"


def parse_manifest(text: str, volume: str) -> SeatRuntime:
    """The pack's last stdout line as a ``SeatRuntime``; anything else is a failed pack."""
    lines = [line for line in text.splitlines() if line.strip()]
    try:
        data = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"the runtime pack of {volume} printed no manifest: {exc}") from exc
    if not isinstance(data, dict) or data.get("format") != MANIFEST_FORMAT:
        raise RuntimeError(f"the runtime pack of {volume} printed no manifest of format {MANIFEST_FORMAT}")
    try:
        return SeatRuntime(
            volume=volume,
            image_id=str(data.get("image_id") or ""),
            loader=str(data["loader"]),
            library_path=str(data["library_path"]),
            python=str(data["python"]),
            pythonpath=tuple(str(p) for p in data["pythonpath"]),
            libraries=tuple(str(p) for p in data.get("libraries") or ()),
        )
    except (KeyError, TypeError) as exc:
        raise RuntimeError(f"the runtime manifest of {volume} lacks {exc}") from exc


class SeatRuntimeVolumes:
    """Packs and remembers this process's runtime volumes, one per seat-runtime image."""

    def __init__(self) -> None:
        self._guard = WorkerLock()
        self._locks: Dict[str, WorkerLock] = {}
        self._known: Dict[str, SeatRuntime] = {}

    def _lock(self, volume: str) -> WorkerLock:
        with self._guard:
            lock = self._locks.get(volume)
            if lock is None:
                lock = self._locks[volume] = WorkerLock()
            return lock

    def ensure(self, image: str, *, project: str, run: Run) -> SeatRuntime:
        """The runtime volume of ``image``, packed first if this daemon has none for it."""
        image_id = _image_id(image, run)
        volume = runtime_volume_name(project, image_id)
        with self._lock(volume):
            known = self._known.get(volume)
            if known is not None and _volume_exists(volume, run):
                return known
            runtime = self._pack(image, image_id, volume, project=project, run=run)
            self._known[volume] = runtime
        self._prune(project, keep=volume, run=run)
        return runtime

    def _pack(self, image: str, image_id: str, volume: str, *, project: str, run: Run) -> SeatRuntime:
        made = run(["docker", "volume", "create", "--label", f"{RUNTIME_LABEL}=1",
                    "--label", f"{RUNTIME_IMAGE_LABEL}={image_id}",
                    "--label", f"{COMPOSE_PROJECT_LABEL}={project}", volume], timeout=30)
        if made.returncode != 0:
            raise RuntimeError(f"docker volume create {volume} failed: {(made.stderr or made.stdout or '').strip()}")
        logger.info("Packing the seat runtime volume unless it is packed already", volume=volume, image=image,
                    image_id=image_id)
        packed = run(["docker", "run", "--rm", "-i", "--network", "none", "--entrypoint", "python3",
                      "--label", f"{COMPOSE_PROJECT_LABEL}={project}", "-v", f"{volume}:/out",
                      image, "-", "/out", image_id],
                     timeout=PACK_TIMEOUT_S, input=PACK_SCRIPT.read_text())
        if packed.returncode != 0:
            detail = (packed.stderr or packed.stdout or "").strip().splitlines()[-3:]
            logger.error("Seat runtime pack failed", volume=volume, image=image, detail=detail)
            raise RuntimeError(f"packing the seat runtime {volume} from {image} failed: {' '.join(detail)}")
        runtime = parse_manifest(packed.stdout or "", volume)
        logger.info("Seat runtime volume ready", volume=volume, loader=runtime.loader, python=runtime.python)
        return runtime

    def _prune(self, project: str, *, keep: str, run: Run) -> None:
        """Remove the project's runtime volumes of other images; one still mounted stays."""
        listed = run(["docker", "volume", "ls", "-q", "--filter", f"label={RUNTIME_LABEL}=1",
                      "--filter", f"label={COMPOSE_PROJECT_LABEL}={project}"], timeout=15)
        if listed.returncode != 0:
            logger.warning("Listing seat runtime volumes failed", project=project, error=(listed.stderr or "").strip())
            return
        for name in (line.strip() for line in (listed.stdout or "").splitlines()):
            if not name or name == keep:
                continue
            removed = run(["docker", "volume", "rm", name], timeout=30)
            if removed.returncode == 0:
                logger.info("Removed a stale seat runtime volume", volume=name)
                with self._guard:
                    self._known.pop(name, None)
            else:
                logger.info("Kept a stale seat runtime volume a seat still mounts", volume=name,
                            error=(removed.stderr or "").strip())


def _image_id(image: str, run: Run) -> str:
    inspected = run(["docker", "image", "inspect", "--format", "{{.Id}}", image], timeout=15)
    image_id = (inspected.stdout or "").strip()
    if inspected.returncode != 0 or not image_id:
        raise RuntimeError(f"the seat-runtime image {image} is not on this daemon: {(inspected.stderr or '').strip()}")
    return image_id


def _volume_exists(volume: str, run: Run) -> bool:
    return run(["docker", "volume", "inspect", volume], timeout=15).returncode == 0


_volumes: Optional[SeatRuntimeVolumes] = None
_volumes_guard = WorkerLock()


def ensure_seat_runtime(image: str, *, project: str, run: Run) -> SeatRuntime:
    """This process's ``SeatRuntimeVolumes.ensure``: the runtime volume of the seat-runtime image ``image``."""
    global _volumes
    with _volumes_guard:
        if _volumes is None:
            _volumes = SeatRuntimeVolumes()
        volumes = _volumes
    return volumes.ensure(image, project=project, run=run)


def reset_seat_runtimes() -> None:
    """Forget every known runtime volume (tests)."""
    global _volumes
    with _volumes_guard:
        _volumes = None


__all__: List[str] = [
    "RUNTIME_MOUNT",
    "SeatRuntime",
    "SeatRuntimeVolumes",
    "ensure_seat_runtime",
    "parse_manifest",
    "reset_seat_runtimes",
    "runtime_volume_name",
]
