"""
Motet - Docker Workspace Seat Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    A workspace on the Docker substrate is a seat: a container from the
    bundle exec image on the workspaces bridge, a named volume at
    /scratch, the workspace link as its process. These tests drive
    ``DockerSeatBackend.start_seat`` (a workspace), ``stop_seat`` and
    ``discard_seat`` against a fake docker CLI (``forget_snapshot`` has no
    shelf to forget and touches nothing) and
    check what the seat registry records. A conversation delete
    (``discard_conversation_workspaces``) and a tenant delete
    (``tenant_purge.discard_tenant_seats``) remove its containers and volumes
    the same way. ``running_link`` answers a running workspace's link (its
    gate's when gated) and None for a stopped one, starting nothing.

Dependencies:
    - motet.core.distributed.seats.backends_docker: the backend under test
    - motet.core.distributed.seats.registry: the in-memory registry

Usage:
    pytest tests/unit/distributed/test_docker_workspace_seats.py -q

Notes:
    - The fake volume driver has no quota support unless ``quota`` is set,
      as Docker Desktop's ext4 has none; a size asked of a volume that
      already exists answers success, as docker's does.
    - The fake CLI answers ``network``, ``volume``, ``create``, ``cp``,
      ``start``, ``stop``, ``rm``, ``logs``, ``ps`` and ``inspect`` the way
      the backend uses them. Each start appends WORKSPACE_SERVING to the
      container's log (while ``serving``) and the log keeps every run's
      lines, as docker's does; ``logs --since`` returns only the run whose
      ``StartedAt`` it names.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.distributed.seats import backends_docker as bd
from motet.core.distributed.seats.backends import SeatStart
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry


class _Docker:
    def __init__(self) -> None:
        self.containers: Dict[str, Dict[str, Any]] = {}
        self.volumes: List[str] = []
        self.networks: List[str] = []
        self.copied: List[str] = []
        self.calls: List[List[str]] = []
        self.serving = True  # what docker logs shows for a running seat
        self.quota = False  # whether ``volume create --opt size`` is enforced (Docker Desktop's ext4: no)

    def inspect(self, name: str):
        c = self.containers.get(name)
        if c is None:
            return None
        return {"Config": {"Image": c["image"], "Env": c["env"], "Labels": c["labels"]},
                "State": {"Running": c["running"], "StartedAt": f"run-{c['starts']}"}}

    def run(self, args: List[str], timeout: int = 0, **_: Any) -> SimpleNamespace:
        self.calls.append(args)
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        verb = args[1]
        if verb == "network":
            if args[2] == "inspect":
                return ok if args[3] in self.networks else SimpleNamespace(returncode=1, stdout="", stderr="no such network")
            self.networks.append(args[-1])
            return ok
        if verb == "volume":
            if args[2] == "create":  # idempotent, as docker's is
                if any(a.startswith("size=") for a in args) and not self.quota and args[-1] not in self.volumes:
                    return SimpleNamespace(returncode=1, stdout="",
                                           stderr=f"Error response from daemon: create {args[-1]}: quota size requested but no quota support")
                if args[-1] not in self.volumes:
                    self.volumes.append(args[-1])
                return ok
            if args[2] == "inspect":
                found = args[-1] in self.volumes
                return SimpleNamespace(returncode=0 if found else 1, stdout=json.dumps([{"Labels": {}}]) if found else "",
                                       stderr="" if found else "no such volume")
            if args[2] == "rm":
                if args[-1] in self.volumes:
                    self.volumes.remove(args[-1])
                    return ok
                return ok if "-f" in args else SimpleNamespace(returncode=1, stdout="", stderr="no such volume")
        if verb == "create":
            name = args[args.index("--name") + 1]
            labels, env = {}, []
            limits = {a: args[i + 1] for i, a in enumerate(args) if a in ("--memory", "--memory-swap", "--cpus", "--pids-limit")}
            for i, a in enumerate(args):
                if a == "--label":
                    k, _, v = args[i + 1].partition("=")
                    labels[k] = v
                if a == "-e":
                    env.append(args[i + 1])
            image = args[args.index("python3") - 1]
            self.containers[name] = {"running": False, "labels": labels, "env": env, "image": image, "network": args[args.index("--network") + 1],
                                     "volume": args[args.index("-v") + 1], "cmd": args[args.index("python3"):], "starts": 0, "log": [],
                                     "limits": limits}
            return SimpleNamespace(returncode=0, stdout=name, stderr="")
        if verb == "cp":
            import os

            self.staged = sorted(os.listdir(args[2]))  # what the staging directory held when it was copied
            self.copied.append(args[-1])
            return ok
        if verb in ("start", "stop"):
            c = self.containers[args[-1]]
            c["running"] = verb == "start"
            if verb == "start":
                c["starts"] += 1
                if self.serving:
                    line = "WORKSPACE_GATE_SERVING port=7788" if args[-1].endswith("-gate") else "WORKSPACE_SERVING port=7788"
                    c["log"].append((f"run-{c['starts']}", line))
            return ok
        if verb == "rm":
            self.containers.pop(args[-1], None)
            return ok
        if verb == "logs":
            c = self.containers[args[-1]]
            since = args[args.index("--since") + 1] if "--since" in args else None
            lines = [line for run, line in c["log"] if since is None or run == since]
            return SimpleNamespace(returncode=0, stdout="".join(f"{line}\n" for line in lines), stderr="")
        if verb == "ps":
            fmt = args[args.index("--format") + 1]
            label = next((a.split("=", 1)[1] for a in args if a.startswith("label=")), "")
            key, _, want = label.partition("=")
            out = [re.sub(r'\{\{\.Label "([^"]+)"\}\}', lambda m, c=c: c["labels"].get(m.group(1), ""), fmt.replace("{{.Names}}", n))
                   for n, c in self.containers.items() if ("-a" in args or c["running"]) and c["labels"].get(key) == want]
            return SimpleNamespace(returncode=0, stdout="\n".join(out), stderr="")
        if verb == "inspect":
            name = args[-1]
            if name in self.containers:
                return SimpleNamespace(returncode=0, stdout=json.dumps([self.inspect(name)]), stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="no such container")
        raise AssertionError(f"unexpected docker call {args}")


@pytest.fixture()
def docker(monkeypatch: pytest.MonkeyPatch) -> _Docker:
    fake = _Docker()
    monkeypatch.setattr(bd, "_run_docker_cli", fake.run)
    monkeypatch.setattr(bd, "_docker_inspect", fake.inspect)
    monkeypatch.setattr(bd.DockerSeatBackend, "_is_container_running", lambda self, name: fake.containers.get(name, {}).get("running"))
    return fake


@pytest.fixture()
def registry() -> SeatRegistry:
    reg = SeatRegistry(MemorySeatStore())
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


def _start(backend: bd.DockerSeatBackend, **over: Any) -> Dict[str, Any]:
    kw = dict(tenant_id="acme", image_stack="python-minimal", volume_id="ws-acme-k1", workspace_key="k1", owner_seat_id="core_w1",
              conversation_id="c1", bundle_id="reports", skill_name="sum", oci_image_ref="reg/acme/reports@sha256:aa")
    kw.update(over)
    tenant_id = kw.pop("tenant_id")
    return backend.start_seat(SeatStart(role="workspace", seat_id="workspace_k1", tenant_id=tenant_id, options=kw))


def test_a_mint_is_a_container_from_the_bundle_image_with_the_volume_the_link_and_the_bridge(docker: _Docker, registry: SeatRegistry) -> None:
    backend = bd.DockerSeatBackend()
    answer = _start(backend)
    assert answer["success"] is True and answer["method"] == "docker_run"
    c = docker.containers["motet-seat-workspace_k1"]
    assert c["running"] and c["image"] == "reg/acme/reports@sha256:aa" and c["volume"] == "ws-acme-k1:/scratch" and c["network"] == "motet_workspaces"
    assert c["labels"]["motet.seat.role"] == "workspace" and c["labels"]["motet.seat.volume"] == "ws-acme-k1" and c["labels"]["motet.seat.image_ref"] == "reg/acme/reports@sha256:aa"
    assert docker.volumes == ["ws-acme-k1"] and docker.networks == ["motet_workspaces"]
    # The link server, the link layer, the command runner and the managed processes' parts went in flat
    # before the first start (the image has no motet package); the secret is the link's, on the container.
    assert docker.copied == ["motet-seat-workspace_k1:/motet"] and sorted(docker.staged) == [
        "_device_home.py", "_egress_forwarder.py", "_egress_intercept.py", "_egress_proxy.py", "_entry_rules.py",
        "_link_relay.py", "_process_delivered.py", "_process_managed.py", "_process_runner.py", "_seat_link.py", "_tenant_log.py",
        "_workspace_gate.py", "_workspace_server.py",
    ]
    assert c["cmd"] == ["python3", "/motet/_workspace_server.py"]
    secret = next(e.split("=", 1)[1] for e in c["env"] if e.startswith("MOTET_WORKSPACE_LINK_SECRET="))
    assert answer["link"] == {"host": "motet-seat-workspace_k1", "port": 7788, "secret": secret,
                              "proof": "tls-psk"} and len(secret) >= 24
    verbs = [a[1:3] if a[1] in ("network", "volume") else a[1:2] for a in docker.calls]
    assert verbs.index(["create"]) < docker.calls.index(next(a for a in docker.calls if a[1] == "cp")) < verbs.index(["start"])
    record = registry.get("workspace_k1")
    assert record is not None and record.role == "workspace" and record.owner == "core_w1" and record.snapshot_id == "" and record.fields["container"] == "motet-seat-workspace_k1"
    assert record.fields["volume_id"] == "ws-acme-k1" and record.fields["image"] == "reg/acme/reports@sha256:aa" and record.fields["skill_name"] == "sum"


def test_a_running_seat_is_returned_with_its_link(docker: _Docker, registry: SeatRegistry) -> None:
    backend = bd.DockerSeatBackend()
    first = _start(backend)
    again = _start(backend)
    assert again["note"] == "already_running" and again["link"] == first["link"]
    assert len(docker.volumes) == 1 and sum(1 for a in docker.calls if a[1] == "create") == 1


def test_a_stopped_workspace_wakes_with_its_volume_and_a_replaced_image_reminted(docker: _Docker, registry: SeatRegistry) -> None:
    backend = bd.DockerSeatBackend()
    _start(backend)
    stopped = backend.stop_seat("workspace_k1", tenant_id="acme")
    assert stopped["success"] is True and stopped["outcome"] == "stopped" and stopped["container"] == "motet-seat-workspace_k1"
    assert not docker.containers["motet-seat-workspace_k1"]["running"]
    record = registry.get("workspace_k1")
    assert record.state == "stopped" and record.snapshot_id == "" and record.fields["container"] == "motet-seat-workspace_k1"
    woken = _start(backend)
    assert woken["method"] == "docker_start" and woken["resumed"] is True
    assert docker.containers["motet-seat-workspace_k1"]["running"] and docker.volumes == ["ws-acme-k1"]
    # A publish pinned a new image: the stopped container is not what the workspace should run any more.
    backend.stop_seat("workspace_k1", tenant_id="acme")
    reminted = _start(backend, oci_image_ref="reg/acme/reports@sha256:bb")
    assert reminted["reminted"] == "stale_image" and docker.containers["motet-seat-workspace_k1"]["image"] == "reg/acme/reports@sha256:bb"
    assert docker.volumes == ["ws-acme-k1"]  # the volume followed the workspace through the re-mint


def test_a_woken_seat_waits_for_this_starts_serving_line_not_the_last_runs(docker: _Docker, registry: SeatRegistry,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    """A stopped container's log still holds the line its last run printed; a wake that read it dialled a link not yet listening."""
    backend = bd.DockerSeatBackend()
    _start(backend)
    backend.stop_seat("workspace_k1", tenant_id="acme")
    monkeypatch.setattr(bd, "WORKSPACE_READY_TIMEOUT_S", 0.0)
    docker.serving = False  # the woken run has not printed yet
    woken = _start(backend)
    assert woken["success"] is False and "did not serve" in woken["error"]
    logs = [a for a in docker.calls if a[1] == "logs"]
    assert logs and all(a[a.index("--since") + 1].startswith("run-") for a in logs)
    docker.serving = True
    assert _start(backend)["success"] is True


def test_a_workspace_whose_link_files_changed_is_reminted_running_or_stopped(docker: _Docker, registry: SeatRegistry,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    backend = bd.DockerSeatBackend()
    _start(backend)
    assert docker.containers["motet-seat-workspace_k1"]["labels"]["motet.seat.link_digest"] == bd._workspace_link_digest()
    monkeypatch.setattr(bd, "_workspace_link_digest", lambda: "a-new-link")
    reminted = _start(backend)
    assert reminted["reminted"] == "link_changed" and reminted["method"] == "docker_run"
    assert docker.containers["motet-seat-workspace_k1"]["labels"]["motet.seat.link_digest"] == "a-new-link"
    assert docker.volumes == ["ws-acme-k1"]


def test_forget_snapshot_has_no_shelf_and_leaves_a_stopped_workspace_alone(docker: _Docker, registry: SeatRegistry) -> None:
    backend = bd.DockerSeatBackend()
    _start(backend)
    backend.stop_seat("workspace_k1", tenant_id="acme")
    calls = len(docker.calls)
    assert backend.forget_snapshot("motet-seat-workspace_k1") == {"success": True, "note": "no_shelf"}
    assert len(docker.calls) == calls
    assert "motet-seat-workspace_k1" in docker.containers and docker.volumes == ["ws-acme-k1"]


def test_discard_removes_a_running_or_stopped_workspace_and_its_volume_and_the_record_goes(docker: _Docker, registry: SeatRegistry) -> None:
    backend = bd.DockerSeatBackend()
    _start(backend, call_id="cmd-1")
    assert registry.get("workspace_k1").fields["call_id"] == "cmd-1"  # the fresh mark
    gone = backend.discard_seat("workspace_k1", "ws-acme-k1")
    assert gone["success"] is True and gone["volume_deleted"] is True and gone["container"] == "motet-seat-workspace_k1"
    assert docker.containers == {} and docker.volumes == [] and registry.get("workspace_k1") is None
    # The image is the substrate's golden: nothing touched it.
    assert not any(a[1] in ("rmi", "image") for a in docker.calls)
    rm = next(i for i, a in enumerate(docker.calls) if a[1] == "rm")
    vol = next(i for i, a in enumerate(docker.calls) if a[1:3] == ["volume", "rm"])
    assert rm < vol  # the container (the volume's holder) goes first
    # A stopped one goes the same way; one already gone is a success.
    _start(backend, call_id="cmd-2")
    backend.stop_seat("workspace_k1", tenant_id="acme")
    assert backend.discard_seat("workspace_k1", "ws-acme-k1")["success"] is True and docker.volumes == []
    assert backend.discard_seat("workspace_k1", "ws-acme-k1")["success"] is True


def test_a_discard_whose_volume_stays_keeps_the_record_for_the_next(docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = bd.DockerSeatBackend()
    _start(backend, call_id="cmd-1")
    run = docker.run

    def volume_busy(args: List[str], timeout: int = 0, **kw: Any) -> SimpleNamespace:
        if args[1:3] == ["volume", "rm"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="volume is in use")
        return run(args, timeout, **kw)

    monkeypatch.setattr(bd, "_run_docker_cli", volume_busy)
    failed = backend.discard_seat("workspace_k1", "ws-acme-k1")
    assert failed["success"] is False and "in use" in failed["error"]
    assert registry.get("workspace_k1") is not None and registry.get("workspace_k1").state == "stopped"
    monkeypatch.setattr(bd, "_run_docker_cli", run)
    assert backend.discard_seat("workspace_k1", "ws-acme-k1")["success"] is True and registry.get("workspace_k1") is None


def test_an_unpinned_stack_with_no_ref_is_refused_and_a_link_that_never_serves_is_torn_down(docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = bd.DockerSeatBackend()
    monkeypatch.setenv("MOTET_IMAGE_STACK_PYTHON_MINIMAL", "")
    from motet.core.execution import image_stacks

    monkeypatch.setattr(image_stacks, "resolve_image_stack", lambda name, env=None: None)
    refused = _start(backend, oci_image_ref="")
    assert refused["success"] is False and "not pinned" in refused["error"]
    monkeypatch.setattr(bd, "WORKSPACE_READY_TIMEOUT_S", 0.0)
    docker.serving = False
    failed = _start(backend)
    assert failed["success"] is False and "did not serve" in failed["error"] and "motet-seat-workspace_k1" not in docker.containers
    assert registry.get("workspace_k1") is None or registry.get("workspace_k1").state != "running"


def test_concurrent_ensures_of_one_workspace_take_turns(docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review item 13: a second ensure started a container the first was still creating (before its
    link was copied in), saw it never serve, and removed it: both failed. Item 14: a reaper runs as PID 1."""
    import threading
    import time as _time

    linked: set = set()
    real_run = docker.run

    def _slow_copy(args, timeout=0, **kw):
        if args[1] == "cp":
            _time.sleep(1.0)  # the link files are still going in, longer than the ready wait below
            result = real_run(args, timeout=timeout, **kw)
            linked.add(args[-1].split(":", 1)[0])
            return result
        if args[1] == "logs":
            c = docker.containers.get(args[-1], {})
            return SimpleNamespace(returncode=0, stdout="WORKSPACE_SERVING port=7788\n" if c.get("running") and args[-1] in linked else "", stderr="")
        return real_run(args, timeout=timeout, **kw)

    monkeypatch.setattr(bd, "_run_docker_cli", _slow_copy)
    monkeypatch.setattr(bd, "WORKSPACE_READY_TIMEOUT_S", 0.5)
    backend = bd.DockerSeatBackend()
    answers: list = []
    threads = [threading.Thread(target=lambda: answers.append(_start(backend))) for _ in range(2)]
    threads[0].start(); _time.sleep(0.05); threads[1].start()
    for t in threads:
        t.join(10)
    assert [a["success"] for a in answers] == [True, True], answers
    assert sum(1 for a in docker.calls if a[1] == "create") == 1 and not any(a[1] == "rm" for a in docker.calls)
    create = next(a for a in docker.calls if a[1] == "create")
    assert "--init" in create


def test_a_conversation_delete_removes_its_containers_and_volumes(docker: _Docker, registry: SeatRegistry,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    """The control plane's delete reaches Docker through the same ``discard_seat``: container, then volume."""
    from unittest.mock import Mock

    from motet.core.distributed.seats import tenant as ts
    from motet.core.distributed.seats import workspace_tombstones
    from tests.fixtures.memory_redis import MemoryRedis

    backend = bd.DockerSeatBackend()
    lifecycle = Mock()
    lifecycle._backend = backend
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.get_lifecycle_service", lambda: lifecycle)
    redis = MemoryRedis()
    monkeypatch.setattr(workspace_tombstones, "_client", lambda: redis)
    _start(backend)  # c1's skill workspace, running
    backend.start_seat(SeatStart(role="workspace", seat_id="workspace_k2", tenant_id="acme", options=dict(
        image_stack="python-minimal", volume_id="ws-acme-k2", workspace_key="k2", owner_seat_id="core_w1",
        conversation_id="c1", bundle_id="", skill_name="", oci_image_ref="reg/code@sha256:cc")))
    backend.stop_seat("workspace_k2", tenant_id="acme")  # its own workspace, stopped
    report = ts.discard_conversation_workspaces(tenant_id="acme", conversation_ids=["c1"])
    assert sorted(report["discarded"]) == ["workspace_k1", "workspace_k2"] and report["errors"] == {}
    assert docker.containers == {} and docker.volumes == [] and registry.list(role="workspace") == []


def _env(c: Dict[str, Any]) -> Dict[str, str]:
    return dict(e.split("=", 1) for e in c["env"])


def test_a_workspace_is_limited_to_its_kinds_size_and_checks_its_disk_where_the_volume_has_no_quota(
    docker: _Docker, registry: SeatRegistry,
) -> None:
    backend = bd.DockerSeatBackend()
    _start(backend)  # a skill's workspace: small, 2 GiB
    c = docker.containers["motet-seat-workspace_k1"]
    assert c["limits"] == {"--memory": "512m", "--memory-swap": "512m", "--cpus": "1", "--pids-limit": "512"}
    assert c["labels"]["motet.seat.size"] == f"small:{2 << 30}"
    assert _env(c)["MOTET_WORKSPACE_SCRATCH_LIMIT_BYTES"] == str(2 << 30)  # no quota here: the soft check's limit
    backend.discard_seat("workspace_k1", "ws-acme-k1")
    _start(backend, bundle_id="", skill_name="")  # the conversation's: medium, 5 GiB
    c = docker.containers["motet-seat-workspace_k1"]
    assert c["limits"] == {"--memory": "1024m", "--memory-swap": "1024m", "--cpus": "2", "--pids-limit": "1024"}
    assert _env(c)["MOTET_WORKSPACE_SCRATCH_LIMIT_BYTES"] == str(5 << 30)
    # The driver was asked once, with a volume of its own.
    probes = [a for a in docker.calls if a[1:3] == ["volume", "create"] and any(x.startswith("size=") for x in a)]
    assert len(probes) == 1 and probes[0][-1].startswith("motet-quota-probe-")


def test_a_volume_quota_where_the_driver_enforces_one_and_no_soft_check(docker: _Docker, registry: SeatRegistry) -> None:
    docker.quota = True
    backend = bd.DockerSeatBackend()
    _start(backend)
    c = docker.containers["motet-seat-workspace_k1"]
    assert "MOTET_WORKSPACE_SCRATCH_LIMIT_BYTES" not in _env(c)
    made = [a for a in docker.calls if a[1:3] == ["volume", "create"] and a[-1] == "ws-acme-k1"]
    assert made and f"size={2 << 30}" in made[0]
    assert docker.volumes == ["ws-acme-k1"]  # the probe's volume went


def test_a_driver_that_cannot_be_asked_refuses_the_mint(docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    real = docker.run

    def broken(args: List[str], timeout: int = 0, **kw: Any) -> SimpleNamespace:
        if args[1:3] == ["volume", "create"] and args[-1].startswith("motet-quota-probe-"):
            return SimpleNamespace(returncode=1, stdout="", stderr="Cannot connect to the Docker daemon")
        return real(args, timeout, **kw)

    monkeypatch.setattr(bd, "_run_docker_cli", broken)
    answer = _start(bd.DockerSeatBackend())
    assert answer["success"] is False and "cannot tell whether workspace volumes take a quota" in answer["error"]
    assert docker.containers == {}


def test_a_workspace_minted_at_another_size_is_reminted_with_its_volume(docker: _Docker, registry: SeatRegistry) -> None:
    backend = bd.DockerSeatBackend()
    _start(backend)
    docker.containers["motet-seat-workspace_k1"]["labels"]["motet.seat.size"] = "large:1"
    answer = _start(backend)
    assert answer["success"] is True and answer["reminted"] == "size_changed"
    assert docker.containers["motet-seat-workspace_k1"]["labels"]["motet.seat.size"] == f"small:{2 << 30}"
    assert docker.volumes == ["ws-acme-k1"]


DEEPL = {"mode": "hosts", "hosts": ["api.deepl.com"]}


def test_a_limited_skill_gets_a_workspace_with_no_network_behind_a_gate_that_holds_its_policy(
        docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bd, "_resolve_seat_template", lambda role: "")
    backend = bd.DockerSeatBackend()
    answer = _start(backend, network=DEEPL)
    ws, gate = docker.containers["motet-seat-workspace_k1"], docker.containers["motet-seat-workspace_k1-gate"]
    assert ws["running"] and gate["running"] and ws["network"] == "none" and gate["network"] == "motet_workspaces"
    # The two share a volume: the workspace's link socket, the gate's proxy socket and its refusals.
    assert "motet-seat-workspace_k1-run:/run/motet/net" in docker.calls[[c[1:3] == ["create", "--init"] and
                                                                     "motet-seat-workspace_k1" in c for c in docker.calls].index(True)]
    assert gate["volume"] == "motet-seat-workspace_k1-run:/run/motet/net" and gate["cmd"] == ["python3", "/motet/_workspace_gate.py"]
    policy = json.dumps({"mode": "hosts", "hosts": ["api.deepl.com"]})
    assert f"MOTET_WORKSPACE_NETWORK={policy}" in gate["env"] and f"MOTET_WORKSPACE_NETWORK={policy}" in ws["env"]
    # The gate alone holds the link's secret: it speaks the link's proof and takes a request's credentialed
    # upstreams; the workspace container, which only the gate reaches over its socket, is given none.
    secret = next(e.split("=", 1)[1] for e in gate["env"] if e.startswith("MOTET_WORKSPACE_LINK_SECRET="))
    assert "MOTET_WORKSPACE_GATED=1" in ws["env"] and len(secret) >= 24
    assert not [e for e in ws["env"] if e.startswith("MOTET_WORKSPACE_LINK_SECRET=")]
    assert ws["labels"]["motet.seat.network"].startswith("hosts:") and gate["labels"] == {
        "motet.seat.gate": "workspace_k1", "motet.seat.tenant": "acme"}
    assert docker.copied == ["motet-seat-workspace_k1:/motet", "motet-seat-workspace_k1-gate:/motet"]
    # The owner connects to the gate, which relays to the workspace's link socket; the secret is the gate's.
    assert answer["link"] == {"host": "motet-seat-workspace_k1-gate", "port": 7788, "secret": secret, "proof": "tls-psk"}
    assert _start(backend, network=DEEPL)["link"] == answer["link"]  # running: the same pair

    # Parked as one, woken as one (the gate first).
    backend.stop_seat("workspace_k1", tenant_id="acme")
    assert not ws["running"] and not gate["running"]
    woken = _start(backend, network=DEEPL)
    assert woken["method"] == "docker_start" and ws["running"] and gate["running"]
    starts = [c[-1] for c in docker.calls if c[1] == "start"]
    assert starts[-2:] == ["motet-seat-workspace_k1-gate", "motet-seat-workspace_k1"]


def test_a_workspace_made_for_another_policy_is_made_again_and_a_discard_takes_the_gate(
        docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bd, "_resolve_seat_template", lambda role: "")
    backend = bd.DockerSeatBackend()
    _start(backend, network=DEEPL)
    narrowed = _start(backend, network={"mode": "none", "hosts": []})
    assert narrowed["reminted"] == "network_changed"
    assert docker.containers["motet-seat-workspace_k1"]["labels"]["motet.seat.network"] == "none"
    opened = _start(backend, network={"mode": "open", "hosts": []})
    assert opened["reminted"] == "network_changed" and "motet-seat-workspace_k1-gate" not in docker.containers
    assert docker.containers["motet-seat-workspace_k1"]["network"] == "motet_workspaces"
    assert opened["link"]["host"] == "motet-seat-workspace_k1"
    _start(backend, network=DEEPL)
    assert backend.discard_seat("workspace_k1", "ws-acme-k1")["success"] is True
    assert docker.containers == {} and docker.volumes == []


def test_a_tenant_delete_removes_a_released_workspace_its_container_and_its_volume(
    docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The delete discards, not only stops: no container, volume or record of the tenant's workspace is left."""
    from motet.core.distributed.seats import lifecycle
    from motet.core.tenancy import tenant_purge

    backend = bd.DockerSeatBackend()
    _start(backend)
    backend.stop_seat("workspace_k1", tenant_id="acme")  # released: stopped, its container and volume kept
    assert docker.containers and docker.volumes == ["ws-acme-k1"]
    monkeypatch.setattr(lifecycle, "get_lifecycle_service", lambda: SimpleNamespace(_backend=backend))

    report = tenant_purge.discard_tenant_seats("acme")

    assert report["discarded"] == ["workspace_k1"] and report["errors"] == []
    assert docker.containers == {} and docker.volumes == [] and registry.get("workspace_k1") is None
    # Run again: nothing is left, and nothing fails.
    assert tenant_purge.discard_tenant_seats("acme")["errors"] == []


def test_the_gate_and_everything_it_imports_run_flat_without_motet(tmp_path) -> None:
    """A workspace's gate runs from the stack image's own Python with the files side by side: every module it
    imports, the egress proxy's intercept path and the entry rules included, has to be one of the files copied."""
    import shutil
    import subprocess
    import sys

    from motet.core.distributed.seats import backends_docker as docker_backend

    for path in docker_backend._workspace_link_files():
        shutil.copyfile(path, tmp_path / docker_backend._container_file_name(path))
    probe = (
        "import importlib.util\n"
        "assert importlib.util.find_spec('motet') is None and importlib.util.find_spec('motet_sdk') is None\n"
        "import _workspace_gate as gate\n"
        "assert gate.EgressProxy.__module__ == '_egress_proxy'\n"
        "import _egress_proxy as proxy\n"
        "assert proxy.serve_intercepted.__module__ == '_egress_intercept'\n"
        "import _egress_intercept as intercept\n"
        "assert intercept.ProxyPart.__module__ == '_entry_rules'\n"
        "print(sorted(__import__('_entry_rules').ACCESS_LEVELS))\n"
    )
    # -E: no PYTHONPATH, as the container has none; -S: no site packages, so only the standard library.
    result = subprocess.run([sys.executable, "-S", "-E", "-c", probe], cwd=tmp_path, capture_output=True, text=True,
                            timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "['read', 'write']"



def test_a_running_workspace_answers_the_link_its_start_gave_and_a_stopped_one_none_without_a_start(
        docker: _Docker, registry: SeatRegistry) -> None:
    backend = bd.DockerSeatBackend()
    assert backend.running_link("workspace_k1") is None  # never minted: nothing is created for the question
    assert not any(c[1] in ("create", "start") for c in docker.calls)
    answer = _start(backend)
    assert backend.running_link("workspace_k1") == answer["link"]
    backend.stop_seat("workspace_k1", tenant_id="acme")
    before = len(docker.calls)
    assert backend.running_link("workspace_k1") is None
    assert not any(c[1] in ("create", "start") for c in docker.calls[before:])
    assert not docker.containers["motet-seat-workspace_k1"]["running"]


def test_a_gated_workspace_answers_its_gate_and_none_while_the_gate_is_stopped(
        docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bd, "_resolve_seat_template", lambda role: "")
    backend = bd.DockerSeatBackend()
    answer = _start(backend, network=DEEPL)
    assert backend.running_link("workspace_k1") == answer["link"]
    assert answer["link"]["host"] == "motet-seat-workspace_k1-gate"
    docker.containers["motet-seat-workspace_k1-gate"]["running"] = False
    before = len(docker.calls)
    assert backend.running_link("workspace_k1") is None
    assert not any(c[1] == "start" for c in docker.calls[before:])


def test_a_running_seat_that_is_not_a_workspace_has_no_link_to_answer(docker: _Docker, registry: SeatRegistry) -> None:
    docker.containers["motet-seat-core_w1"] = {
        "running": True, "labels": {"motet.seat.id": "core_w1", "motet.seat.role": "worker"},
        "env": ["MOTET_WORKSPACE_LINK_SECRET=x"], "image": "w", "starts": 1, "log": [],
    }
    assert bd.DockerSeatBackend().running_link("core_w1") is None


def test_a_workspace_container_has_no_raw_sockets_on_the_bridge(docker: _Docker, registry: SeatRegistry) -> None:
    assert _start(bd.DockerSeatBackend())["success"] is True
    [create] = [c for c in docker.calls if c[1] == "create" and "motet-seat-workspace_k1" in c]
    assert create[create.index("--cap-drop") + 1] == "NET_RAW"
