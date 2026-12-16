"""
Motet - Docker Workspace Limit Integration Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    A Docker workspace on a real daemon takes its kind's size: the
    container's memory, CPU and process limits are the class's, a call that
    allocates past the memory is killed and its answer names the cause, a
    fork bomb meets the process limit and the link still answers, and on a
    volume with no quota the soft disk check kills a call that takes
    ``/scratch`` past its size, refuses a write while it is over, and lets a
    call free space, and every answer reports that measure against the
    limit as ``/scratch``'s use. Drives ``DockerSeatBackend`` and the worker's
    ``exec_in_seat`` / ``write_in_seat`` against containers it mints.

Dependencies:
    - motet.core.distributed.seats.backends_docker: DockerSeatBackend
    - motet.core.distributed.seats.registry: the in-memory registry
    - motet.core.execution.workspace_seat_client: exec_in_seat, write_in_seat
    - the Docker CLI and daemon, and ``python:3.14-slim`` (pulled if absent)

Usage:
    # the test runner image on a bridge of its own, with the Docker socket and
    # a Docker CLI (the platform image's static binary, copied to ./bin)
    docker network create motet_ws_it
    docker run --rm --network motet_ws_it -v /var/run/docker.sock:/var/run/docker.sock \\
      -v "$PWD/bin/docker":/usr/local/bin/docker:ro -v "$PWD":/app -w /app \\
      -e PYTHONPATH=/app:/app/motet-sdk/src -e MOTET_LIFECYCLE_DOCKER_WORKSPACE_NETWORK=motet_ws_it \\
      -e MOTET_LIFECYCLE_DOCKER_COMPOSE_PROJECT=ws_it --entrypoint python motet_test-test-runner \\
      -m pytest tests/integration/core/test_docker_workspace_limits.py -q -p no:cacheprovider

Notes:
    - Marked ``requires_docker``: skipped unless the Docker CLI reaches a
      daemon and ``MOTET_LIFECYCLE_DOCKER_WORKSPACE_NETWORK`` names the
      bridge this process is on (the link is reached by container name).
      The compose test runner has no Docker socket, so it skips these.
    - The disk test writes in 100 MiB pieces with ``sync`` between them:
      Docker Desktop's kernel does not write back a container's dirty
      pages, so one write larger than the workspace's memory is killed for
      memory there.
    - Every workspace it mints is discarded, container and volume, at the end.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from typing import Any, Dict, Iterator

import pytest

from motet.core.distributed.seats import backends_docker as bd
from motet.core.distributed.seats.backends import SeatStart
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.execution import workspace_seat_client as wsc
from motet.core.execution.models import ExecutionInputFile, ExecutionRequest, ExecutionResult

IMAGE = "python:3.14-slim"


def _daemon() -> bool:
    if not shutil.which("docker") or not os.environ.get(bd.WORKSPACE_NETWORK_ENV):
        return False
    return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0


pytestmark = [
    pytest.mark.integration, pytest.mark.requires_docker, pytest.mark.slow,
    pytest.mark.skipif(not _daemon(), reason="needs a Docker daemon and the workspaces bridge this process is on"),
]


class _Workspaces:
    def __init__(self) -> None:
        self.backend = bd.DockerSeatBackend()
        self.minted: list = []
        self.tag = uuid.uuid4().hex[:8]

    def start(self, name: str, **options: Any) -> Dict[str, Any]:
        seat_id = f"workspace_it{self.tag}{name}"
        opts = dict(image_stack="python-minimal", volume_id=f"ws-it-{self.tag}-{name}", workspace_key=seat_id,
                    owner_seat_id="core_it", conversation_id="c-it", oci_image_ref=IMAGE, call_id=f"cmd-{name}")
        opts.update(options)
        answer = self.backend.start_seat(SeatStart(role="workspace", seat_id=seat_id, tenant_id="itdocker", options=opts))
        assert answer["success"], answer
        self.minted.append((seat_id, opts["volume_id"]))
        return {**answer["link"], "seat_id": seat_id}

    @staticmethod
    def _session(link: Dict[str, Any]) -> wsc.WorkspaceSeat:
        session = wsc.WorkspaceSeat({"conversation_id": "c-it"}, call_id="it")
        session.fresh_link = link
        return session

    def run(self, link: Dict[str, Any], command: str, timeout: int = 60) -> ExecutionResult:
        request = ExecutionRequest(argv=["bash", "-lc", command], cwd="/scratch", timeout_seconds=timeout)
        return wsc.exec_in_seat(self._session(link), request)

    def write(self, link: Dict[str, Any], path: str, content: bytes) -> Any:
        return wsc.write_in_seat(self._session(link), [ExecutionInputFile(path=path, content=content)])

    @staticmethod
    def host_config(link: Dict[str, Any]) -> Dict[str, Any]:
        spec = json.loads(subprocess.run(["docker", "inspect", link["host"]], capture_output=True, text=True).stdout)[0]
        return {**spec["HostConfig"], "Env": dict(e.split("=", 1) for e in spec["Config"]["Env"])}


@pytest.fixture()
def workspaces() -> Iterator[_Workspaces]:
    set_seat_registry(SeatRegistry(MemorySeatStore()))
    ws = _Workspaces()
    try:
        yield ws
    finally:
        for seat_id, volume_id in ws.minted:
            ws.backend.discard_seat(seat_id, volume_id)
        set_seat_registry(None)


def test_a_workspace_takes_its_kinds_limits(workspaces: _Workspaces) -> None:
    conversation = workspaces.start("conv")
    skill = workspaces.start("skill", bundle_id="demo", skill_name="pdf")
    conv, sk = workspaces.host_config(conversation), workspaces.host_config(skill)
    assert (conv["Memory"], conv["MemorySwap"], conv["NanoCpus"], conv["PidsLimit"]) == (1 << 30, 1 << 30, 2_000_000_000, 1024)
    assert (sk["Memory"], sk["MemorySwap"], sk["NanoCpus"], sk["PidsLimit"]) == (512 << 20, 512 << 20, 1_000_000_000, 512)
    seen = workspaces.run(conversation, "cat /sys/fs/cgroup/memory.max /sys/fs/cgroup/pids.max").stdout.split()
    assert seen == [str(1 << 30), "1024"]


def test_a_call_past_its_memory_is_killed_with_the_cause_and_the_link_stays(workspaces: _Workspaces) -> None:
    link = workspaces.start("mem")
    killed = workspaces.run(link, "python3 -c 'b = bytearray(1500 << 20)'")
    assert killed.exit_code != 0 and killed.killed_for == "memory"
    assert killed.killed_note == "killed: the command ran this workspace out of memory (its 1.00 GiB limit)"
    fits = workspaces.run(link, "python3 -c 'b = bytearray(600 << 20); print(len(b))'")
    assert fits.exit_code == 0 and fits.killed_for is None and fits.stdout.strip() == str(600 << 20)


def test_a_fork_bomb_is_bounded_and_the_link_answers(workspaces: _Workspaces) -> None:
    link = workspaces.start("bomb", bundle_id="demo", skill_name="bomb")
    bomb = workspaces.run(link, "bomb() { bomb | bomb & }; bomb; sleep 5", timeout=15)
    assert bomb.error is None and "fork" in bomb.stderr
    after = workspaces.run(link, "echo still here")
    assert after.exit_code == 0 and after.stdout == "still here\n"


def test_the_soft_disk_check_where_the_volume_has_no_quota(workspaces: _Workspaces) -> None:
    link = workspaces.start("disk", bundle_id="demo", skill_name="disk")
    limit = workspaces.host_config(link)["Env"].get("MOTET_WORKSPACE_SCRATCH_LIMIT_BYTES")
    if limit is None:
        pytest.skip("this daemon's volumes take a quota: the soft check does not run")
    assert int(limit) == 2 << 30
    filled = workspaces.run(link, "for i in $(seq 1 30); do head -c 104857600 /dev/zero > f$i; sync; done; sleep 10",
                            timeout=120)
    assert filled.killed_for == "disk" and "past this workspace's 2.00 GiB" in filled.killed_note
    over = workspaces.run(link, "true")  # its measure, after the kill, has finished before the write below
    # The answer reports the soft check's walk against its limit, not the daemon's whole disk.
    assert over.scratch is not None and over.scratch.total_bytes == 2 << 30 and over.scratch.used_bytes > 2 << 30
    with pytest.raises(wsc.WorkspaceFileError, match="cannot write: /scratch holds"):
        workspaces.write(link, "note.txt", b"hello")
    freed = workspaces.run(link, "rm -f f*")
    assert freed.exit_code == 0 and freed.killed_for is None
    after = workspaces.run(link, "true")
    assert after.scratch is not None and after.scratch.used_bytes < 1 << 20
    assert workspaces.write(link, "note.txt", b"hello") == ["note.txt"]
