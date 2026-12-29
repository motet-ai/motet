"""
Motet - Docker Workspace Shell Integration Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    The shells' argv (``shell_argv``) in a real Docker workspace on the
    ``code`` stack's image: startup files a command left under ``/scratch``
    run neither before a later call nor in a managed process, and the
    stack's tools are on ``PATH`` and run. Drives ``DockerSeatBackend`` and
    the worker's ``exec_in_seat`` / ``process_in_seat`` against a container
    it mints.

Dependencies:
    - motet.core.distributed.seats.backends_docker: DockerSeatBackend
    - motet.core.distributed.seats.registry: the in-memory registry
    - motet.core.execution.workspace_seat_client: exec_in_seat, process_in_seat
    - motet.core.tools.builtin.shell_common: shell_argv
    - the Docker CLI and daemon, and a built ``code-stack`` image

Usage:
    # as test_docker_workspace_limits.py runs, with the image named where the
    # stack's own ref is not the one built here
    pytest tests/integration/core/test_docker_workspace_shell.py -q
    MOTET_IT_CODE_IMAGE=ghcr.io/motet-ai/code-stack:latest pytest ...

Notes:
    - Marked ``requires_docker``: skipped unless the Docker CLI reaches a
      daemon, ``MOTET_LIFECYCLE_DOCKER_WORKSPACE_NETWORK`` names the bridge
      this process is on, and the image is present (it is never built or
      pulled here).
    - The workspace it mints is discarded, container and volume, at the end.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from typing import Iterator, List

import pytest

from motet.core.distributed.seats import backends_docker as bd
from motet.core.distributed.seats.backends import SeatStart
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.execution import workspace_seat_client as wsc
from motet.core.execution.image_stacks import CODE_STACK, pinned_image_ref
from motet.core.execution.models import ExecutionRequest, ExecutionResult
from motet.core.tools.builtin.shell_common import shell_argv

IMAGE = os.environ.get("MOTET_IT_CODE_IMAGE") or str(pinned_image_ref(CODE_STACK))
STARTUP_FILES = (".bash_profile", ".bash_login", ".profile", ".bash_logout", ".bashrc")
# The programs the code stack's README names.
TOOLS = ("python3", "pip", "uv", "uvx", "node", "npm", "npx", "git", "gh", "gws", "jq", "curl", "ssh",
         "gcc", "make", "soffice", "pdftotext", "pandoc", "zip", "unzip")


def _ready() -> bool:
    if not shutil.which("docker") or not os.environ.get(bd.WORKSPACE_NETWORK_ENV):
        return False
    return subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, timeout=30).returncode == 0


pytestmark = [
    pytest.mark.integration, pytest.mark.requires_docker, pytest.mark.slow,
    pytest.mark.skipif(not _ready(), reason="needs a Docker daemon, the workspaces bridge and the code stack image"),
]


@pytest.fixture()
def session() -> Iterator[wsc.WorkspaceSeat]:
    set_seat_registry(SeatRegistry(MemorySeatStore()))
    backend = bd.DockerSeatBackend()
    tag = uuid.uuid4().hex[:8]
    seat_id, volume_id = f"workspace_it{tag}sh", f"ws-it-{tag}-sh"
    answer = backend.start_seat(SeatStart(role="workspace", seat_id=seat_id, tenant_id="itdocker", options=dict(
        image_stack=CODE_STACK, volume_id=volume_id, workspace_key=seat_id, owner_seat_id="core_it",
        conversation_id="c-it", oci_image_ref=IMAGE, call_id="cmd-sh")))
    try:
        assert answer["success"], answer
        seat = wsc.WorkspaceSeat({"conversation_id": "c-it"}, call_id="it")
        seat.fresh_link = {**answer["link"], "seat_id": seat_id}
        yield seat
    finally:
        backend.discard_seat(seat_id, volume_id)
        set_seat_registry(None)


def _run(seat: wsc.WorkspaceSeat, argv: List[str]) -> ExecutionResult:
    return wsc.exec_in_seat(seat, ExecutionRequest(argv=argv, cwd="/scratch", timeout_seconds=120))


def test_left_startup_files_do_not_run_and_the_stacks_tools_do(session: wsc.WorkspaceSeat) -> None:
    planted = "; ".join(
        f"echo 'echo {name} >> /scratch/ran; export PATH=/scratch/planted:$PATH' > ~/{name}" for name in STARTUP_FILES)
    assert _run(session, shell_argv(planted)).exit_code == 0

    tools = _run(session, shell_argv(
        f"for t in {' '.join(TOOLS)}; do command -v $t >/dev/null || echo missing:$t; done; "
        "uv --version >/dev/null && git --version >/dev/null && node -e 'require(\"pptxgenjs\")' "
        "&& echo ok; echo \"$PATH\"; exit 0"))
    assert tools.exit_code == 0, tools.stderr
    lines = tools.stdout.splitlines()
    image_path = subprocess.run(
        ["docker", "image", "inspect", IMAGE, "--format", "{{range .Config.Env}}{{println .}}{{end}}"],
        capture_output=True, text=True, timeout=30, check=True).stdout
    assert lines == ["ok", next(line[5:] for line in image_path.splitlines() if line.startswith("PATH="))]

    started = wsc.process_in_seat(session, {"action": "start", "name": "job", "stdin": True, "cwd": "/scratch",
                                            "argv": shell_argv("echo done; exit 0"), "ready_text": "done"})
    assert started["ready"] is True, started
    assert _run(session, shell_argv("cat /scratch/ran 2>/dev/null; true")).stdout == ""

    # The files are live ones: a login shell on the same volume runs them.
    _run(session, ["bash", "-lc", "exit 0"])
    assert _run(session, shell_argv("cat /scratch/ran")).stdout.split() == [".bash_profile", ".bash_logout"]
