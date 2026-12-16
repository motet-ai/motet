"""
Motet - Docker seat stack ownership tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Two Compose stacks on one Docker daemon mint seats under the same ids,
    so the same container and volume names. Each seat container and volume
    carries ``motet.seat.stack``; a backend finds, lists and observes only
    its own stack's seats and ones minted without the label, never takes
    another stack's tenant Valkey name or volume, never removes another
    stack's volume, and labels what it mints. A backend that cannot tell
    its own stack removes no container or volume labelled with any stack.

Dependencies:
    - motet.core.distributed.seats.backends_docker: DockerSeatBackend and its stack helpers

Usage:
    pytest tests/unit/distributed/test_docker_seat_stacks.py -q

Notes:
    - ``_run_docker_cli`` and ``_docker_inspect`` are fakes over a dict of
      containers and volumes; the stack is set with
      ``MOTET_LIFECYCLE_DOCKER_COMPOSE_PROJECT``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

import motet.core.distributed.seats.backends_docker as docker_mod
from motet.core.distributed.seats.backends_docker import SEAT_LABEL_ID, SEAT_LABEL_STACK, DockerSeatBackend
from motet.core.distributed.seats.lifecycle import SeatStart
from motet.core.distributed.seats.roles import VALKEY_SEAT_ROLE, valkey_seat_id

OURS, THEIRS = "motet_dev", "motet_probe"


@pytest.fixture(autouse=True)
def _stack(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(docker_mod.COMPOSE_PROJECT_ENV, OURS)


class _Daemon:
    """Containers and volumes by name, each with its labels; records every CLI call."""

    def __init__(self) -> None:
        self.containers: Dict[str, Dict[str, str]] = {}
        self.volumes: Dict[str, Dict[str, str]] = {}
        self.ran: List[List[str]] = []

    def cli(self, args: List[str], timeout: float = 0) -> SimpleNamespace:
        self.ran.append(list(args))
        if args[:2] == ["docker", "ps"]:
            fmt = args[args.index("--format") + 1]
            wanted = next((a.split("=", 2)[2] for a in args if a.startswith(f"label={SEAT_LABEL_ID}=")), None)
            rows = []
            for name, labels in self.containers.items():
                if SEAT_LABEL_ID not in labels or (wanted is not None and labels[SEAT_LABEL_ID] != wanted):
                    continue
                row = fmt.replace("{{.Names}}", name)
                for key, value in list(labels.items()) + [(SEAT_LABEL_STACK, labels.get(SEAT_LABEL_STACK, ""))]:
                    row = row.replace('{{.Label "' + key + '"}}', value)
                rows.append(row.replace('{{.Label "motet.seat.role"}}', "").replace('{{.Label "motet.seat.tenant"}}', ""))
            return SimpleNamespace(returncode=0, stdout="\n".join(rows), stderr="")
        if args[:3] == ["docker", "volume", "inspect"]:
            labels = self.volumes.get(args[3])
            return SimpleNamespace(returncode=0 if labels is not None else 1,
                                   stdout=json.dumps([{"Name": args[3], "Labels": labels}]) if labels is not None else "",
                                   stderr="")
        if args[:3] == ["docker", "volume", "create"]:
            self.volumes.setdefault(args[-1], _labels(args))
        if args[:3] == ["docker", "run", "-d"]:
            self.containers[args[args.index("--name") + 1]] = _labels(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def inspect(self, name: str) -> Optional[Dict[str, Any]]:
        labels = self.containers.get(name)
        return None if labels is None else {"Config": {"Labels": labels}}


def _labels(args: List[str]) -> Dict[str, str]:
    return dict(a.split("=", 1) for i, a in enumerate(args) if i and args[i - 1] == "--label")


@pytest.fixture
def daemon(monkeypatch: pytest.MonkeyPatch) -> _Daemon:
    d = _Daemon()
    monkeypatch.setattr(docker_mod, "_run_docker_cli", d.cli)
    monkeypatch.setattr(docker_mod, "_docker_inspect", d.inspect)
    return d


def _backend() -> DockerSeatBackend:
    return DockerSeatBackend.__new__(DockerSeatBackend)


def test_a_stack_owns_its_own_and_unlabelled_seats_only(monkeypatch: pytest.MonkeyPatch) -> None:
    assert docker_mod._stack_is_ours(OURS) and docker_mod._stack_is_ours("")
    assert not docker_mod._stack_is_ours(THEIRS)
    assert docker_mod._stack_labels() == ["--label", f"{SEAT_LABEL_STACK}={OURS}"]
    monkeypatch.setenv(docker_mod.COMPOSE_PROJECT_ENV, "")
    monkeypatch.setattr(docker_mod, "_own_project", "")
    # With no setting the project is read from this process's own container (HOSTNAME, set inside
    # a container): here that container cannot be inspected, so the project stays unknown.
    monkeypatch.setattr(docker_mod, "_docker_inspect", lambda name: None)
    assert docker_mod._stack_is_ours(THEIRS) and docker_mod._stack_labels() == []


def test_lookups_and_listings_skip_another_stacks_seat_of_the_same_id(daemon: _Daemon,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    daemon.containers["motet-seat-manager_acme"] = {SEAT_LABEL_ID: "manager_acme", SEAT_LABEL_STACK: THEIRS}
    daemon.containers["motet-seat-core_1"] = {SEAT_LABEL_ID: "core_1"}  # minted before the label
    backend = _backend()
    assert backend._get_seat_container("manager_acme") is None
    assert backend._get_seat_container("core_1") == "motet-seat-core_1"
    assert backend.running_seat_ids() == {"core_1"}
    monkeypatch.setattr(DockerSeatBackend, "_stale_running_seats", lambda self, seats: [])
    observed = backend.observe_host()
    assert observed is not None and observed["running_seat_ids"] == ["core_1"]


def _valkey_start(seat_id: str) -> SeatStart:
    return SeatStart(role=VALKEY_SEAT_ROLE, seat_id=seat_id, tenant_id="operator",
                     options={"volume_id": seat_id, "valkey_password": "pw", "size_class": "xsmall"})


@pytest.mark.parametrize("held", ["container", "volume"])
def test_a_tenant_valkey_another_stack_holds_is_refused_untouched(daemon: _Daemon, monkeypatch: pytest.MonkeyPatch,
                                                                   tmp_path, held: str) -> None:
    seat_id = valkey_seat_id("operator")
    if held == "container":
        daemon.containers[f"motet-seat-{seat_id}"] = {SEAT_LABEL_ID: seat_id, SEAT_LABEL_STACK: THEIRS}
    else:
        daemon.volumes[seat_id] = {SEAT_LABEL_STACK: THEIRS}
    monkeypatch.setattr(docker_mod, "_valkey_handoff_dir", lambda: str(tmp_path))
    answer = DockerSeatBackend.start_seat(_backend(), _valkey_start(seat_id))
    assert not answer["success"] and THEIRS in answer["error"] and held in answer["error"]
    assert not [a for a in daemon.ran if a[:2] in (["docker", "rm"], ["docker", "run"], ["docker", "start"])]
    assert not (tmp_path / "operator.json").exists()


def test_a_minted_tenant_valkey_and_its_volume_carry_the_stack(daemon: _Daemon, monkeypatch: pytest.MonkeyPatch,
                                                              tmp_path) -> None:
    seat_id = valkey_seat_id("operator")
    monkeypatch.setattr(docker_mod, "_valkey_handoff_dir", lambda: str(tmp_path))
    monkeypatch.setattr(docker_mod, "_wait_valkey_ready", lambda host, password: "")
    monkeypatch.setattr(DockerSeatBackend, "_registry_start", lambda self, sid, outcome, **kw: None)
    answer = DockerSeatBackend.start_seat(_backend(), _valkey_start(seat_id))
    assert answer["success"] and answer["method"] == "docker_run"
    assert daemon.containers[f"motet-seat-{seat_id}"][SEAT_LABEL_STACK] == OURS
    assert daemon.volumes[seat_id][SEAT_LABEL_STACK] == OURS


def test_a_discard_keeps_a_volume_of_the_same_name_another_stack_owns(daemon: _Daemon,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    daemon.volumes["ws_1"] = {SEAT_LABEL_STACK: THEIRS}
    monkeypatch.setattr(DockerSeatBackend, "_withdraw_valkey_handoff", lambda self, sid: None)
    monkeypatch.setattr(DockerSeatBackend, "_settle_release", lambda self, sid, result, outcome, **kw: (outcome, []))
    answer = _backend()._remove_seat("ws_1", volume_id="ws_1")
    assert answer["success"] and "volume_deleted" not in answer
    assert ["docker", "volume", "rm", "-f", "ws_1"] not in daemon.ran


def test_a_backend_that_cannot_tell_its_stack_removes_nothing_labelled_with_one(daemon: _Daemon,
                                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(docker_mod.COMPOSE_PROJECT_ENV, "")
    monkeypatch.setattr(docker_mod, "_own_project", None)
    monkeypatch.delenv("HOSTNAME", raising=False)
    daemon.containers["motet-seat-ws_1"] = {SEAT_LABEL_ID: "ws_1", SEAT_LABEL_STACK: OURS}
    daemon.volumes["ws_1"] = {SEAT_LABEL_STACK: OURS}
    daemon.volumes["motet-seat-core_1-run"] = {}  # a run volume carries no stack
    assert docker_mod._compose_project() == ""
    error = _backend()._remove_containers("motet-seat-ws_1", seat_id="ws_1")
    assert "cannot tell its own stack" in error
    assert docker_mod._remove_volume("ws_1") == (False, "")
    assert docker_mod._remove_volume("motet-seat-core_1-run") == (True, "")
    removed = [a for a in daemon.ran if a[:2] == ["docker", "rm"] or a[:3] == ["docker", "volume", "rm"]]
    assert removed == [["docker", "volume", "rm", "-f", "motet-seat-core_1-run"]]
