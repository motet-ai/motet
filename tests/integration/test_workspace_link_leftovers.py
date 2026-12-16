"""
Motet - Docker workspace link leftovers: the container's server, over the link, ends what each call leaves and keeps its managed processes

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    The Docker workspace seat's process as the backend runs it: the link
    server, the link layer, the command runner and the managed processes'
    parts copied flat into one folder under their container names, started as
    ``python3 _workspace_server.py`` with the link secret and port in its
    environment (``main``: the subreaper and the sweep). The worker's own
    link client (``workspace_seat_client._exchange``) sends ``bash -lc``
    calls that leave processes behind: ``sleep &`` holding the call's
    output, a redirected ``nohup``, ``setsid``, a double fork and a
    redirected ``python3 -m http.server``. The next call finds none of them
    running and gets "connection refused" on the server's port; the
    server's log names what each sweep killed. A managed process (the
    link's ``process`` request) started in one request is listed, read and
    stopped by later ones, answers on its port across calls and their
    sweeps while a call's own leftover still dies, and ``python3 -i``
    started with stdin answers a ``write`` in the next ``read``.

Dependencies:
    - motet.core.distributed.seats.backends_docker: ``_workspace_link_files``
      and ``_container_file_name``, the files and names a workspace
      container is given
    - motet.core.execution.workspace_seat_client: ``_exchange``, the link
      client the worker uses
    - Linux ``/proc`` and a writable ``/scratch`` (the test-runner container)

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \
        pytest tests/integration/test_workspace_link_leftovers.py -q

Notes:
    - ``main`` serves ``/scratch`` as the container does; the test makes a
      folder of its own under it and removes it.
    - Each left-behind process carries a unique ``sleep`` length; the probe
      call scans ``/proc/*/cmdline`` for them.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator

import pytest

from motet.core.distributed.seats.backends_docker import _container_file_name, _workspace_link_files
from motet.core.execution.workspace_seat_client import _exchange

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not os.access("/", os.W_OK),
    reason="the container's server needs Linux and a writable /scratch",
)

SECRET = "leftovers-secret"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture()
def link() -> Iterator[Dict[str, Any]]:
    """The workspace container's process, from flat copies of its files, and the link to it."""
    folder = Path(tempfile.mkdtemp(prefix="motet-workspace-link-"))
    for path in _workspace_link_files():
        shutil.copyfile(path, folder / _container_file_name(path))
    port = _free_port()
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "MOTET_WORKSPACE_LINK_SECRET": SECRET,
           "MOTET_WORKSPACE_LINK_PORT": str(port)}
    log = folder / "server.log"
    with open(log, "wb") as out:
        server = subprocess.Popen([sys.executable, str(folder / "_workspace_server.py")], cwd=str(folder),
                                  env=env, stdout=out, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 15
        while b"WORKSPACE_SERVING" not in log.read_bytes():
            assert server.poll() is None and time.monotonic() < deadline, log.read_text()
            time.sleep(0.05)
        yield {"host": "127.0.0.1", "port": port, "secret": SECRET, "proof": "tls-psk", "log": log, "cwd": f"/scratch/leftovers-{uuid.uuid4().hex[:8]}"}
    finally:
        server.terminate()
        server.wait(10)
        shutil.rmtree(folder, ignore_errors=True)


def _call(link: Dict[str, Any], command: str) -> Dict[str, Any]:
    header = {"type": "exec", "argv": ["bash", "-lc", command], "cwd": link["cwd"], "timeout": 30}
    answer, _ = _exchange(link, header, [], timeout_s=60)
    assert answer.get("type") == "result", answer
    return answer


def test_nothing_a_call_leaves_behind_reaches_the_next_call(link: Dict[str, Any]) -> None:
    port = _free_port()
    connect = f"import socket; socket.create_connection(('127.0.0.1', {port}), 1).close()"
    left_behind = [
        "sleep 3201 &",
        "nohup sleep 3202 > /dev/null 2>&1 &",
        "setsid sleep 3203 > /dev/null 2>&1 < /dev/null &",
        "( setsid sh -c 'sleep 3204 &' > /dev/null 2>&1 < /dev/null & )",
        f"python3 -m http.server {port} --bind 127.0.0.1 > serve.log 2>&1 & "
        f"for _ in $(seq 100); do python3 -c \"{connect}\" 2>/dev/null && exit 0; sleep 0.1; done; exit 1",
    ]
    try:
        for command in left_behind:
            assert _call(link, command)["exit_code"] == 0, command
        probe = _call(link, (
            "for f in /proc/[0-9]*/cmdline; do tr '\\0' ' ' < $f 2>/dev/null; echo; done "
            "| grep -E 'sleep 320[1-4]|http.server' | grep -v grep || true; "
            f"python3 -c \"{connect}\" 2>/dev/null && echo connected || echo refused"
        ))
        assert probe["stdout"].strip() == "refused", probe["stdout"]
        execs = [line for line in link["log"].read_text().splitlines() if "WORKSPACE_EXEC" in line]
        killed = [int(line.partition("leftovers_killed=")[2].split()[0]) for line in execs]
        assert len(killed) == len(left_behind) + 1, execs
        # The first held the call's output, so the runner's group kill ended it; the
        # detached ones were the sweep's (a double fork's middle shell may still be up).
        assert killed[0] == 0 and all(n >= 1 for n in killed[1:5]) and killed[5] == 0, execs
    finally:
        shutil.rmtree(link["cwd"], ignore_errors=True)


def _process(link: Dict[str, Any], **header: Any) -> Dict[str, Any]:
    answer, outputs = _exchange(link, {"type": "process", **header}, [], timeout_s=60)
    assert answer.get("type") == "result" and outputs == [], answer
    return answer


def test_a_managed_process_outlives_calls_and_their_sweeps(link: Dict[str, Any]) -> None:
    port = _free_port()
    connect = f"import socket; socket.create_connection(('127.0.0.1', {port}), 1).close()"
    try:
        started = _process(link, action="start", name="web", cwd=link["cwd"], ready_port=port,
                           argv=["bash", "-lc", f"python3 -m http.server {port} --bind 127.0.0.1"])
        assert started["ready"] is True and started["process"]["state"] == "running", started
        left = _call(link, "setsid sleep 3205 > /dev/null 2>&1 < /dev/null &")
        assert left["exit_code"] == 0
        probe = _call(link, (
            "for f in /proc/[0-9]*/cmdline; do tr '\\0' ' ' < $f 2>/dev/null; echo; done "
            "| grep -c 'sleep 320[5]' || true; "
            f"python3 -c \"{connect}\" && echo connected"
        ))
        assert probe["stdout"].split()[-1] == "connected" and probe["stdout"].split()[0] == "0", probe["stdout"]
        assert [p["name"] for p in _process(link, action="list")["processes"]] == ["web"]
        read = _process(link, action="read", name="web", wait_seconds=5)
        assert "GET /" in read["output"]["text"] or "Serving HTTP" in read["output"]["text"], read
        stopped = _process(link, action="stop", name="web")
        assert stopped["process"]["state"] == "stopped"
        after = _call(link, f"python3 -c \"{connect}\" 2>/dev/null && echo connected || echo refused")
        assert after["stdout"].strip() == "refused"
    finally:
        shutil.rmtree(link["cwd"], ignore_errors=True)


def test_python_started_with_stdin_answers_a_write_in_the_next_read(link: Dict[str, Any]) -> None:
    try:
        _process(link, action="start", name="py", cwd=link["cwd"], stdin=True, argv=["python3", "-u", "-i", "-q"])
        wrote = _process(link, action="write", name="py", text="print(6 * 7)\n")
        text = ""
        for _ in range(5):
            text += _process(link, action="read", name="py", offset=wrote["offset"] + len(text.encode()),
                             wait_seconds=5)["output"]["text"]
            if "42" in text:
                break
        assert "42" in text and "print(6 * 7)" not in text
        _process(link, action="stop", name="py")
    finally:
        shutil.rmtree(link["cwd"], ignore_errors=True)
