"""
Motet - Docker seat template resolution unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    The Docker seat backend picks the reference container a seat clones
    from its own Compose project only: never another project's container on
    the same daemon (the shared test stack, another worktree's stack). A
    running template wins over a stopped one; the explicit per-role
    setting wins over both. A project read is kept; a read that finds none
    is asked again on the next call and logged once.

Dependencies:
    - pytest (monkeypatch)
    - motet.core.distributed.seats.backends_docker

Usage:
    pytest tests/unit/distributed/test_docker_seat_template.py -q

Notes:
    - ``_run_docker_cli`` is faked: it applies the ``--filter label=`` arguments
      to an in-file container list, so the test checks the filter the
      backend sends as well as the pick.
"""

from __future__ import annotations

import subprocess
from typing import Any, Dict, List, Optional

import pytest

from motet.core.distributed.seats import backends_docker as wl

_CONTAINERS: List[Dict[str, Any]] = [
    {"name": "motet_test-worker-1-1", "state": "exited",
     "labels": {"com.docker.compose.service": "worker-1", "com.docker.compose.project": "motet_test"}},
    {"name": "motet_dev-worker-1-1", "state": "running",
     "labels": {"com.docker.compose.service": "worker-1", "com.docker.compose.project": "motet_dev"}},
    {"name": "other-worker-1-1", "state": "running",
     "labels": {"com.docker.compose.service": "worker-1", "com.docker.compose.project": "other"}},
    {"name": "other-worker-1-2", "state": "exited",
     "labels": {"com.docker.compose.service": "worker-1", "com.docker.compose.project": "other2"}},
]


def _fake_ps(containers: List[Dict[str, Any]]):
    def run(args: List[str], *, timeout: int) -> subprocess.CompletedProcess:
        filters = [args[i + 1] for i, a in enumerate(args) if a == "--filter"]
        wanted = [f.removeprefix("label=").split("=", 1) for f in filters]
        rows = [c for c in containers if all(c["labels"].get(k) == v for k, v in wanted)]
        fmt = args[args.index("--format") + 1]
        lines = [f"{c['name']}\t{c['state']}" if "State" in fmt else c["name"] for c in rows]
        return subprocess.CompletedProcess(args, 0, stdout="\n".join(lines) + "\n", stderr="")

    return run


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wl, "_own_project", None)
    monkeypatch.delenv(wl.COMPOSE_PROJECT_ENV, raising=False)
    monkeypatch.delenv("MOTET_LIFECYCLE_DOCKER_TEMPLATE_WORKER", raising=False)
    monkeypatch.setattr(wl, "_run_docker_cli", _fake_ps(_CONTAINERS))


def test_template_comes_from_the_platform_containers_own_project(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the test stack's worker listed first, a motet_dev platform still clones motet_dev's worker."""
    monkeypatch.setenv("HOSTNAME", "74140e205aba")
    monkeypatch.setattr(wl, "_docker_inspect", lambda name: {
        "Config": {"Labels": {"com.docker.compose.project": "motet_dev"}},
    } if name == "74140e205aba" else None)

    assert wl._resolve_seat_template("worker") == "motet_dev-worker-1-1"
    assert wl._resolve_seat_template("bundle") == "motet_dev-worker-1-1"


def test_project_setting_wins_over_the_containers_label(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(wl.COMPOSE_PROJECT_ENV, "other")
    monkeypatch.setattr(wl, "_docker_inspect", lambda name: pytest.fail("the setting needs no inspect"))

    assert wl._resolve_seat_template("worker") == "other-worker-1-1"


def test_no_template_in_the_project_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Another project's worker is never borrowed: the role has no template and the mint says so."""
    monkeypatch.setenv(wl.COMPOSE_PROJECT_ENV, "imf_ec2")

    assert wl._resolve_seat_template("worker") is None


def test_running_template_wins_over_a_stopped_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """A process outside Compose (no project known) still prefers a running container."""
    monkeypatch.delenv("HOSTNAME", raising=False)

    assert wl._resolve_seat_template("worker") in {"motet_dev-worker-1-1", "other-worker-1-1"}
    assert wl._resolve_seat_template("worker") != "motet_test-worker-1-1"


def test_explicit_template_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_LIFECYCLE_DOCKER_TEMPLATE_WORKER", "my-template")

    assert wl._resolve_seat_template("worker") == "my-template"


def test_own_project_is_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[str] = []
    monkeypatch.setenv("HOSTNAME", "abc")

    def inspect(name: str) -> Dict[str, Any]:
        calls.append(name)
        return {"Config": {"Labels": {"com.docker.compose.project": "motet_dev"}}}

    monkeypatch.setattr(wl, "_docker_inspect", inspect)

    assert wl._compose_project() == "motet_dev"
    assert wl._compose_project() == "motet_dev"
    assert calls == ["abc"]


def test_a_project_that_cannot_be_read_is_asked_again_and_logged_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[str] = []
    warned: List[str] = []
    found: Dict[str, Any] = {}
    monkeypatch.setenv("HOSTNAME", "abc")
    monkeypatch.setattr(wl, "_unknown_project_logged", False)
    monkeypatch.setattr(wl.logger, "warning", lambda event, **kw: warned.append(event))

    def inspect(name: str) -> Optional[Dict[str, Any]]:
        calls.append(name)
        return found or None

    monkeypatch.setattr(wl, "_docker_inspect", inspect)

    assert wl._compose_project() == "" and wl._compose_project() == ""
    assert calls == ["abc", "abc"] and warned == ["docker_seat_compose_project_unknown"]
    found.update({"Config": {"Labels": {"com.docker.compose.project": "motet_dev"}}})
    assert wl._compose_project() == "motet_dev" and wl._compose_project() == "motet_dev"
    assert calls == ["abc", "abc", "abc"]
