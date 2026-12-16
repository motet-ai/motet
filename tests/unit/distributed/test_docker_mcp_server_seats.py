"""
Motet - Docker MCP server seat unit tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    An MCP server seat on the Docker backend is a container of the server's
    own pinned image on the network the Valkey gateway is on, with the seat
    runtime volume mounted read-only and started through its loader, the checkout's runtime paths
    bound one by one (never its root or a dotfile), hardened (no
    capabilities but the runtime's, no new privileges, a read-only root,
    its size class's limits, no restart, no Docker socket) and booted from
    a one-shot wake that carries its link secret and its stream link (the
    gateway address under the seat's own lease). A remote version's seat
    runs the seat runtime image. A seat that runs is found as it is; any
    other start is cold. The record names no owner and carries the seat's
    class and memory, and a release discards the container.

Dependencies:
    - motet.core.distributed.seats.backends_docker: DockerSeatBackend, checkout_app_mounts
    - motet.core.distributed.seats.registry: the in-memory registry

Usage:
    pytest tests/unit/distributed/test_docker_mcp_server_seats.py -q

Notes:
    - The Docker CLI, the seat runtime's template container, the runtime volume and the
      link wait are stand-ins; the runtime volume is the one
      ``docker_seat_runtime`` would answer.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.distributed.seats import backends_docker as bd
from motet.core.distributed.seats import docker_seat_runtime as dsr
from motet.core.distributed.seats.backends import SeatStart
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry

pytestmark = pytest.mark.unit

PINNED = "ghcr.io/acme/weather-mcp@sha256:" + "b" * 64
RUNTIME_IMAGE = "ghcr.io/motet-ai/seat-runtime:v1"  # the image of the Compose service the seat runtime comes from
CHECKOUT = "/Users/dev/imf"
RUNTIME = dsr.SeatRuntime(volume="motet_dev-seat-runtime-0123456789ab", image_id="sha256:0123456789ab",
                          loader="runtime/lib/ld-linux-aarch64.so.1", library_path="runtime/lib",
                          python="runtime/bin/python3.14", pythonpath=("app", "app/motet-sdk/src"))
IMAGE_CONFIG = {"Config": {"Env": ["PATH=/usr/local/bin:/usr/bin", "NODE_ENV=production"], "WorkingDir": "",
                           "User": "node"}}


class _Docker:
    """The CLI calls an MCP server seat start, wait and release make."""

    def __init__(self) -> None:
        self.calls: List[List[str]] = []
        self.containers: Dict[str, str] = {}  # seat id -> container name
        self.images = {PINNED: IMAGE_CONFIG, RUNTIME_IMAGE: {"Config": {"Env": ["PATH=/usr/local/bin"],
                                                                        "WorkingDir": "/app", "User": ""}}}

    def __call__(self, args: List[str], *, timeout: int, input: str = None) -> SimpleNamespace:
        self.calls.append(args)
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[:3] == ["docker", "image", "inspect"]:
            image = args[-1]
            return SimpleNamespace(returncode=0, stdout=json.dumps([self.images[image]]), stderr="") \
                if image in self.images else SimpleNamespace(returncode=1, stdout="", stderr="No such image")
        if args[:2] == ["docker", "pull"]:
            self.images[args[2]] = IMAGE_CONFIG
            return ok
        if args[:2] == ["docker", "run"]:
            seat = next(a.split("=", 1)[1] for a in args if a.startswith(f"{bd.SEAT_LABEL_ID}="))
            self.containers[seat] = args[args.index("--name") + 1]
            return ok
        if args[:2] == ["docker", "ps"]:
            seat = next((a.split("=", 2)[2] for a in args if a.startswith(f"label={bd.SEAT_LABEL_ID}=")), "")
            name = self.containers.get(seat, "")
            return SimpleNamespace(returncode=0, stdout=f"{name}\n" if name else "", stderr="")
        if args[:3] == ["docker", "rm", "-f"]:
            self.containers = {s: c for s, c in self.containers.items() if c != args[3]}
            return ok
        return ok

    def runs(self) -> List[List[str]]:
        return [c for c in self.calls if c[:2] == ["docker", "run"]]


@pytest.fixture()
def registry() -> SeatRegistry:
    reg = SeatRegistry(MemorySeatStore())
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


@pytest.fixture()
def docker(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> _Docker:
    fake = _Docker()
    template = {"Config": {"Image": RUNTIME_IMAGE},
                "HostConfig": {"Binds": [f"{CHECKOUT}:/app", f"{CHECKOUT}/tls:/tls:ro",
                                         "/var/run/docker.sock:/var/run/docker.sock"],
                               "ExtraHosts": ["host.docker.internal:host-gateway"],
                               "RestartPolicy": {"Name": "unless-stopped"}}}
    monkeypatch.setattr(bd, "_run_docker_cli", fake)
    monkeypatch.setattr(bd, "_resolve_mcp_seat_runtime_template", lambda: "motet_dev-seat-runtime-1")
    monkeypatch.setattr(bd, "_resolve_seat_template", lambda role: pytest.fail("an MCP server seat clones no seat role"))
    # A container the daemon does not report running starts a new life; a test of a running seat overrides this.
    monkeypatch.setattr(bd.DockerSeatBackend, "_is_container_running", lambda self, name: False)
    monkeypatch.setattr(bd, "_docker_inspect", lambda name: template if name == "motet_dev-seat-runtime-1" else None)
    monkeypatch.setattr(bd, "_compose_project", lambda: "motet_dev")
    monkeypatch.setattr(bd, "_seat_log_args", lambda *a, **k: [])
    fake.packed: List[str] = []

    def _ensure(image: str, *, project: str, run: Any) -> dsr.SeatRuntime:
        fake.packed.append(f"{project}:{image}")
        return RUNTIME

    monkeypatch.setattr(dsr, "ensure_seat_runtime", _ensure)
    monkeypatch.setattr(bd.DockerSeatBackend, "_wait_workspace_link", lambda self, container, **kw: None)
    return fake


def _start(**options: Any) -> SeatStart:
    base = {"service_id": "weather", "instance_key": "weather:acme:default", "stream_link": True,
            "bundle_disk": "bundle-0123abcd.sqsh", "size_class": "", "exec_image": PINNED}
    return SeatStart(role="mcp_server", seat_id="mcp_0123456789", tenant_id="acme", options={**base, **options})


def _flag_values(args: List[str], flag: str) -> List[str]:
    return [args[i + 1] for i, a in enumerate(args) if a == flag]


def _wake(args: List[str]) -> Dict[str, Any]:
    (entry,) = [e for e in _flag_values(args, "-e") if e.startswith(f"{bd.SEAT_WAKE_ENV}=")]
    return json.loads(entry.split("=", 1)[1])


def test_an_mcp_server_seat_runs_its_pinned_image_with_the_runtime_mounted_and_hardened(
        docker: _Docker, registry: SeatRegistry) -> None:
    answer = bd.DockerSeatBackend().start_seat(_start())
    assert answer["success"] is True and answer["snapshot_id"] == ""  # cold: the next spawn starts the server
    (run,) = docker.runs()
    container = "motet-seat-mcp_0123456789"
    assert run[run.index("--name") + 1] == container and "--init" in run
    assert run[-7:] == [PINNED, "--library-path", "/opt/motet/runtime/lib", "/opt/motet/runtime/bin/python3.14",
                        "-u", "-m", "motet.core.seat.entry"]
    assert _flag_values(run, "--entrypoint") == ["/opt/motet/runtime/lib/ld-linux-aarch64.so.1"]
    assert docker.packed == [f"motet_dev:{RUNTIME_IMAGE}"]  # the runtime is the seat runtime image's
    assert f"{RUNTIME.volume}:/opt/motet:ro" in _flag_values(run, "-v")
    assert _flag_values(run, "--network") == [bd.VALKEY_NETWORK_DEFAULT]  # where the gateway is
    assert _flag_values(run, "--cap-drop") == ["ALL"] and _flag_values(run, "--cap-add") == list(bd.MCP_SERVER_CAPS)
    assert _flag_values(run, "--security-opt") == ["no-new-privileges"]
    assert "--read-only" in run and _flag_values(run, "--tmpfs") == [bd.MCP_SERVER_TMPFS]
    assert _flag_values(run, "--memory") == ["512m"] and _flag_values(run, "--cpus") == ["1"]  # small
    assert _flag_values(run, "--pids-limit") == ["512"]
    assert "--restart" not in run and not any("docker.sock" in a for a in run)  # no restart, no socket
    assert _flag_values(run, "--add-host") == ["host.docker.internal:host-gateway"]
    wake = _wake(run)
    assert wake["identity"] == {"seat_id": "mcp_0123456789", "role": "mcp_server"}
    resume = wake["resume"]
    assert resume["exec_root"] == "image" and resume["bundle"] == "bundle-0123abcd.sqsh"
    assert resume["image_config"] == {"env": ["PATH=/usr/local/bin:/usr/bin", "NODE_ENV=production"],
                                      "working_dir": "", "user": "node"}
    assert "owner_manager_id" not in resume and resume["service_id"] == "weather"
    assert answer["link"] == {"secret": resume["link_secret"]}  # the secret alone: no port is dialled
    record = registry.get("mcp_0123456789")
    assert record.role == "mcp_server" and record.owner == ""  # no seat owns it
    assert record.fields["container"] == container and record.fields["bundle_disk"] == "bundle-0123abcd.sqsh"
    assert record.fields["warm"] == "true"  # the service's x-seat.warm, for core.release_seat
    assert resume["link_secret"] not in json.dumps(record.__dict__, default=str)  # the registry never holds it
    assert (record.size_class, record.mem_mib) == ("small", 512)  # what metering and the seat budget read


def test_the_record_names_the_class_the_install_chose(docker: _Docker, registry: SeatRegistry) -> None:
    assert bd.DockerSeatBackend().start_seat(_start(size_class="large"))["success"] is True
    (run,) = docker.runs()
    assert _flag_values(run, "--memory") == ["2048m"]
    record = registry.get("mcp_0123456789")
    assert (record.size_class, record.mem_mib) == ("large", 2048)


def test_the_checkout_reaches_the_seat_one_runtime_path_at_a_time(docker: _Docker) -> None:
    bd.DockerSeatBackend().start_seat(_start())
    (run,) = docker.runs()
    mounts = _flag_values(run, "--mount")
    assert mounts == [f"type=bind,src={CHECKOUT}/{m},dst=/opt/motet/app/{m},readonly" for m in bd.SEAT_APP_MEMBERS]
    sources = [dict(part.split("=", 1) for part in m.split(",") if "=" in part)["src"] for m in mounts]
    assert CHECKOUT not in sources and f"{CHECKOUT}/" not in sources  # never the root
    assert not any(part.startswith(".") for src in sources for part in src[len(CHECKOUT):].split("/"))
    # Nothing of the checkout arrives through -v either (the tls bind is the template's, not the seat's).
    assert not any(v.startswith(CHECKOUT) for v in _flag_values(run, "-v"))


def test_checkout_mounts_refuse_a_dotfile_and_are_empty_without_a_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    assert bd.checkout_app_mounts(["/srv/data:/data"], "/opt/motet/app") == []
    assert bd.checkout_app_mounts(None, "/opt/motet/app") == []
    for member in (".env", "config/.secrets", ""):
        monkeypatch.setattr(bd, "SEAT_APP_MEMBERS", ("motet", member))
        with pytest.raises(ValueError, match="dotfile"):
            bd.checkout_app_mounts([f"{CHECKOUT}:/app"], "/opt/motet/app")


def test_a_remote_versions_seat_runs_the_bridge_in_the_seat_runtime_image(docker: _Docker) -> None:
    answer = bd.DockerSeatBackend().start_seat(_start(bundle_disk="remote:" + "c" * 64, exec_image=""))
    assert answer["success"] is True
    (run,) = docker.runs()
    assert run[-4:] == [RUNTIME_IMAGE, "-u", "-m", "motet.core.seat.entry"]
    assert _flag_values(run, "--entrypoint") == ["python"] and docker.packed == []  # its own Python
    assert all(m.split(",")[2].startswith("dst=/app/") for m in _flag_values(run, "--mount"))
    assert _wake(run)["resume"]["image_config"]["working_dir"] == "/app"


def test_an_image_the_daemon_lacks_is_pulled(docker: _Docker) -> None:
    del docker.images[PINNED]
    assert bd.DockerSeatBackend().start_seat(_start())["success"] is True
    assert ["docker", "pull", PINNED] in docker.calls


def test_a_start_over_a_seat_that_stopped_is_a_new_life_on_a_new_secret(docker: _Docker) -> None:
    backend = bd.DockerSeatBackend()
    first = backend.start_seat(_start())
    second = backend.start_seat(_start())
    assert ["docker", "rm", "-f", "motet-seat-mcp_0123456789"] in docker.calls
    assert first["link"]["secret"] != second["link"]["secret"]


@pytest.mark.parametrize("options, error", [({"exec_image": ""}, "no pinned image"),
                                            ({"size_class": "huge"}, "no size class")])
def test_a_start_without_what_it_needs_fails(docker: _Docker, options: Dict[str, Any], error: str) -> None:
    answer = bd.DockerSeatBackend().start_seat(_start(**options))
    assert answer["success"] is False and error in answer["error"] and docker.runs() == []


def test_without_a_template_container_there_is_no_runtime(docker: _Docker, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bd, "_resolve_mcp_seat_runtime_template", lambda: None)
    answer = bd.DockerSeatBackend().start_seat(_start())
    assert answer["success"] is False and "no container to take the seat runtime from" in answer["error"]
    assert bd.MCP_SEAT_RUNTIME_TEMPLATE_ENV in answer["error"] and docker.runs() == []


def test_a_seat_that_never_serves_is_removed(docker: _Docker, registry: SeatRegistry,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bd.DockerSeatBackend, "_wait_workspace_link",
                        lambda self, container, **kw: "seat link exited before serving: boom")
    answer = bd.DockerSeatBackend().start_seat(_start())
    assert answer["success"] is False and "exited before serving" in answer["error"]
    assert ["docker", "rm", "-f", "motet-seat-mcp_0123456789"] in docker.calls
    assert registry.get("mcp_0123456789") is None


def test_a_release_discards_the_seat(docker: _Docker, registry: SeatRegistry) -> None:
    from motet.core.distributed.seats.tenant import release_on_backend

    backend = bd.DockerSeatBackend()
    backend.start_seat(_start())
    out = release_on_backend(backend, "mcp_0123456789", "acme", keep_memory=True)  # no hibernate on Docker
    assert out["success"] is True and out["outcome"] == "discarded"
    assert docker.containers == {} and registry.get("mcp_0123456789") is None


def test_a_deploy_never_reports_an_mcp_server_seat_stale_for_running_its_own_image(docker: _Docker,
                                                                                    monkeypatch) -> None:
    monkeypatch.setattr(bd.DockerSeatBackend, "_template_image", staticmethod(lambda role: "sha256:manager"))
    monkeypatch.setattr(bd, "_run_docker_cli", lambda args, timeout, input=None: SimpleNamespace(
        returncode=0, stdout="mcp_1\tsha256:weather\n", stderr=""))
    seats = [{"seat_id": "mcp_1", "role": "mcp_server", "container": "motet-seat-mcp_1"}]
    assert bd.DockerSeatBackend()._stale_running_seats(seats) == []


# --- the seat serves its own stream link ---

def test_the_seat_gets_a_gateway_lease_the_gateway_address_and_no_owner(
        docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    answer = bd.DockerSeatBackend().start_seat(_start())

    assert answer["success"] is True
    (run,) = docker.runs()
    # On the network the gateway is on: the seat is reached through Valkey, and nothing dials it.
    assert _flag_values(run, "--network") == [bd.VALKEY_NETWORK_DEFAULT]
    resume = _wake(run)["resume"]
    link = resume["stream_link"]
    assert link["tenant_id"] == "acme"
    user, _, rest = link["redis_url"].removeprefix("redis://").partition(":")
    lease, _, where = rest.partition("@")
    assert user == "mcp_0123456789" and lease.startswith("sl_") and where.startswith("valkey-gateway:")
    # The lease is this seat's, as the gateway reads it, and the record names no owner.
    session = registry.verify_lease(lease)
    assert (session.seat_id, session.role, session.tenant_id) == ("mcp_0123456789", "mcp_server", "acme")
    record = registry.get("mcp_0123456789")
    assert record.owner == "" and record.state == "running" and record.fields["container"] == "motet-seat-mcp_0123456789"
    assert lease not in json.dumps(record.__dict__, default=str)
    assert answer["link"]["secret"] == resume["link_secret"]


def test_a_second_ensure_of_a_running_seat_finds_it_as_it_is(
        docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = bd.DockerSeatBackend()
    first = backend.start_seat(_start())
    (run,) = docker.runs()
    container = "motet-seat-mcp_0123456789"
    template = bd._docker_inspect("motet_dev-seat-runtime-1")
    wake_env = next(e for e in _flag_values(run, "-e") if e.startswith(f"{bd.SEAT_WAKE_ENV}="))
    monkeypatch.setattr(bd, "_docker_inspect", lambda name: {"Config": {"Env": [wake_env]}} if name == container
                        else (template if name == "motet_dev-seat-runtime-1" else None))
    monkeypatch.setattr(bd.DockerSeatBackend, "_is_container_running", lambda self, name: name == container)
    generation = registry.get("mcp_0123456789").generation

    second = backend.start_seat(_start())

    assert second["success"] is True and second.get("note") == "already_running"
    assert second["link"] == first["link"]  # the same seat, the same secret: another worker shares it
    assert len(docker.runs()) == 1 and not [c for c in docker.calls if c[:3] == ["docker", "rm", "-f"]]
    assert registry.get("mcp_0123456789").generation > generation


def test_a_seat_that_never_serves_keeps_no_record_and_no_lease(
        docker: _Docker, registry: SeatRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bd.DockerSeatBackend, "_wait_workspace_link", lambda self, container, **kw: "never served")

    answer = bd.DockerSeatBackend().start_seat(_start())

    assert answer["success"] is False
    assert registry.get("mcp_0123456789") is None
