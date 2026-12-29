"""
Motet - Volume Copy Sequence Tests

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Random sequences of what happens to a tenant Valkey's volume across
    hosts (starts, releases, moves, slow uploads, reboots, lost answers,
    lost hosts), with the rules checked after every start: the copy opened
    is the newest there is, a restored memory is the one saved with that
    disk, one host runs the seat at a time, a bucket generation is written
    once, and a copy that lost holds its writes aside. The platform side is
    the real fleet, per-host backends and seat registry; each host is the
    real host agent and its webhook with the VM plumbing stubbed; the hosts
    share one fake bucket.

Dependencies:
    - motet.core.distributed.seats: the fleet, its backends, the registry
    - motet_firecracker (hosting/firecracker/src): the host agent under test
    - hosting/firecracker/tests: the fake bucket and snapshot helpers

Usage:
    pytest tests/unit/distributed/test_volume_copy_sequences.py -q

Notes:
    - A seed that fails is printed with its steps; run it alone with
      ``-k "seed-<n>"``.
    - ``VOLUME_SEQUENCE_SEEDS=0:400`` runs that many more sequences, to look
      for a failure the usual ones do not reach.
    - A volume's content is the list of writes made to it, so a copy says
      which life it belongs to.
"""

from __future__ import annotations

import importlib.util
import json
import os
import random
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import httpx
import pytest

import motet.core.distributed.seats.backends_firecracker as fc_mod
import motet.core.distributed.seats.backends_fleet as fleet_mod
from motet.core.distributed.seats.backends import SeatStart
from motet.core.distributed.seats.registry import HOST_STATE_LOST, MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.distributed.seats.shelf_keys import volume_copy
from tests.unit.distributed.test_seat_shelf_keys import service  # noqa: F401  (the tenant's key service)
from tests.fixtures.memory_redis import MemoryRedis

_HOSTING = Path(__file__).resolve().parents[3] / "hosting" / "firecracker"
SEAT = VOLUME = "valkey_acme"
HOSTS = ("fc-host-1", "fc-host-2", "fc-host-3")


def _host_tests() -> Any:
    """The host agent's package and its test helpers, imported as its own suite does."""
    if str(_HOSTING / "src") not in sys.path:
        sys.path.insert(0, str(_HOSTING / "src"))
    spec = importlib.util.spec_from_file_location("motet_fc_host_conftest", _HOSTING / "tests" / "conftest.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Host:
    """One seat host: the real agent on a folder that outlives its reboots."""

    def __init__(self, host_id: str, base: Path, cloud: Any, monkeypatch: pytest.MonkeyPatch, helpers: Any) -> None:
        self.host_id, self.base, self.cloud, self.monkeypatch, self.helpers = host_id, base, cloud, monkeypatch, helpers
        self.unreachable = False
        self.uplink = True
        self.lose_answer = ""  # "before": the next start or stop never arrives; "after": it runs and its answer is lost
        self.agent: Any = None
        self.boot()

    def boot(self) -> None:
        """The agent's process starts: first boot, or after a reboot that ended every VM."""
        from motet_firecracker import shelf_sync as ss
        from motet_firecracker import vm as vm_mod
        from motet_firecracker.bake.roles import VALKEY, golden_alias
        from motet_firecracker.config import HostAgentConfig
        from motet_firecracker.vm import FirecrackerHost

        snapshots = self.base / "snapshots"
        config = HostAgentConfig(
            base_dir=self.base, snapshots_dir=snapshots, kernel_path=self.base / "vmlinux", rootfs_path=snapshots / "rootfs.ext4",
            run_dir=self.base / "run", vcpu_count=2, mem_size_mib=2048, subnet_octet=77, guest_ip="192.168.127.2",
            guest_host_ip="192.168.127.1", tap_name="tap-motet", tap_mac="AA:FC:00:00:00:01", identity_port=16380,
            guest_entry_src=None, guest_vault_resolve_url="http://10.0.0.1/", runtime_s3="s3://bkt/runtime",
            tenant_valkey_dir=self.base / "handoff")
        agent = FirecrackerHost(config)
        agent.seat_logs = None
        patch = self.monkeypatch.setattr
        for name in ("setup_slot", "teardown_slot", "nudge_guest_arp"):
            patch(agent.network, name, lambda slot: None)
        patch(agent.network, "expose_guest_port", lambda slot, port: {"host": "10.77.1.2", "port": 6379})
        for name in ("write_identity", "write_resume", "write_hibernate", "clear_hibernate", "clear_resume", "clear_markers", "start"):
            patch(agent.identity, name, lambda *a, **k: None)
        patch(agent, "_prepare_rootfs_copy", lambda dest, **k: "reflink")
        patch(agent, "_spawn_firecracker", lambda *a, **k: MagicMock(pid=4242, poll=MagicMock(return_value=None)))
        patch(agent, "current_bake", lambda: {"rootfs": "w1"})
        patch(agent, "_vmm_alive", lambda pid, slot: False)
        agent.shelf_sync = ss.ShelfSync(config, agent, runner=self.cloud, log=lambda line: None)
        agent._shelf_pusher = pusher = ss.ShelfPusher(agent.shelf_sync)
        pusher.parallel = 0  # no thread of its own: jobs run when ``upload`` says
        patch(pusher, "wait_jobs", lambda jobs, timeout: self.upload())
        for folder in (config.volumes_path, snapshots, self.base / "run"):
            folder.mkdir(parents=True, exist_ok=True)
        size = VALKEY.default_size_class
        golden = f"{golden_alias(VALKEY, size)}-1726400000"
        if agent.inventory.get(golden) is None:
            (snapshots / "rootfs.ext4").write_bytes(b"base")
            self._snapshot(agent, golden, kind=VALKEY.golden_kind, size_class=size)
            for name in (size, ""):
                path = config.volume_template_path(VALKEY.name, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"[]".ljust(8192, b" "))
        self.agent, self.vm_mod = agent, vm_mod
        agent.adopt_running_seats()

    def _snapshot(self, agent: Any, snapshot_id: str, **fields: Any) -> None:
        folder = agent.inventory.snapshot_dir(snapshot_id)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "vm.snap").write_bytes(b"snap")
        (folder / "vm.mem").write_bytes(b"golden")
        agent.inventory.write_record(snapshot_id, **self.helpers.record_fields(
            fields.pop("kind"), kernel="vmlinux", bake={"rootfs": "w1"}, drive=str(agent.config.rootfs_path), **fields))

    # --- the volume ---

    @property
    def path(self) -> Path:
        return self.agent.config.volumes_path / f"{VOLUME}.ext4"

    def writes(self) -> List[int]:
        return json.loads(self.path.read_bytes()) if self.path.is_file() else []

    def write(self, value: int) -> None:
        self.path.write_bytes(json.dumps([*self.writes(), value]).encode().ljust(8192, b" "))

    def aside(self) -> List[List[int]]:
        return [json.loads(p.read_bytes()) for p in self.agent.config.volumes_path.glob(f"{VOLUME}.aside-*.ext4")]

    @property
    def runs(self) -> bool:
        return SEAT in self.agent.seats

    def upload(self) -> bool:
        """Run the queued uploads, unless this host's uplink is stuck."""
        pusher = self.agent._shelf_pusher
        if not self.uplink:
            return not pusher._pending
        pusher._workers += 1
        pusher._run()
        return True

    # --- what the platform's calls reach ---

    def call(self, method: str, path: str, body: Optional[Dict[str, Any]]) -> Any:
        from fastapi.testclient import TestClient
        from motet_firecracker import webhook

        if self.unreachable:
            raise httpx.ConnectError("connect failed")
        lost, self.lose_answer = (self.lose_answer, "") if path == fc_mod.LIFECYCLE_PATH else ("", self.lose_answer)
        if lost == "before":
            raise httpx.ReadTimeout("no answer")
        webhook._host = self.agent
        answer = TestClient(webhook.app).request(method, path, json=body)
        if lost:
            raise httpx.ReadTimeout("no answer")
        return answer


class World:
    """The platform, its hosts, and what the volume's writes should be."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int) -> None:
        self.random = random.Random(seed)
        self.steps: List[str] = []
        self.monkeypatch = monkeypatch
        helpers = _host_tests()
        self.cloud = helpers.FakeCloud()
        self._stub_vms()
        self.hosts = {h: Host(h, tmp_path / h, self.cloud, monkeypatch, helpers) for h in HOSTS}
        self.registry = SeatRegistry(MemorySeatStore())
        set_seat_registry(self.registry)
        monkeypatch.setattr(SeatRegistry, "RECONCILE_GRACE_SECONDS", 0.0)
        monkeypatch.setenv("MOTET_LIFECYCLE_FC_HOSTS", ",".join(f"{h}=http://{h}:9400" for h in HOSTS))
        self.registry.ensure_configured_hosts()

        def _agent(backend: Any, method: str, path: str, *, timeout: float, json: Any = None) -> Any:
            return self.hosts[backend.registry_host_id].call(method, path, json)

        monkeypatch.setattr(fc_mod.FirecrackerSeatBackend, "_agent", _agent)
        fc_mod._CONFIRMED.clear()
        self.fleet = fleet_mod.FirecrackerSeatFleet(timeout_seconds=30, token="")
        monkeypatch.setattr(self.fleet, "_candidates", self._candidates)
        self.target = HOSTS[0]
        self.counter = 0
        self.last_host, self.last = "", []  # the newest writes, and the host whose seat made them
        self.took_over = False  # that seat replaced a lost host's and wrote nothing yet: the lost one's upload may still land
        self.generations: Dict[int, List[int]] = {}
        self.lost_writes: Dict[str, List[List[int]]] = {h: [] for h in HOSTS}  # what a lost host still held

    def _stub_vms(self) -> None:
        """A VM that saves its disk's writes as its memory."""
        from motet_firecracker import vm as vm_mod
        from motet_firecracker import vm_disks

        world = self

        class _Api:
            def __init__(self, socket: Path) -> None:
                self.host = next(h for h in world.hosts.values() if Path(socket).is_relative_to(h.base)) if socket else None

            def snapshot_create(self, snap: str, mem: str, snapshot_type: str = "Full") -> None:
                assert self.host is not None
                Path(snap).write_bytes(b"snap")
                Path(mem).write_bytes(json.dumps(self.host.writes()).encode())

            def __getattr__(self, name: str) -> Any:
                return MagicMock()

        self.monkeypatch.setattr(vm_mod, "FirecrackerAPI", _Api)
        self.monkeypatch.setattr(vm_mod, "_wait_marker", self._wait_marker)
        self.monkeypatch.setattr(vm_mod, "QUIESCE_LINE_WAIT_S", 0.0)
        self.monkeypatch.setattr(vm_disks, "ensure_template", lambda *a, **k: None)
        self.monkeypatch.setattr(vm_disks, "resize_volume", lambda *a, **k: "same")
        self.quiesces = True

    def _wait_marker(self, path: Path, needle: str, timeout: float, **_: Any) -> None:
        from motet_firecracker.bake.roles import VALKEY
        from motet_firecracker.vm_support import SeatError

        if needle == VALKEY.quiesce_marker and not self.quiesces:
            raise SeatError("the guest did not quiesce")

    def _candidates(self, seat_id: str, **_: Any) -> Any:
        """Where the step says, with the hint placement gives: the record's version, where it can be had."""
        record = self.registry.get(seat_id)
        hint = record.snapshot_id if record is not None and (record.snapshot_pushed or record.snapshot_host == self.target) else ""
        return fleet_mod.Placement([(self.fleet.backends()[self.target], hint)])

    # --- steps ---

    def up(self) -> List[str]:
        return [h for h, host in self.hosts.items() if not host.unreachable]

    def lost(self, host_id: str) -> bool:
        host = self.registry.get_host(host_id)
        return host is not None and host.state == HOST_STATE_LOST

    def running_on(self) -> str:
        record = self.registry.get(SEAT)
        return record.host_id if record is not None and record.state == "running" else ""

    def start(self, answer: str = "", on: str = "") -> None:
        if self.running_on():
            return
        self.target = on or self.random.choice(self.up())
        host = self.hosts[self.target]
        host.lose_answer = answer
        before = {h: (self.hosts[h].writes(), self.hosts[h].runs) for h in HOSTS}
        result = self.fleet.start_seat(SeatStart(role="valkey", seat_id=SEAT, tenant_id="acme",
                                                 options={"volume_id": VOLUME, "valkey_password": "pw"}))
        host.lose_answer = ""
        self.check_bucket()  # the start may have waited for an upload
        self.steps[-1] += f" on {self.target}: {result.get('snapshot_id') or result.get('note') or result.get('error')}"
        if self.last_host not in ("", self.target) and self.lost(self.last_host) and volume_copy(
                self.registry, VOLUME).host == self.target:
            self.give_up_on_last_host()
        if host.runs and not before[self.target][1]:
            self.check_opened(host, before[self.target][0], str(host.agent.seats[SEAT].snapshot_id))

    def in_bucket(self) -> List[int]:
        return self.generations[max(self.generations)] if self.generations else []

    def give_up_on_last_host(self) -> None:
        """A start went elsewhere while the last host was lost: what it never uploaded is not there to open, the bucket's newest is."""
        if self.in_bucket() != self.last:
            self.lost_writes[self.last_host].append(self.last)
        self.last_host, self.last, self.took_over = self.target, self.in_bucket(), True

    def check_opened(self, host: Host, had: List[int], snapshot_id: str) -> None:
        opened = host.writes()
        if self.took_over and (opened == self.in_bucket() or opened in self.lost_writes[host.host_id]):
            self.last = opened  # the lost host's upload landed after all, or it is back itself, and nothing was written in its place
        assert opened == self.last, f"opened {opened}, the newest is {self.last}"
        if had and had != opened and had in self.lost_writes[host.host_id] and had not in self.generations.values():
            # One that was uploaded, however late, is in the bucket's own version history.
            assert had in host.aside(), f"{had} was neither opened nor set aside"
        memory = (host.agent.inventory.snapshot_dir(snapshot_id) / "vm.mem").read_bytes()
        assert memory == b"golden" or json.loads(memory) == opened, f"memory {memory!r} on disk {opened}"
        self.last_host = host.host_id
        for other in self.hosts.values():
            assert other is host or not other.runs or other.unreachable or self.lost(other.host_id), "the seat runs twice"

    def write(self) -> None:
        for host in self.hosts.values():
            if host.runs and host.host_id == self.last_host:
                self.counter += 1
                host.write(self.counter)
                self.last, self.took_over = host.writes(), False

    def release(self, answer: str = "") -> None:
        if not self.running_on() or self.hosts[self.running_on()].unreachable:
            return
        self.quiesces = quiesces = self.random.random() < 0.7
        host = self.hosts[self.running_on()]
        host.lose_answer = answer
        result = self.fleet.hibernate_seat(SEAT, "acme", force=True)
        host.lose_answer = ""
        self.steps[-1] += f" quiesces={quiesces}: {result.get('outcome')} {result.get('volume_push')}"

    def upload(self, of: str = "") -> None:
        host = self.hosts[of or self.random.choice(HOSTS)]
        host.uplink = True
        host.upload()
        self.steps[-1] += f" from {host.host_id}"

    def stick_uplink(self) -> None:
        self.hosts[self.random.choice(HOSTS)].uplink = False

    def reboot(self) -> None:
        host = self.hosts[self.random.choice(self.up())]
        self.steps[-1] += f" {host.host_id}"
        host.boot()

    def cut_off(self, of: str = "") -> None:
        """A host stops answering until the platform declares it lost; its seat may run on."""
        if len(self.up()) < 3:
            return
        host = self.hosts[of or self.random.choice(self.up())]
        host.unreachable = True
        self.registry.lose_host(host.host_id)
        self.steps[-1] += f" {host.host_id}"

    def come_back(self) -> None:
        for host in self.hosts.values():
            if host.unreachable:
                host.unreachable = False
                if self.random.random() < 0.5:
                    host.boot()
                self.steps[-1] += f" {host.host_id}"
        self.look()

    def move(self) -> None:
        if self.running_on():
            return
        target = self.random.choice(self.up())
        report = self.fleet.move_tenant("acme", target, wait_seconds=1.0)
        self.steps[-1] += f" to {target}: {report.get('note') or 'moved'} {report['errors']}"

    def check_no_copies_left(self) -> None:
        """Hosts the seat does not run on keep neither its volume nor a version saved on it."""
        for host in self.hosts.values():
            if host.host_id != self.running_on():
                assert not host.path.is_file(), f"{host.host_id} keeps the volume"
                assert not [r for r in host.agent.inventory.list() if r.volume_id], f"{host.host_id} keeps a version of it"

    def look(self) -> None:
        """The platform's pass over its hosts: what they run, what they owe, seats no record names."""
        self.fleet.reconcile_seat_registry()

    def check_bucket(self) -> None:
        """Each generation is written once, and a later one holds the newest writes there were."""
        for key in [k for k in self.cloud.bucket if VOLUME in k and k.endswith("manifest.json")]:
            gen = int(json.loads(self.cloud.bucket[key]).get("generation") or 0)
            if gen and gen not in self.generations:
                assert gen > max(self.generations, default=0), f"generation {gen} after {max(self.generations)}"
                self.generations[gen] = self.uploaded(gen)

    def uploaded(self, gen: int) -> List[int]:
        """What the host that pushed ``gen`` holds: its file has not been written since (its marker says so)."""
        for host in self.hosts.values():
            sync = host.agent.shelf_sync
            if int(sync.volume_sync(VOLUME).get("gen") or 0) == gen and sync.volume_pushed(VOLUME):
                return host.writes()
        raise AssertionError(f"no host holds generation {gen} as it was pushed")


STEPS = {"start": 6, "write": 6, "release": 6, "upload": 3, "look": 4, "move": 3, "reboot": 2, "stick_uplink": 1,
         "start_unanswered": 1, "start_unsent": 1, "release_unanswered": 1, "release_unsent": 1, "cut_off": 2, "come_back": 2}
_FIRST, _, _END = os.environ.get("VOLUME_SEQUENCE_SEEDS", "0:40").partition(":")
SEEDS = range(int(_FIRST), int(_END))
ANSWERS = {"unanswered": "after", "unsent": "before"}


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: Any, request: pytest.FixtureRequest) -> Any:  # noqa: F811
    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    from motet.core.distributed import tenant_valkeys

    monkeypatch.setattr(tenant_valkeys, "read_password", lambda tid, vault=None: "pw")
    monkeypatch.setattr(tenant_valkeys, "forget_tenant_valkey_url", lambda tid: None)
    yield World(tmp_path, monkeypatch, request.param)
    set_seat_registry(None)


@pytest.mark.parametrize("world", SEEDS, indirect=True, ids=lambda seed: f"seed-{seed}")
def test_whatever_happens_a_start_opens_the_newest_copy_with_its_own_memory(world: World) -> None:
    names, weights = list(STEPS), list(STEPS.values())
    try:
        for _step in range(60):
            name = world.random.choices(names, weights)[0]
            world.steps.append(name)
            call, _, answer = name.partition("_") if name.endswith(tuple(ANSWERS)) else (name, "", "")
            getattr(world, call)(*([ANSWERS[answer]] if answer else []))
            world.check_bucket()
        # Everything answers again: the seat starts wherever it is put, on the newest writes.
        world.steps.append("settle")
        for host in world.hosts.values():
            host.uplink = True
        world.come_back()
        for _pass in range(3):
            world.look()
            world.release()
            for host in world.hosts.values():
                host.upload()
                world.check_bucket()
        world.steps.append("last start")
        world.start()
        assert world.running_on(), "the seat does not start once every host answers"
        world.look()
        world.check_no_copies_left()
    except BaseException:
        print("\n".join(f"{i}: {step}" for i, step in enumerate(world.steps)))
        print("copy:", volume_copy(world.registry, VOLUME), "bucket:", world.generations, "newest:", world.last, world.last_host)
        raise


@pytest.mark.parametrize("world", [0], indirect=True)
def test_a_lost_hosts_late_upload_never_takes_the_place_of_what_was_written_since(world: World) -> None:
    """Its release queued an upload the platform never heard of; it lands while the seat runs on elsewhere."""
    first, second, third = HOSTS
    world.steps.append("lost upload")
    world.start(on=first)
    world.write()
    world.release()
    world.upload(of=first)
    world.check_bucket()
    world.start(on=first)
    world.write()
    world.release(answer="after")
    world.cut_off(of=first)
    world.start(on=second)
    assert world.last == [1]  # what the first host's last life wrote is on that host only
    world.write()
    world.upload(of=first)
    world.check_bucket()
    assert world.in_bucket() == [1, 2]
    world.release()
    world.upload(of=second)
    world.check_bucket()
    assert world.in_bucket() == [1, 3]
    world.look()
    world.start(on=third)
    assert world.running_on() == third and world.hosts[third].writes() == [1, 3]


def _downloads(world: World) -> List[str]:
    """The bucket objects of the volume and its versions fetched to a file so far."""
    return [c[-2] for c in world.cloud.commands if c[:3] == ["aws", "s3", "cp"] and c[-2].startswith("s3://") and c[-1] != "-"
            and "valkey" in c[-2]]


def _released_on(world: World, host_id: str) -> None:
    """The seat ran on ``host_id``, wrote, and was put to sleep there with its memory saved."""
    world.steps.append("slept")
    world.start(on=host_id)
    world.write()
    result = world.fleet.hibernate_seat(SEAT, "acme", force=True)
    assert result.get("success"), result


@pytest.mark.parametrize("world", [0], indirect=True)
def test_a_moved_valkeys_files_are_on_its_new_host_before_it_wakes_there(world: World) -> None:
    """G606: the first wake after a move downloaded them, longer than a login waits."""
    first, second, _third = HOSTS
    _released_on(world, first)
    report = world.fleet.move_tenant("acme", second, wait_seconds=1.0)
    assert report["moved"] == [SEAT] and report["valkey_pull"]["success"], report
    assert (report["valkey_pull"]["version"], report["valkey_pull"]["volume"]) == ("here", "present")
    assert world.hosts[second].writes() == [1] and not world.hosts[second].runs
    fetched = _downloads(world)
    assert fetched
    world.start(on=second)
    assert world.running_on() == second and _downloads(world) == fetched  # the wake fetched nothing more
    assert not str(world.hosts[second].agent.seats[SEAT].snapshot_id).startswith("valkey.")  # from its own memory, not a golden


@pytest.mark.parametrize("world", [0], indirect=True)
def test_files_fetched_for_a_move_that_did_not_happen_are_never_opened_as_the_newest(world: World) -> None:
    """The Valkey wakes where it was after the target fetched its files, and writes on: the target's copy is an old one."""
    first, second, _third = HOSTS
    _released_on(world, first)
    rehome = world.registry.rehome
    world.monkeypatch.setattr(world.registry, "rehome", lambda *a, **k: None)
    report = world.fleet.move_tenant("acme", second, wait_seconds=1.0)
    world.monkeypatch.setattr(world.registry, "rehome", rehome)
    assert report["note"] == "not_moved" and world.hosts[second].writes() == [1]
    world.start(on=first)
    world.write()
    world.release()
    world.upload(of=first)
    world.check_bucket()
    world.start(on=second)
    assert world.running_on() == second and world.hosts[second].writes() == [1, 2]


@pytest.mark.parametrize("world", [0], indirect=True)
def test_a_target_that_cannot_fetch_ahead_still_takes_the_move(world: World) -> None:
    first, second, _third = HOSTS
    _released_on(world, first)
    from motet_firecracker.vm import FirecrackerHost

    world.monkeypatch.setattr(FirecrackerHost, "pull_ahead", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no disk")))
    from fastapi.testclient import TestClient
    from motet_firecracker import webhook

    host = world.hosts[second]
    real_call = host.call

    def call(method: str, path: str, body: Any) -> Any:
        if path != "/shelf/pull":
            return real_call(method, path, body)
        webhook._host = host.agent
        return TestClient(webhook.app, raise_server_exceptions=False).request(method, path, json=body)

    world.monkeypatch.setattr(host, "call", call)
    report = world.fleet.move_tenant("acme", second, wait_seconds=1.0)
    assert report["moved"] == [SEAT] and not report["valkey_pull"]["success"] and "500" in report["valkey_pull"]["error"]
    world.start(on=second)
    assert world.running_on() == second and world.hosts[second].writes() == [1]
