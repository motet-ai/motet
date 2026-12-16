"""
Motet - Docker Seat Lifecycle Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    The Docker seat backend's start, stop and restart of a Compose worker's
    existing container, through the seat backend contract: a blank worker
    start (``start_seat`` with ``SeatStart(blank=True)``) starts the
    container if it is stopped, ``stop_seat`` stops it if it is running
    (``discarded``, note ``compose_service``: the platform keeps nothing of
    it), and ``restart_seat`` restarts it. Each answers ``success`` False with an
    error when the container cannot be found or the Docker CLI fails. Also
    the lifecycle backend factory: Docker by default and by name, and an
    unknown name refused.

Dependencies:
    - motet.core.distributed.seats.backends_docker.DockerSeatBackend:
      start_seat, stop_seat, restart_seat
    - motet.core.distributed.seats.backends: get_lifecycle_backend and
      ENV_LIFECYCLE_BACKEND
    - motet.core.distributed.seats.roles.SeatStart

Usage:
    pytest tests/unit/distributed/test_docker_seat_lifecycle.py -q

Notes:
    - The Docker CLI is faked by patching ``_run_docker_cli``,
      ``_get_worker_container`` and ``_is_container_running``; nothing here
      touches a daemon.
    - The container name ``motet_dev-worker-1-1`` stands for a Compose
      worker's container.
"""

from __future__ import annotations

import os
from typing import Iterator, List, Optional
from unittest.mock import MagicMock, patch

import pytest

from motet.core.distributed.seats.backends import ENV_LIFECYCLE_BACKEND, get_lifecycle_backend
from motet.core.distributed.seats.backends_docker import DockerSeatBackend
from motet.core.distributed.seats.roles import WORKER_ROLE, SeatStart

CONTAINER = "motet_dev-worker-1-1"
SEAT_ID = "core_worker1"


class _Docker:
    """The backend with its container lookup, running check and Docker CLI faked."""

    def __init__(self, container: Optional[str], running: Optional[bool], returncode: int = 0, stderr: str = "") -> None:
        self.backend = DockerSeatBackend()
        self.container = container
        self.running = running
        self.result = MagicMock(returncode=returncode, stdout="", stderr=stderr)
        self.calls: List[List[str]] = []

    def run(self, args: List[str], *, timeout: int) -> MagicMock:
        self.calls.append(list(args))
        return self.result


@pytest.fixture
def docker(request: pytest.FixtureRequest) -> Iterator[_Docker]:
    fake = _Docker(**getattr(request, "param", {"container": CONTAINER, "running": False}))
    with patch.object(fake.backend, "_get_worker_container", return_value=fake.container), \
            patch.object(fake.backend, "_is_container_running", return_value=fake.running), \
            patch("motet.core.distributed.seats.backends_docker._run_docker_cli", side_effect=fake.run):
        yield fake


def _start_blank(backend: DockerSeatBackend) -> dict:
    return backend.start_seat(SeatStart(role=WORKER_ROLE, seat_id=SEAT_ID, tenant_id="acme", blank=True))


class TestStartSeat:
    @pytest.mark.parametrize("docker", [{"container": None, "running": None}], indirect=True)
    def test_missing_container_is_an_error(self, docker: _Docker) -> None:
        result = _start_blank(docker.backend)
        assert result["success"] is False
        assert result["error"]
        assert docker.calls == []

    @pytest.mark.parametrize("docker", [{"container": CONTAINER, "running": True}], indirect=True)
    def test_running_container_is_left_alone(self, docker: _Docker) -> None:
        result = _start_blank(docker.backend)
        assert result["success"] is True
        assert result["note"] == "already_running"
        assert result["container"] == CONTAINER
        assert result["shelf"] == "blank"
        assert docker.calls == []

    def test_stopped_container_is_started(self, docker: _Docker) -> None:
        result = _start_blank(docker.backend)
        assert result["success"] is True
        assert result["method"] == "docker_start"
        assert docker.calls == [["docker", "start", CONTAINER]]

    @pytest.mark.parametrize(
        "docker", [{"container": CONTAINER, "running": False, "returncode": 1, "stderr": "No such container"}], indirect=True
    )
    def test_failed_docker_start_is_an_error(self, docker: _Docker) -> None:
        result = _start_blank(docker.backend)
        assert result == {"success": False, "error": "No such container"}


class TestStopSeat:
    @pytest.mark.parametrize("docker", [{"container": None, "running": None}], indirect=True)
    def test_missing_container_is_an_error(self, docker: _Docker) -> None:
        result = docker.backend.stop_seat(SEAT_ID)
        assert result["success"] is False
        assert result["error"]

    def test_stopped_container_is_left_alone(self, docker: _Docker) -> None:
        result = docker.backend.stop_seat(SEAT_ID)
        assert result["success"] is True
        assert result["note"] == "compose_service" and result["outcome"] == "discarded"
        assert docker.calls == []

    @pytest.mark.parametrize("docker", [{"container": CONTAINER, "running": True}], indirect=True)
    def test_running_container_is_stopped_with_the_timeout(self, docker: _Docker) -> None:
        result = docker.backend.stop_seat(SEAT_ID, timeout_seconds=30)
        assert result["success"] is True and result["outcome"] == "discarded"
        assert result["method"] == "docker_stop"
        assert docker.calls == [["docker", "stop", "-t", "30", CONTAINER]]


class TestRestartSeat:
    @pytest.mark.parametrize("docker", [{"container": None, "running": None}], indirect=True)
    def test_missing_container_is_an_error(self, docker: _Docker) -> None:
        result = docker.backend.restart_seat(SEAT_ID)
        assert result["success"] is False
        assert result["error"]

    def test_container_is_restarted(self, docker: _Docker) -> None:
        result = docker.backend.restart_seat(SEAT_ID)
        assert result["success"] is True
        assert result["method"] == "docker_restart"
        assert docker.calls == [["docker", "restart", CONTAINER]]


class TestGetLifecycleBackend:
    def test_docker_is_the_default(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != ENV_LIFECYCLE_BACKEND}
        with patch.dict(os.environ, env, clear=True):
            assert isinstance(get_lifecycle_backend(), DockerSeatBackend)

    def test_docker_by_name(self) -> None:
        with patch.dict(os.environ, {ENV_LIFECYCLE_BACKEND: "docker"}):
            assert isinstance(get_lifecycle_backend(), DockerSeatBackend)

    def test_unknown_name_is_refused(self) -> None:
        with patch.dict(os.environ, {ENV_LIFECYCLE_BACKEND: "http"}):
            with pytest.raises(ValueError, match="'http'.*known backends: docker, firecracker"):
                get_lifecycle_backend()
