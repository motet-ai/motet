"""
Motet - Docker Seat Registry Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    A Docker seat is a first-class registry record. Mint, wake, stop and
    discard write it through the same hooks the Firecracker backend uses;
    the host is ``docker-local``; ``observe_host`` reads ``docker ps`` so
    the operator surfaces get an ``observed`` on Docker too; a bundle
    seat's bundle container takes its size class's limits, its record the
    class, and another class re-mints the pair; a worker's
    stop discards it (container and record), so its next start mints it; a
    stopped container whose template image changed is re-minted at wake, and running seats
    left on an old image are named in the observation. A minted Taskiq
    seat stamps its own readiness row (``MOTET_SEAT_LIFECYCLE_BACKEND``),
    so its row is a ghost once its container stops. Without a Docker
    CLI (the API process) ``running_seat_ids`` answers None. The Docker CLI is
    faked; nothing here touches a daemon.

Dependencies:
    - motet.core.distributed.seats.backends_docker.DockerSeatBackend:
      start_seat, stop_seat, observe_host,
      reconcile_seat_registry
    - motet.core.distributed.seats.registry: SeatRegistry over
      MemorySeatStore, installed with set_seat_registry
    - _Docker: a fake docker CLI (ps, inspect, run, start, stop, rm) keyed
      by container name with labels, an image id and a running flag

Usage:
    pytest tests/unit/distributed/test_docker_seat_registry.py -q

Notes:
    - The docker fixture patches _run_docker_cli, _resolve_seat_template,
      _docker_inspect and _is_container_running; the template container is
      motet_dev-worker-1-1 and template_image models a deploy.
    - Docker seats carry no lease; the host's agent_url is docker://local
      and its vault_mode is "compose".
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.distributed.seats import backends_docker as wl
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.distributed.seats.backends import SeatStart
from motet_sdk.bundle_runtimes import PYTHON_BOOTSTRAP

TEMPLATE_SPEC = {
    "Config": {"Image": "motet/worker:test", "Env": ["MOTET_WORKER_ID=worker-1", "MOTET_WORKER_POOL=asyncio"], "Cmd": ["python", "-m", "worker"]},
    "HostConfig": {"NetworkMode": "motet_net",
                   "Binds": ["/var/run/docker.sock:/var/run/docker.sock", "/host/imf:/app:rw",
                             "/host/imf/.motet/imf_bundles/worker-1:/tmp/imf_bundles:rw"],
                   "RestartPolicy": {"Name": "unless-stopped"}},
}


class _Docker:
    """A fake docker CLI: containers by name with labels and a running flag."""

    def __init__(self) -> None:
        self.containers: Dict[str, Dict[str, Any]] = {}
        self.calls: List[List[str]] = []
        self.template_image = "sha256:v1"  # what a mint gets; a "deploy" changes it
        self.image_runtimes: Dict[str, str] = {}  # a bundle image's dev.motet.bundle.runtime label

    def inspect(self, name: str):
        """What ``_docker_inspect`` answers: the template spec plus the container's image id."""
        if name == "motet_dev-worker-1-1":
            return {"Image": self.template_image, **TEMPLATE_SPEC}
        if name in self.containers:
            c = self.containers[name]
            return {"Image": c.get("image", ""), **TEMPLATE_SPEC,
                    "Config": {**TEMPLATE_SPEC["Config"], "Labels": dict(c.get("labels") or {}),
                               **({"Env": list(c["env"])} if c.get("env") else {})}}
        return None

    def _seat(self, sid: str):
        return next((n for n, c in self.containers.items() if c["labels"].get("motet.seat.id") == sid), None)

    def run(self, args: List[str], timeout: int = 0, **_: Any) -> SimpleNamespace:
        self.calls.append(args)
        verb = args[1]
        if verb == "ps":
            all_ = "-a" in args
            fmt = args[args.index("--format") + 1]
            label = next((a.split("=", 1)[1] for a in args if a.startswith("label=")), "")
            key, _, want = label.partition("=")
            out = []
            for name, c in self.containers.items():
                if not all_ and not c["running"]:
                    continue
                if key and key not in c["labels"]:
                    continue
                if want and c["labels"].get(key) != want:
                    continue
                line = fmt
                for lk, lv in c["labels"].items():
                    line = line.replace('{{.Label "' + lk + '"}}', lv)
                line = line.replace("{{.Names}}", name)
                out.append(line)
            return SimpleNamespace(returncode=0, stdout="\n".join(out), stderr="")
        if verb == "inspect":
            if "-f" in args and "Labels" in args[args.index("-f") + 1]:  # the observation's image sweep
                names = args[args.index("-f") + 2:]
                if any(n not in self.containers for n in names):
                    return SimpleNamespace(returncode=1, stdout="", stderr="no such container")
                lines = [f'{self.containers[n]["labels"].get("motet.seat.id", "")}\t{self.containers[n].get("image", "")}' for n in names]
                return SimpleNamespace(returncode=0, stdout="\n".join(lines), stderr="")
            name = args[-1]
            if name in self.containers:
                return SimpleNamespace(returncode=0, stdout=json.dumps([{"State": {"Running": self.containers[name]["running"]}, **TEMPLATE_SPEC}]), stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="no such container")
        if verb == "run":
            name = args[args.index("--name") + 1]
            labels = {}
            for i, a in enumerate(args):
                if a == "--label":
                    k, _, v = args[i + 1].partition("=")
                    labels[k] = v
            self.containers[name] = {"running": True, "labels": labels,
                                     "env": [args[i + 1] for i, a in enumerate(args) if a == "-e"],
                                     "image": labels.get("motet.seat.image_ref") or self.template_image}
            return SimpleNamespace(returncode=0, stdout=name, stderr="")
        if verb in ("start", "stop"):
            self.containers[args[-1]]["running"] = verb == "start"
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if verb == "rm":
            self.containers.pop(args[-1], None)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if verb == "volume":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if verb == "image" and args[2] == "inspect":  # a bundle image's runtime label
            return SimpleNamespace(returncode=0, stdout=self.image_runtimes.get(args[-1], "<no value>") + "\n", stderr="")
        raise AssertionError(f"unexpected docker call {args}")


@pytest.fixture()
def docker(monkeypatch: pytest.MonkeyPatch) -> _Docker:
    # Park/wake mechanics below are the master-key mode's; lease mode has its own test.
    monkeypatch.setenv("MOTET_DOCKER_SEAT_VAULT_MODE", "master_key")
    fake = _Docker()
    fake.containers["motet_dev-worker-1-1"] = {"running": True, "labels": {"com.docker.compose.service": "worker-1"}}
    monkeypatch.setattr(wl, "_run_docker_cli", fake.run)
    monkeypatch.setattr(wl, "_resolve_seat_template", lambda role: "motet_dev-worker-1-1")
    monkeypatch.setattr(wl, "_docker_inspect", fake.inspect)
    monkeypatch.setattr(wl.DockerSeatBackend, "_is_container_running", lambda self, name: fake.containers.get(name, {}).get("running"))
    return fake


@pytest.fixture()
def registry() -> SeatRegistry:
    reg = SeatRegistry(MemorySeatStore())
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


def test_mint_park_wake_and_destroy_are_registry_records_on_the_docker_host(docker: _Docker, registry: SeatRegistry) -> None:
    backend = wl.DockerSeatBackend()
    minted = backend.start_seat(SeatStart(role="worker", seat_id="core_d1", tenant_id="acme", concurrency=50))
    assert minted["success"] and minted["method"] == "docker_run"
    record = registry.get("core_d1")
    assert record.role == "worker" and record.tenant_id == "acme" and record.host_id == "docker-local"
    assert record.state == "running" and record.slots == 50 and record.snapshot_id == "" and record.fields["container"] == "motet-seat-core_d1"
    assert registry.get_host("docker-local").agent_url == "docker://local"
    assert not record.lease_hash  # master_key mode: no lease

    # Already running: touched (a new ensure generation), not restarted.
    again = backend.start_seat(SeatStart(role="worker", seat_id="core_d1", tenant_id="acme"))
    touched = registry.get("core_d1")
    assert again["note"] == "already_running" and touched.state == "running" and touched.generation == record.generation + 1
    record = touched

    # Stop: a worker keeps no volume, so it is discarded, its container and its record with it.
    stopped = backend.stop_seat("core_d1", tenant_id="acme")
    assert stopped["success"] and stopped["outcome"] == "discarded"
    assert registry.get("core_d1") is None and docker._seat("core_d1") is None

    # Wake: a new mint under the same id, recorded as a new start.
    woken = backend.start_seat(SeatStart(role="worker", seat_id="core_d1", tenant_id="acme"))
    assert woken["method"] == "docker_run" and registry.get("core_d1").state == "running"


def test_only_worker_and_media_seats_clone_a_compose_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """The MCP seat runtime's Compose service is no seat role's template: its lookup is its own."""
    assert set(wl.SEAT_TEMPLATE_SERVICES) == {"worker", "media"}
    monkeypatch.delenv(wl.SEAT_TEMPLATE_ENV.format(role="SEAT_RUNTIME"), raising=False)
    monkeypatch.setattr(wl, "_run_docker_cli", lambda args, timeout=10: pytest.fail("no Compose service to look for"))
    assert wl._resolve_seat_template("manager") is None
    monkeypatch.setenv(wl.MCP_SEAT_RUNTIME_TEMPLATE_ENV, "my-runtime")
    assert wl._resolve_mcp_seat_runtime_template() == "my-runtime"


def test_observe_host_reads_docker_ps_and_the_reconcile_caches_it(docker: _Docker, registry: SeatRegistry) -> None:
    backend = wl.DockerSeatBackend()
    backend.start_seat(SeatStart(role="worker", seat_id="core_d1", tenant_id="acme"))
    backend.start_seat(SeatStart(role="worker", seat_id="core_d2", tenant_id="acme"))
    docker.containers["motet-seat-core_d2"]["running"] = False  # stopped outside the platform
    backend.stop_seat("core_d2", tenant_id="acme")  # a worker: removed, its record with it
    docker.containers["motet-seat-core_d1"]["running"] = False  # died behind the registry's back
    docker.containers["motet-seat-ghost"] = {"running": True, "labels": {"motet.seat.id": "core_ghost", "motet.seat.role": "worker", "motet.seat.tenant": "acme"}}

    observation = backend.observe_host()
    assert observation["running_seat_ids"] == ["core_ghost"] and observation["stopped_seat_ids"] == ["core_d1"]
    assert observation["seats"] == [{"seat_id": "core_ghost", "role": "worker", "tenant_id": "acme", "container": "motet-seat-ghost"}]
    assert observation["vault_mode"] == "compose"

    report = backend.reconcile_seat_registry(act=False)  # the report shape; acting is covered with the Firecracker backend
    assert report == {"host_id": "docker-local", "running_on_host": 1, "running_seat_ids": ["core_ghost"], "missing_on_host": ["core_d1"], "unknown_to_registry": ["core_ghost"], "leases_revoked": []}
    assert registry.host_observation("docker-local")["running_seat_ids"] == ["core_ghost"]
    assert registry.observed_state(registry.get("core_d1")) == "missing"
    assert registry.get("core_d2") is None

    def _down(args, timeout=0, **_):
        return SimpleNamespace(returncode=1, stdout="", stderr="Cannot connect to the Docker daemon")

    docker.run = _down  # type: ignore[assignment]
    wl._run_docker_cli = _down  # type: ignore[assignment]
    assert backend.observe_host() is None and backend.reconcile_seat_registry() is None  # cannot tell is not "nothing runs"


def test_running_seat_ids_cannot_tell_without_a_docker_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    # The API process reads the tenant roster (ghost-row check) and has no
    # docker binary: that is "cannot tell", not a 500.
    def _missing(args, timeout=0, **_):
        raise FileNotFoundError(2, "No such file or directory", "docker")

    monkeypatch.setattr(wl, "_run_docker_cli", _missing)
    assert wl.DockerSeatBackend().running_seat_ids() is None


def test_a_stopped_seat_from_a_replaced_image_is_reminted_at_wake(docker: _Docker, registry: SeatRegistry) -> None:
    """A deploy recreates the template from a new image. A stopped seat woken as itself would serve
    the old code for as long as it lived (Firecracker has the guest code stamp for this); it is
    re-minted from today's template instead. Same image: a plain restart, as before."""
    backend = wl.DockerSeatBackend()
    backend.start_seat(SeatStart(role="worker", seat_id="core_d1", tenant_id="acme", concurrency=50))
    docker.containers["motet-seat-core_d1"]["running"] = False  # stopped outside the platform
    woken = backend.start_seat(SeatStart(role="worker", seat_id="core_d1", tenant_id="acme"))
    assert woken["resumed"] is True and "reminted" not in woken  # same image: restarted

    docker.containers["motet-seat-core_d1"]["running"] = False
    docker.template_image = "sha256:v2"  # the deploy
    woken = backend.start_seat(SeatStart(role="worker", seat_id="core_d1", tenant_id="acme", concurrency=50))
    assert woken["method"] == "docker_run" and woken["reminted"] == "stale_image"
    assert ["docker", "rm", "-f", "motet-seat-core_d1"] in docker.calls  # the old container went first
    assert docker.containers["motet-seat-core_d1"]["image"] == "sha256:v2" and docker.containers["motet-seat-core_d1"]["running"]
    assert registry.get("core_d1").state == "running"


def _grants(monkeypatch: pytest.MonkeyPatch, modes: Dict[str, str], jwks: Dict[str, Any]) -> None:
    monkeypatch.setattr("motet.core.security.user_grant_dispatch.user_grant_mode", lambda tenant=None: modes.get(tenant or "", "off"))
    monkeypatch.setattr("motet.core.security.user_grant_keys.grant_jwks", lambda **_k: jwks)


def _seat_env_of(docker: _Docker, container: str) -> Dict[str, str]:
    return dict(entry.split("=", 1) for entry in docker.containers[container]["env"])


def test_a_docker_seat_starts_with_its_tenants_grant_mode_and_the_public_keys(
        docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Docker seat reads the grant mode and keys from its environment, as a Firecracker guest does
    after its wake payload: the mode is its tenant's (always set, ``off`` included), the keys come
    only with grants on, and the template's own values are never copied."""
    jwks = {"keys": [{"kty": "OKP", "kid": "k1", "x": "abc"}]}
    modes = {"acme": "enforce", "globex": "off"}
    _grants(monkeypatch, modes, jwks)
    template = {**TEMPLATE_SPEC, "Config": {**TEMPLATE_SPEC["Config"], "Env": [
        *TEMPLATE_SPEC["Config"]["Env"], "MOTET_USER_GRANT_MODE=log", "MOTET_USER_GRANT_JWKS={}"]}}
    seat_inspect = docker.inspect
    monkeypatch.setattr(wl, "_docker_inspect", lambda name: {"Image": docker.template_image, **template}
                        if name == "motet_dev-worker-1-1" else seat_inspect(name))
    backend = wl.DockerSeatBackend()
    backend.start_seat(SeatStart(role="worker", seat_id="core_g1", tenant_id="acme"))
    backend.start_seat(SeatStart(role="worker", seat_id="core_g2", tenant_id="globex"))

    on = docker.containers["motet-seat-core_g1"]["env"]
    assert [e for e in on if e.startswith("MOTET_USER_GRANT_MODE=")] == ["MOTET_USER_GRANT_MODE=enforce"]
    assert [json.loads(e.split("=", 1)[1]) for e in on if e.startswith("MOTET_USER_GRANT_JWKS=")] == [jwks]
    off = docker.containers["motet-seat-core_g2"]["env"]
    assert [e for e in off if e.startswith("MOTET_USER_GRANT_")] == ["MOTET_USER_GRANT_MODE=off"]


def test_a_seat_whose_grant_keys_cannot_be_read_gets_the_mode_without_them(
        docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    """The seat then verifies nothing, so under enforce it refuses a user's command instead of running it unchecked."""
    def _unreadable(**_k: Any) -> Dict[str, Any]:
        raise RuntimeError("vault unreachable")

    _grants(monkeypatch, {"acme": "enforce"}, {})
    monkeypatch.setattr("motet.core.security.user_grant_keys.grant_jwks", _unreadable)
    wl.DockerSeatBackend().start_seat(SeatStart(role="worker", seat_id="core_g1", tenant_id="acme"))
    env = docker.containers["motet-seat-core_g1"]["env"]
    assert [e for e in env if e.startswith("MOTET_USER_GRANT_")] == ["MOTET_USER_GRANT_MODE=enforce"]


def test_a_stopped_seat_is_reminted_when_its_grant_mode_or_the_keys_changed(
        docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stopped container keeps the environment it was minted with. A Firecracker seat gets today's
    mode and keys on every wake; a Docker seat is minted again when either differs, and wakes as
    itself when neither does."""
    jwks: Dict[str, Any] = {"keys": [{"kty": "OKP", "kid": "k1", "x": "abc"}]}
    modes = {"acme": "enforce"}
    _grants(monkeypatch, modes, jwks)
    backend = wl.DockerSeatBackend()
    start = SeatStart(role="worker", seat_id="core_g1", tenant_id="acme")
    backend.start_seat(start)

    docker.containers["motet-seat-core_g1"]["running"] = False
    woken = backend.start_seat(start)
    assert woken["resumed"] is True and "reminted" not in woken  # nothing changed: restarted

    docker.containers["motet-seat-core_g1"]["running"] = False
    jwks["keys"].append({"kty": "OKP", "kid": "k2", "x": "def"})  # a rotation
    woken = backend.start_seat(start)
    assert woken["method"] == "docker_run" and woken["reminted"] == "grant_settings"
    assert json.loads(_seat_env_of(docker, "motet-seat-core_g1")["MOTET_USER_GRANT_JWKS"]) == jwks

    docker.containers["motet-seat-core_g1"]["running"] = False
    modes["acme"] = "off"  # the tenant turned grants off
    woken = backend.start_seat(start)
    assert woken["reminted"] == "grant_settings"
    assert [e for e in docker.containers["motet-seat-core_g1"]["env"] if e.startswith("MOTET_USER_GRANT_")] == ["MOTET_USER_GRANT_MODE=off"]


def test_a_stopped_seat_minted_without_a_grant_mode_wakes_as_itself_while_grants_are_off(
        docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    _grants(monkeypatch, {}, {})
    backend = wl.DockerSeatBackend()
    start = SeatStart(role="worker", seat_id="core_g1", tenant_id="acme")
    backend.start_seat(start)
    seat = docker.containers["motet-seat-core_g1"]
    seat["env"] = [e for e in seat["env"] if not e.startswith("MOTET_USER_GRANT_")]  # minted before seats were told
    seat["running"] = False
    assert backend.start_seat(start)["resumed"] is True


def test_a_wake_does_not_depend_on_being_able_to_inspect_the_template(docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = wl.DockerSeatBackend()
    backend.start_seat(SeatStart(role="worker", seat_id="core_d1", tenant_id="acme"))
    docker.containers["motet-seat-core_d1"]["running"] = False  # stopped outside the platform
    monkeypatch.setattr(wl, "_resolve_seat_template", lambda role: None)  # the Compose service is down
    assert backend.start_seat(SeatStart(role="worker", seat_id="core_d1", tenant_id="acme"))["resumed"] is True  # unknown is not stale


def test_the_observation_names_the_running_seats_a_deploy_left_on_the_old_image(docker: _Docker, registry: SeatRegistry) -> None:
    """They keep serving (a Firecracker seat keeps its old guest code until it hibernates) and are
    re-minted at their next wake; the seat surfaces get to say which ones they are."""
    backend = wl.DockerSeatBackend()
    backend.start_seat(SeatStart(role="worker", seat_id="core_d1", tenant_id="acme"))
    docker.template_image = "sha256:v2"
    backend.start_seat(SeatStart(role="worker", seat_id="core_d2", tenant_id="acme"))
    observation = backend.observe_host()
    assert observation["running_seat_ids"] == ["core_d1", "core_d2"] and observation["stale_seat_ids"] == ["core_d1"]
    report = backend.reconcile_seat_registry()
    assert registry.host_observation("docker-local")["stale_seat_ids"] == ["core_d1"]  # cached for the views
    assert report["running_on_host"] == 2



def test_a_docker_seat_reaches_the_gateway_as_itself() -> None:
    from motet.core.distributed.seats.backends_docker import _seat_env

    template = [
        "MOTET_REDIS_URL=redis://core_worker1:claim@valkey-gateway:6390/1",
        "MOTET_PURE_DISTRIBUTED_INVOKER_REDIS_URL=redis://core_worker1:claim@valkey-gateway:6390/1",
        "MOTET_TRACE_REDIS_URL=rediss://redis-tls:6380/1",
    ]
    env = _seat_env(template, seat_id="core_ab12cd34", tenant_id="acme", role="worker", concurrency=0)
    assert "MOTET_REDIS_URL=redis://core_ab12cd34:claim@valkey-gateway:6390/1" in env
    assert "MOTET_PURE_DISTRIBUTED_INVOKER_REDIS_URL=redis://core_ab12cd34:claim@valkey-gateway:6390/1" in env
    assert "MOTET_TRACE_REDIS_URL=rediss://redis-tls:6380/1" in env
    assert not any("core_worker1" in e for e in env)


def test_a_docker_device_broker_seat_is_told_its_kind_tenant_and_relays(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.seats.backends_docker import _seat_env

    monkeypatch.setenv("MOTET_DOCKER_SEAT_DEVICE_RELAYS", "device-relay:6394")
    env = _seat_env(["MOTET_REDIS_URL=redis://core_worker1:claim@valkey-gateway:6390/1"], seat_id="broker_ab12",
                    tenant_id="acme", role="device_broker", concurrency=0, lease="sl_lease123",
                    vault_resolve_url="http://motet-api:8000/api/v1/vault/resolve")
    assert "MOTET_WORKER_KIND=device_broker" in env
    assert "MOTET_WORKER_ASSIGNED_TENANT_ID=acme" in env
    assert "MOTET_DEVICE_RELAYS=device-relay:6394" in env
    assert "MOTET_VAULT_AUTH_TOKEN=sl_lease123" in env


def test_a_leased_docker_seat_holds_its_lease_not_the_master_key() -> None:
    from motet.core.distributed.seats.backends_docker import _seat_env

    template = [
        "MOTET_REDIS_URL=redis://core_worker1:claim@valkey-gateway:6390/1",
        "MOTET_VAULT_MASTER_KEY=docker-dev-master-key",
        "MOTET_VAULT_ENABLED=true",
        "OPENAI_API_KEY=sk-test",
    ]
    env = _seat_env(template, seat_id="core_ab12cd34", tenant_id="acme", role="worker",
                    concurrency=0, lease="sl_lease123", vault_resolve_url="http://motet-api:8000/api/v1/vault/resolve")
    assert not any(e.startswith("MOTET_VAULT_MASTER_KEY=") for e in env)
    assert "MOTET_VAULT_AUTH_TOKEN=sl_lease123" in env
    assert "MOTET_VAULT_RESOLVE_URL=http://motet-api:8000/api/v1/vault/resolve" in env
    assert "MOTET_REDIS_URL=redis://core_ab12cd34:sl_lease123@valkey-gateway:6390/1" in env
    assert not any(e.startswith("OPENAI_API_KEY=") for e in env)
    # Without a lease (master_key mode) the template's vault key stays.
    plain = _seat_env(template, seat_id="core_ab12cd34", tenant_id="acme", role="worker", concurrency=0)
    assert "MOTET_VAULT_MASTER_KEY=docker-dev-master-key" in plain


def test_no_docker_seat_holds_a_provider_key_or_a_platform_secret() -> None:
    """A Docker seat holds what a Firecracker seat's wake would: no provider key, database login or host token."""
    from motet.core.distributed.seats.backends_docker import _seat_env
    from motet.core.models.provider_keys import KNOWN_PROVIDERS

    provider_keys = [f"MOTET_{p.upper()}_API_KEY=sk-{p}" for p in KNOWN_PROVIDERS]
    vendor_keys = [f"{p.upper()}_API_KEY=v-{p}" for p in KNOWN_PROVIDERS] + ["GOOGLE_API_KEY=g", "MODEL_API_KEY=m"]
    secrets = ["MOTET_POSTGRES_URL=postgresql://u:p@db/motet", "MOTET_VAULT_DATABASE_URL=postgresql://v:p@db/motet",
               "MOTET_CATALOG_DATABASE_URL=postgresql://c:p@db/motet", "MOTET_LIFECYCLE_FC_TOKEN=agent",
               "HF_TOKEN=hf", "GOOGLE_OAUTH_CLIENT_SECRET=gs"]
    keep = ["MOTET_OPENAI_MODEL_NAME=gpt-4o-mini", "MOTET_ARTIFACT_RAG_ENABLED=true", "ACCUWEATHER_API_KEY=mcp-catalog"]
    github = ["GITHUB_PERSONAL_ACCESS_TOKEN=gh"]
    template = provider_keys + vendor_keys + secrets + keep + github
    dropped = {e.split("=", 1)[0] for e in provider_keys + vendor_keys + secrets}
    for role in ("worker", "media", "bundle"):
        for lease in ("", "sl_abc"):
            env = _seat_env(template, seat_id="core_ab12cd34", tenant_id="acme", role=role,
                            concurrency=0, lease=lease, vault_resolve_url="http://motet-api:8000/api/v1/vault/resolve")
            names = {e.split("=", 1)[0] for e in env}
            assert not names & dropped, (role, lease, names & dropped)
            assert set(keep) <= set(env)
            # A worker or media seat may hold the GitHub token (a Firecracker wake carries it); a bundle seat not.
            assert ("GITHUB_PERSONAL_ACCESS_TOKEN" in names) == (role != "bundle")



def test_a_docker_seat_keeps_the_template_workers_artifact_rag_settings() -> None:
    """A Docker seat indexes tenant artifacts exactly when its template worker does: the settings ride its env."""
    from motet.core.distributed.seats.backends_docker import _seat_env

    template = ["MOTET_ARTIFACT_RAG_ENABLED=true", "MOTET_ARTIFACT_RAG_INDEX_ON_DERIVATION=true",
                "MOTET_ARTIFACT_RAG_TOP_K=7", "MOTET_VAULT_MASTER_KEY=k"]
    for lease in ("", "sl_abc"):
        env = _seat_env(template, seat_id="core_ab12cd34", tenant_id="acme", role="worker",
                        concurrency=0, lease=lease, vault_resolve_url="http://motet-api:8000/api/v1/vault/resolve")
        assert {e for e in env if e.startswith("MOTET_ARTIFACT_RAG_")} == set(template[:3])


def test_lease_mode_mints_with_a_lease_and_reminting_is_the_wake(docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_DOCKER_SEAT_VAULT_MODE", "lease")
    backend = wl.DockerSeatBackend()
    minted = backend.start_seat(SeatStart(role="worker", seat_id="core_d1", tenant_id="acme"))
    assert minted["success"]
    first = registry.get("core_d1")
    assert first.lease_hash and first.state == "running"
    run = next(c for c in docker.calls if c[1] == "run")
    env = [run[i + 1] for i, a in enumerate(run) if a == "-e"]
    assert not any(e.startswith("MOTET_VAULT_MASTER_KEY=") for e in env)
    assert any(e.startswith("MOTET_VAULT_AUTH_TOKEN=sl_") for e in env)
    # A running seat's ensure keeps its lease.
    backend.start_seat(SeatStart(role="worker", seat_id="core_d1", tenant_id="acme"))
    assert registry.get("core_d1").lease_hash == first.lease_hash
    # The stop discards the seat and its lease; the wake mints again with a new one.
    backend.stop_seat("core_d1", tenant_id="acme")
    woken = backend.start_seat(SeatStart(role="worker", seat_id="core_d1", tenant_id="acme"))
    assert woken["success"] and woken["method"] == "docker_run"
    assert registry.get("core_d1").lease_hash and registry.get("core_d1").lease_hash != first.lease_hash
    assert sum(1 for c in docker.calls if c[1] == "run") == 2


def test_a_leased_seat_uses_the_gateway_even_if_its_template_did_not() -> None:
    from motet.core.distributed.seats.backends_docker import _seat_env

    env = _seat_env(["MOTET_REDIS_URL=rediss://redis-tls:6380/1", "MOTET_VAULT_MASTER_KEY=k"],
                    seat_id="media_globex", tenant_id="globex", role="media",
                    concurrency=0, lease="sl_m",
                    vault_resolve_url="http://motet-api:8000/api/v1/vault/resolve")
    assert "MOTET_REDIS_URL=redis://media_globex:sl_m@valkey-gateway:6390/1" in env
    assert not any("redis-tls" in e for e in env)
    assert not any(e.startswith("MOTET_VAULT_MASTER_KEY=") for e in env)


def test_a_worker_seat_is_told_its_tenant_and_no_manager(docker: _Docker, registry: SeatRegistry) -> None:
    """A worker seat comes up assigned to its tenant; nothing in its env names an MCP manager."""
    backend = wl.DockerSeatBackend()
    assert backend.start_seat(SeatStart(role="worker", seat_id="core_a1", tenant_id="acme"))["success"]
    (run,) = [c for c in docker.calls if c[1] == "run"]
    env = [run[i + 1] for i, a in enumerate(run) if a == "-e"]
    assert "MOTET_WORKER_ASSIGNED_TENANT_ID=acme" in env
    assert not any(e.startswith(("MOTET_MCP_MANAGER_ID=", "MOTET_MCP_MANAGER_TENANT_ID=")) for e in env)


BUNDLE_IMAGE = "localhost:5050/motet-bundle-worker-sales@sha256:" + "a" * 64


def test_a_bundle_seat_runs_its_pinned_image_with_its_bundle_and_no_docker_socket(
    docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOTET_DOCKER_SEAT_VAULT_MODE", "lease")
    backend = wl.DockerSeatBackend()
    out = backend.start_seat(SeatStart(role="bundle", seat_id="bundle_sales", tenant_id="acme", options={"bundle_id": "sales", "image_ref": BUNDLE_IMAGE, "namespace": "sales", "namespace": "sales"}))
    assert out["success"] and out["method"] == "docker_run"
    runs = [c for c in docker.calls if c[1] == "run"]
    assert len(runs) == 2, "a bundle seat is a pair: the runtime container and the bundle container"
    run, bundle_run = runs
    env = [run[i + 1] for i, a in enumerate(run) if a == "-e"]
    binds = [run[i + 1] for i, a in enumerate(run) if a == "-v"]
    # The runtime container: the worker's image, the bundle's routing identity, the shared socket, no Docker socket.
    assert "motet/worker:test" in run and BUNDLE_IMAGE not in run
    assert "MOTET_WORKER_BUNDLE_ID=sales" in env and "MOTET_WORKER_ASSIGNED_TENANT_ID=acme" in env
    assert "MOTET_BUNDLE_PROCESS_LAUNCHER=attach" in env
    assert "motet-seat-bundle_sales-run:/run/motet/bundle" in binds
    assert not any("docker.sock" in b for b in binds)
    # The bundle container: the pinned image, unprivileged and read-only, the code read-only, no checkout and
    # nothing of the runtime's SDK (the image's packages hold the bundle's own).
    bundle_env = [bundle_run[i + 1] for i, a in enumerate(bundle_run) if a == "-e"]
    bundle_binds = [bundle_run[i + 1] for i, a in enumerate(bundle_run) if a == "-v"]
    assert BUNDLE_IMAGE in bundle_run and "motet/worker:test" not in bundle_run
    assert "--user" in bundle_run and bundle_run[bundle_run.index("--user") + 1] == "65534:65534"
    assert "--cap-drop" in bundle_run and "--read-only" in bundle_run
    assert "MOTET_WORKER_BUNDLE_ID=sales" in bundle_env and not any(e.startswith("MOTET_VAULT") or e.startswith("MOTET_REDIS") for e in bundle_env)
    assert "motet-seat-bundle_sales-run:/run/motet/bundle" in bundle_binds
    assert "/host/imf/.motet/imf_bundles/worker-1/bundle_sales:/bundle:ro" in bundle_binds
    assert not any("motet-sdk" in b for b in bundle_binds) and not any(e.startswith("PYTHONPATH=") for e in bundle_env)
    assert not any(b.endswith(":/app:rw") or "docker.sock" in b for b in bundle_binds)
    assert bundle_run[bundle_run.index("--label") + 1] == "motet.seat.id=bundle_sales"
    assert "motet.seat.role=bundle_process" in bundle_run
    command = bundle_run[bundle_run.index(BUNDLE_IMAGE) + 1:]
    isolated = ["/opt/python/3.14/bin/python3", "-I", "-S", "-c", PYTHON_BOOTSTRAP, "/opt/bundle"]
    assert command[:5] == ["/opt/python/3.14/bin/python3", "-I", "-S", "/opt/bundle/motet_sdk/process/init.py", "--"]
    assert command[5:13] == [*isolated, "motet_sdk.process.host", "serve"]
    # The observation counts one seat, not two containers.
    observed = backend.observe_host()
    assert observed["running_seat_ids"] == ["bundle_sales"] and len(observed["seats"]) == 1
    record = registry.get("bundle_sales")
    assert record.role == "bundle" and record.fields == {"bundle_id": "sales", "image_ref": BUNDLE_IMAGE, "namespace": "sales",
                                                        "container": "motet-seat-bundle_sales"}
    token = next(e.split("=", 1)[1] for e in env if e.startswith("MOTET_VAULT_AUTH_TOKEN="))
    session = registry.verify_lease(token)
    assert session is not None and session.role == "bundle" and session.bundle_id == "sales"


def test_a_node_bundle_seat_runs_its_own_typescript_host_on_the_images_node(docker: _Docker,
                                                                           registry: SeatRegistry) -> None:
    docker.image_runtimes[BUNDLE_IMAGE] = "node26"
    backend = wl.DockerSeatBackend()
    out = backend.start_seat(SeatStart(role="bundle", seat_id="bundle_sales", tenant_id="acme",
                                       options={"bundle_id": "sales", "image_ref": BUNDLE_IMAGE, "namespace": "sales"}))
    assert out["success"]
    bundle_run = [c for c in docker.calls if c[1] == "run"][1]
    command = bundle_run[bundle_run.index(BUNDLE_IMAGE) + 1:]
    assert command[:5] == ["/opt/python/3.14/bin/python3", "-I", "-S", "/opt/motet/sdk-python/motet_sdk/process/init.py", "--"]
    assert command[5] == "/opt/node/26/bin/node" and "--disable-proto=throw" in command
    assert "/opt/bundle/node_modules/@motet/sdk/dist/host.js" in command and command[-2:] == ["--packages", "/opt/bundle"]
    assert "NODE_USE_ENV_PROXY=1" in [bundle_run[i + 1] for i, a in enumerate(bundle_run) if a == "-e"]


def test_a_bundle_seat_is_reminted_when_its_pin_changes(docker: _Docker, registry: SeatRegistry) -> None:
    backend = wl.DockerSeatBackend()
    backend.start_seat(SeatStart(role="bundle", seat_id="bundle_sales", tenant_id="acme", options={"bundle_id": "sales", "image_ref": BUNDLE_IMAGE, "namespace": "sales"}))
    again = backend.start_seat(SeatStart(role="bundle", seat_id="bundle_sales", tenant_id="acme", options={"bundle_id": "sales", "image_ref": BUNDLE_IMAGE, "namespace": "sales"}))
    assert again["note"] == "already_running"
    newer = BUNDLE_IMAGE[:-64] + "b" * 64
    out = backend.start_seat(SeatStart(role="bundle", seat_id="bundle_sales", tenant_id="acme", options={"bundle_id": "sales", "image_ref": newer, "namespace": "sales"}))
    assert out["success"] and out["reminted"] == "image_changed"
    assert sum(1 for c in docker.calls if c[1] == "run") == 4  # two pairs
    assert [c[-1] for c in docker.calls if c[1] == "rm"] == ["motet-seat-bundle_sales-bundle", "motet-seat-bundle_sales"]
    assert registry.get("bundle_sales").fields["image_ref"] == newer


def test_a_bundle_seat_needs_its_bundle_and_image(docker: _Docker, registry: SeatRegistry) -> None:
    import pytest

    with pytest.raises(ValueError, match="a bundle seat start needs image_ref"):
        SeatStart(role="bundle", seat_id="bundle_x", tenant_id="acme", options={"bundle_id": "sales"})



def _bundle_start(size_class: str = "", image_ref: str = BUNDLE_IMAGE) -> SeatStart:
    options = {"bundle_id": "sales", "image_ref": image_ref, "namespace": "sales"}
    if size_class:
        options["size_class"] = size_class
    return SeatStart(role="bundle", seat_id="bundle_sales", tenant_id="acme", options=options)


def _flag(run: List[str], name: str) -> str:
    return run[run.index(name) + 1]


@pytest.mark.parametrize("size_class, memory, cpus, record_class, record_mib", [
    ("", "512m", "2", "medium", 1024),           # no class named: a tools package's default
    ("medium", "512m", "2", "medium", 1024),
    ("large", "1536m", "2", "large", 2048),
    ("xlarge", "2560m", "4", "xlarge", 3072),
    ("small", "512m", "2", "medium", 1024),      # bundles do not run in small: medium
])
def test_a_bundle_containers_limits_are_its_seats_class(docker: _Docker, registry: SeatRegistry, size_class: str,
                                                       memory: str, cpus: str, record_class: str,
                                                       record_mib: int) -> None:
    """The bundle process gets its class less the runtime's reserve, as on a Firecracker seat; the record holds the class."""
    assert wl.DockerSeatBackend().start_seat(_bundle_start(size_class))["success"]
    run, bundle_run = [c for c in docker.calls if c[1] == "run"]
    assert _flag(bundle_run, "--memory") == memory and _flag(bundle_run, "--memory-swap") == memory
    assert _flag(bundle_run, "--cpus") == cpus and _flag(bundle_run, "--pids-limit") == "256"
    assert f"MOTET_BUNDLE_PROCESS_MEMORY_MIB={memory[:-1]}" in [bundle_run[i + 1] for i, a in enumerate(bundle_run) if a == "-e"]
    assert docker.containers["motet-seat-bundle_sales"]["labels"]["motet.seat.size"] == record_class
    assert docker.containers["motet-seat-bundle_sales-bundle"]["labels"]["motet.seat.size"] == record_class
    record = registry.get("bundle_sales")
    assert (record.size_class, record.mem_mib) == (record_class, record_mib)
    assert "--memory" not in run, "the runtime container keeps its template's settings"


def test_a_node_bundles_heap_follows_its_seats_class(docker: _Docker, registry: SeatRegistry) -> None:
    docker.image_runtimes[BUNDLE_IMAGE] = "node26"
    assert wl.DockerSeatBackend().start_seat(_bundle_start("large"))["success"]
    bundle_run = [c for c in docker.calls if c[1] == "run"][1]
    assert "--max-old-space-size=1152" in bundle_run  # three quarters of 1536


def test_a_bundle_seat_is_reminted_on_another_class_running_or_stopped(docker: _Docker, registry: SeatRegistry) -> None:
    backend = wl.DockerSeatBackend()
    assert backend.start_seat(_bundle_start("medium"))["success"]
    assert backend.start_seat(_bundle_start("medium"))["note"] == "already_running"

    out = backend.start_seat(_bundle_start("large"))
    assert out["success"] and out["reminted"] == "class_changed"
    assert [c[-1] for c in docker.calls if c[1] == "rm"] == ["motet-seat-bundle_sales-bundle", "motet-seat-bundle_sales"]
    assert _flag([c for c in docker.calls if c[1] == "run"][-1], "--memory") == "1536m"
    assert registry.get("bundle_sales").size_class == "large"

    docker.containers["motet-seat-bundle_sales"]["running"] = False
    docker.containers["motet-seat-bundle_sales-bundle"]["running"] = False
    out = backend.start_seat(_bundle_start("medium"))
    assert out["success"] and out["reminted"] == "class_changed"
    assert registry.get("bundle_sales").size_class == "medium"


def test_a_stopped_bundle_seat_on_its_class_wakes_as_itself(docker: _Docker, registry: SeatRegistry) -> None:
    backend = wl.DockerSeatBackend()
    assert backend.start_seat(_bundle_start("large"))["success"]
    docker.containers["motet-seat-bundle_sales"]["running"] = False
    out = backend.start_seat(_bundle_start("large"))
    assert out["success"] and out.get("resumed") and "reminted" not in out
    assert sum(1 for c in docker.calls if c[1] == "run") == 2


def test_retiring_a_bundle_seat_removes_its_container_and_its_record(docker: _Docker, registry: SeatRegistry) -> None:
    backend = wl.DockerSeatBackend()
    backend.start_seat(SeatStart(role="bundle", seat_id="bundle_sales", tenant_id="acme", options={"bundle_id": "sales", "image_ref": BUNDLE_IMAGE, "namespace": "sales"}))
    assert registry.get("bundle_sales") is not None

    out = backend.discard_seat("bundle_sales")

    assert out["success"] and out["outcome"] == "discarded" and out["method"] == "docker_rm"
    assert docker._seat("bundle_sales") is None
    assert "motet-seat-bundle_sales-bundle" not in docker.containers
    assert ["docker", "volume", "rm", "-f", "motet-seat-bundle_sales-run"] in docker.calls
    assert registry.get("bundle_sales") is None


def test_retiring_a_stopped_bundle_seat_removes_it_too(docker: _Docker, registry: SeatRegistry) -> None:
    backend = wl.DockerSeatBackend()
    backend.start_seat(SeatStart(role="bundle", seat_id="bundle_sales", tenant_id="acme", options={"bundle_id": "sales", "image_ref": BUNDLE_IMAGE, "namespace": "sales"}))
    docker.containers["motet-seat-bundle_sales"]["running"] = False  # stopped outside the platform

    out = backend.discard_seat("bundle_sales")

    assert out["success"]
    assert docker._seat("bundle_sales") is None
    assert registry.get("bundle_sales") is None


def test_retiring_a_bundle_seat_that_never_started_is_not_an_error(docker: _Docker, registry: SeatRegistry) -> None:
    out = wl.DockerSeatBackend().discard_seat("bundle_never")

    assert out["success"] and out["container"] == ""
    assert not any(c[1] == "rm" for c in docker.calls)


def test_a_minted_seat_stamps_its_own_row_and_is_a_ghost_once_its_container_stops(
    docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``motet local restart`` stops seat containers behind the platform's back; their rows must read as ghosts."""
    from motet.core.distributed.seats.tenant import _is_ghost_seat
    from motet.core.distributed.worker_readiness import _seat_lifecycle_from_environ

    backend = wl.DockerSeatBackend()
    assert backend.start_seat(SeatStart(role="worker", seat_id="core_g1", tenant_id="acme"))["success"]
    run = next(c for c in docker.calls if c[1] == "run")
    env = dict(run[i + 1].split("=", 1) for i, a in enumerate(run) if a == "-e")
    assert env["MOTET_SEAT_LIFECYCLE_BACKEND"] == "docker"

    # What the seat's own registration reads from that environment.
    monkeypatch.setenv("MOTET_SEAT_LIFECYCLE_BACKEND", env["MOTET_SEAT_LIFECYCLE_BACKEND"])
    row = SimpleNamespace(worker_id="core_g1", **_seat_lifecycle_from_environ())
    assert not _is_ghost_seat(row, running=backend.running_seat_ids())

    docker.containers["motet-seat-core_g1"]["running"] = False  # a docker stop the platform never saw
    assert _is_ghost_seat(row, running=backend.running_seat_ids())


def test_only_taskiq_seats_get_the_stamp_and_a_template_stamp_never_leaks() -> None:
    from motet.core.distributed.seats.backends_docker import _seat_env

    template = ["MOTET_REDIS_URL=redis://core_worker1:claim@valkey-gateway:6390/1", "MOTET_SEAT_LIFECYCLE_BACKEND=firecracker"]
    for role in ("worker", "media"):
        env = _seat_env(template, seat_id="core_ab12cd34", tenant_id="acme", role=role, concurrency=0)
        assert [e for e in env if e.startswith("MOTET_SEAT_LIFECYCLE_BACKEND=")] == ["MOTET_SEAT_LIFECYCLE_BACKEND=docker"]
    other = _seat_env(template, seat_id="mcp_1", tenant_id="acme", role="mcp_server", concurrency=0)
    assert not any(e.startswith("MOTET_SEAT_LIFECYCLE_BACKEND=") for e in other)
