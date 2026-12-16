"""
Motet - Docker Workspace Network Integration Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    A skill's network policy on a real Docker daemon. A skill whose
    install allows only ``api.deepl.com`` gets a workspace on ``--network
    none`` with its gate beside it on the bridge: the owner's link reaches
    it through the gate, a call reaches DeepL through the gate's proxy and
    not ``example.com`` or ``169.254.169.254``, a raw socket has no route,
    and the answer names what was refused. ``none`` reaches nothing; a
    workspace with no policy (the conversation's) keeps the bridge. A
    credentialed upstream's value goes to the gate and DeepL, never into
    the workspace container, the call's environment or its output.
    Drives ``DockerSeatBackend`` and the worker's ``exec_in_seat`` against
    containers it mints.

Dependencies:
    - motet.core.distributed.seats.backends_docker: DockerSeatBackend
    - motet.core.distributed.seats.registry: the in-memory registry
    - motet.core.execution.workspace_seat_client: exec_in_seat
    - the Docker CLI and daemon, ``python:3.14-slim`` (pulled if absent), and the internet

Usage:
    # as tests/integration/core/test_docker_workspace_limits.py: the test runner image on a bridge of its
    # own, with the Docker socket and a Docker CLI
    docker network create motet_ws_it
    docker run --rm --network motet_ws_it -v /var/run/docker.sock:/var/run/docker.sock \\
      -v "$PWD/bin/docker":/usr/local/bin/docker:ro -v "$PWD":/app -w /app \\
      -e PYTHONPATH=/app:/app/motet-sdk/src -e MOTET_LIFECYCLE_DOCKER_WORKSPACE_NETWORK=motet_ws_it \\
      -e MOTET_LIFECYCLE_DOCKER_COMPOSE_PROJECT=ws_it --entrypoint python motet_test-test-runner \\
      -m pytest tests/integration/core/test_docker_workspace_network.py -q -p no:cacheprovider

Notes:
    - Marked ``requires_docker``: skipped unless the Docker CLI reaches a
      daemon and ``MOTET_LIFECYCLE_DOCKER_WORKSPACE_NETWORK`` names the
      bridge this process is on (the link is reached by container name).
    - DeepL answers 403 without a key: an HTTP status from DeepL is the
      proof the call reached it. With a key it cannot use it says so ("provided
      API key is invalid"), not that the header is missing: the proof the
      gate's proxy sent it.
    - Every workspace it mints is discarded, containers and volumes, at the end.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from typing import Any, Dict, Iterator, Optional

import pytest

from motet.core.distributed.seats import backends_docker as bd
from motet.core.distributed.seats.backends import SeatStart
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.execution import workspace_seat_client as wsc
from motet.core.execution.models import ExecutionRequest, ExecutionResult

IMAGE = "python:3.14-slim"
DEEPL = {"mode": "hosts", "hosts": ["api.deepl.com"]}
NONE = {"mode": "none", "hosts": []}
REACH = r'''
import json, socket, urllib.error, urllib.request
def get(url):
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            return f"HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}"
    except Exception as e:
        return f"{type(e).__name__}: {e}"
out = {"deepl": get("https://api.deepl.com/v2/languages"), "example": get("https://example.com/"),
       "metadata": get("http://169.254.169.254/latest/meta-data/")}
s = socket.socket(); s.settimeout(3)
try:
    s.connect(("1.1.1.1", 443)); out["direct"] = "connected"
except OSError as e:
    out["direct"] = f"{type(e).__name__}: {e}"
print(json.dumps(out))
'''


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

    def start(self, name: str, network: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        seat_id = f"workspace_it{self.tag}{name}"
        opts = dict(image_stack="python-minimal", volume_id=f"ws-it-{self.tag}-{name}", workspace_key=seat_id,
                    owner_seat_id="core_it", conversation_id="c-it", oci_image_ref=IMAGE, call_id=f"cmd-{name}",
                    bundle_id="deepl", skill_name="translate", network=network)
        answer = self.backend.start_seat(SeatStart(role="workspace", seat_id=seat_id, tenant_id="itdocker", options=opts))
        assert answer["success"], answer
        self.minted.append((seat_id, opts["volume_id"]))
        return {**answer["link"], "seat_id": seat_id, "network": network}

    @staticmethod
    def run(link: Dict[str, Any], argv: list, upstreams: Optional[list] = None) -> ExecutionResult:
        session = wsc.WorkspaceSeat({"conversation_id": "c-it"}, call_id="it")
        session.fresh_link = link
        return wsc.exec_in_seat(session, ExecutionRequest(argv=argv, cwd="/scratch", timeout_seconds=60,
                                                          network=link["network"]), upstreams=upstreams)

    def reach(self, link: Dict[str, Any]) -> Dict[str, str]:
        result = self.run(link, ["python3", "-c", REACH])
        assert result.exit_code == 0 and not result.error, (result.error, result.stderr)
        return json.loads(result.stdout)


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


def test_a_skill_limited_to_deepl_reaches_deepl_through_its_gate_and_nothing_else(workspaces: _Workspaces) -> None:
    link = workspaces.start("deepl", DEEPL)
    assert link["host"].endswith("-gate")
    reached = workspaces.reach(link)
    assert reached["deepl"].startswith("HTTP ")  # DeepL's own answer: the tunnel reached it
    assert "403 example.com refused: not one of the hosts allowed here (api.deepl.com)" in reached["example"]
    assert reached["metadata"] == "HTTP 403"
    assert reached["direct"].startswith("OSError")  # no route: the container has no network of its own
    result = workspaces.run(link, ["python3", "-c", REACH])
    assert {row["host"] for row in result.network_refused} == {"example.com", "169.254.169.254"}


def test_a_skill_with_no_network_reaches_nothing_and_a_workspace_with_no_policy_keeps_the_bridge(
        workspaces: _Workspaces) -> None:
    none = workspaces.reach(workspaces.start("none", NONE))
    assert all("no network is allowed here" in none[k] or none[k] == "HTTP 403" for k in ("deepl", "example", "metadata"))
    assert none["direct"].startswith("OSError")
    own = workspaces.start("own", None)
    assert not own["host"].endswith("-gate")
    assert workspaces.reach(own)["example"] == "HTTP 200"


KEY = "it-not-a-deepl-key-" + uuid.uuid4().hex
CALL_DEEPL = r'''
import json, os, urllib.error, urllib.request
base = os.environ["MOTET_UPSTREAM_DEEPL"]
try:
    with urllib.request.urlopen(base + "/v2/languages", timeout=15) as r:
        body = r.read().decode()
except urllib.error.HTTPError as e:
    body = e.read().decode()
print(json.dumps({"base": base, "deepl": body, "env": dict(os.environ)}))
'''


def test_a_credentialed_upstream_reaches_deepl_with_the_key_and_the_workspace_never_holds_it(
        workspaces: _Workspaces) -> None:
    link = workspaces.start("cred", DEEPL)
    upstreams = [{"name": "deepl", "host": "api.deepl.com", "header": "Authorization",
                  "value": f"DeepL-Auth-Key {KEY}"}]
    result = workspaces.run(link, ["python3", "-c", CALL_DEEPL], upstreams=upstreams)
    assert result.exit_code == 0 and not result.error, (result.error, result.stderr)
    out = json.loads(result.stdout)
    assert out["base"] == "http://127.0.0.1:18080/deepl"
    assert "provided API key is invalid" in out["deepl"]  # DeepL got the key the gate's proxy added
    assert KEY not in result.stdout and KEY not in result.stderr
    # Not in the workspace container's environment or any of its processes' (the gate took it off the header).
    container = f"motet-seat-{link['seat_id']}"
    inspect = subprocess.run(["docker", "inspect", container], capture_output=True, text=True, timeout=60).stdout
    procs = subprocess.run(["docker", "exec", container, "sh", "-c", "cat /proc/[0-9]*/environ /proc/[0-9]*/cmdline"],
                           capture_output=True, text=True, timeout=60).stdout
    assert KEY not in inspect and KEY not in procs
    # A later call that sends none keeps the gate's: a script started earlier still reaches DeepL with it.
    again = json.loads(workspaces.run(link, ["python3", "-c", CALL_DEEPL]).stdout)
    assert "provided API key is invalid" in again["deepl"]
