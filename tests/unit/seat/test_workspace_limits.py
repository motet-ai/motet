"""
Motet - Workspace Limit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    What a workspace's size does to a call on the link server: a call the
    kernel killed for the workspace's memory answers ``killed`` with
    ``for: memory`` and the limit; the soft disk check (a volume with no
    quota) kills a call that takes ``/scratch`` past its limit, refuses a
    ``write`` while it is over, kills a call that starts over and adds to it,
    and runs a call that frees space to its end however long its delete
    takes. The worker side turns ``killed`` into the shells' ``killed_for``
    and ``killed_note``. The runtime's size classes match the host agent's.

Dependencies:
    - motet.core.seat.workspace_server: WorkspaceLinkServer, DiskGuard,
      scratch_used_bytes, oom_kills, plain_launcher
    - motet.core.distributed.seats.roles: SIZE_CLASSES, workspace_size
    - motet_firecracker.bake.roles, imported from hosting/firecracker/src

Usage:
    pytest tests/unit/seat/test_workspace_limits.py -q

Notes:
    - The server runs on a loopback port with ``plain_launcher`` and a
      ``tmp_path`` scratch root; ``oom_kills`` is patched to count up during
      a call, since a unit test cannot run a real cgroup.
    - The disk check runs every 0.05 s here (``DiskGuard.interval_s``). The
      disk test renames a file into the scratch root whole, so the check
      measures the same size however loaded the machine is. The freeing
      call is not killed when a check runs before its ``rm`` does, since a
      call that starts over the limit is killed only for growing past it.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from motet.core.seat import workspace_server as wsrv


def _server(root: Path, **kw: Any) -> wsrv.WorkspaceLinkServer:
    server = wsrv.WorkspaceLinkServer(launcher=wsrv.plain_launcher, env=lambda extra=None: {"PATH": "/usr/bin:/bin"},
                                      log=lambda line: None, root=str(root), port=0, **kw)
    if server.disk is not None:
        server.disk.interval_s = 0.05
    return server


async def _call(port: int, header: Dict[str, Any], files: List[Tuple[str, bytes]] = ()) -> Dict[str, Any]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(json.dumps(header).encode() + b"\n")
    for path, content in files:
        writer.write(json.dumps({"type": "file", "path": path, "size": len(content), "mode": 0o644}).encode() + b"\n" + content)
    writer.write(b'{"type": "run"}\n')
    await writer.drain()
    answer = json.loads(await reader.readline())
    while answer.get("type") == "result":
        if json.loads(await reader.readline())["type"] == "done":
            break
    writer.close()
    return answer


async def _listen(server: wsrv.WorkspaceLinkServer) -> int:
    await server.listen()
    return server.server.sockets[0].getsockname()[1]


def _exec(command: str, timeout: float = 10) -> Dict[str, Any]:
    return {"type": "exec", "argv": ["sh", "-c", command], "cwd": ".", "timeout": timeout}


def test_a_call_killed_for_memory_names_the_cause_and_the_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kills = iter([0, 1])  # before and after the call: the kernel killed one
    monkeypatch.setattr(wsrv, "oom_kills", lambda: next(kills))
    monkeypatch.setattr(wsrv, "memory_limit_bytes", lambda: 1 << 30)

    async def run():
        server = _server(tmp_path)
        port = await _listen(server)
        answer = await _call(port, _exec("kill -9 $$"))
        server.server.close()
        return answer

    answer = asyncio.run(run())
    assert answer["exit_code"] != 0 and answer["killed"] == {
        "for": "memory", "memory_limit_bytes": 1 << 30,
        "note": "killed: the command ran this workspace out of memory (its 1.00 GiB limit)",
    }


def test_a_call_that_succeeds_or_a_count_that_did_not_move_is_not_a_memory_kill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    count = tmp_path / "oom_kills"
    count.write_text("0")
    monkeypatch.setattr(wsrv, "oom_kills", lambda: int(count.read_text()))

    async def run():
        server = _server(tmp_path)
        port = await _listen(server)
        fine = await _call(port, _exec("echo 1 > oom_kills"))  # the count moved, but the call exited 0
        failed = await _call(port, _exec("exit 1"))  # it failed, but nothing was killed
        server.server.close()
        return fine, failed

    fine, failed = asyncio.run(run())
    assert "killed" not in fine and "killed" not in failed


def test_the_soft_disk_check_kills_a_call_past_the_limit_refuses_writes_and_lets_a_call_free_space(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    async def run():
        server = _server(scratch, scratch_limit_bytes=1 << 20)
        port = await _listen(server)
        # The 4 MiB is written outside /scratch and renamed in, so the check never measures a half-written file.
        filled = await _call(port, _exec("head -c 4194304 /dev/zero > ../big.part && mv ../big.part big; sleep 5"))
        await asyncio.sleep(0.2)  # the background measure after the call
        refused = await _call(port, {"type": "write"}, [("note.txt", b"x")])
        # Over the limit when it starts, this call adds to /scratch: killed.
        grown = await _call(port, _exec("head -c 1048576 /dev/zero > ../more.part && mv ../more.part more; sleep 5"))
        # The first check may run before the rm does: still over, but not grown, so the call runs to its end.
        freed = await _call(port, _exec("sleep 0.2; rm big more"))
        await asyncio.sleep(0.2)
        written = await _call(port, {"type": "write"}, [("note.txt", b"x")])
        server.server.close()
        return filled, refused, grown, freed, written

    filled, refused, grown, freed, written = asyncio.run(run())
    assert filled["killed"]["for"] == "disk" and filled["killed"]["limit_bytes"] == 1 << 20
    assert filled["killed"]["used_bytes"] >= 4 << 20
    assert filled["killed"]["note"].startswith("killed: /scratch holds 4.") and "past this workspace's 1.0 MiB" in filled["killed"]["note"]
    assert refused["type"] == "error" and refused["message"].startswith("cannot write: /scratch holds")
    assert grown["killed"]["for"] == "disk" and grown["killed"]["used_bytes"] >= 5 << 20
    assert freed["exit_code"] == 0 and "killed" not in freed
    assert written["type"] == "result"
    assert not (scratch / "big").exists()


def test_no_limit_means_no_disk_check(tmp_path: Path) -> None:
    assert _server(tmp_path).disk is None


def test_every_result_reports_scratch_from_statvfs_on_a_volume_that_holds_its_size(tmp_path: Path) -> None:
    async def run():
        server = _server(tmp_path)
        port = await _listen(server)
        ran = await _call(port, _exec("true"))
        wrote = await _call(port, {"type": "write"}, [("note.txt", b"x")])
        read = await _call(port, {"type": "read", "paths": ["absent.txt"]})  # no frames back
        refused = await _call(port, {"type": "read"})
        server.server.close()
        return ran, wrote, read, refused

    ran, wrote, read, refused = asyncio.run(run())
    expected = wsrv.scratch_usage(str(tmp_path))
    for answer in (ran, wrote, read):
        assert answer["scratch"]["total_bytes"] == expected["total_bytes"]
        assert 0 < answer["scratch"]["used_bytes"] <= answer["scratch"]["total_bytes"]
    assert "scratch" not in refused  # an error carries no usage


def test_the_soft_check_reports_its_walk_against_its_limit_from_the_first_answer(tmp_path: Path) -> None:
    (tmp_path / "kept.bin").write_bytes(b"x" * (512 << 10))  # on the volume before the server starts

    async def run():
        server = _server(tmp_path, scratch_limit_bytes=8 << 20)
        port = await _listen(server)
        first = await _call(port, {"type": "read", "paths": ["absent.txt"]})
        server.server.close()
        return first

    first = asyncio.run(run())
    assert first["scratch"]["total_bytes"] == 8 << 20
    assert first["scratch"]["used_bytes"] >= 512 << 10


def test_scratch_use_counts_allocated_blocks_and_a_hard_link_once(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "a").write_bytes(b"x" * (256 << 10))
    os.link(tmp_path / "d" / "a", tmp_path / "b")
    used = wsrv.scratch_used_bytes(str(tmp_path))
    assert 256 << 10 <= used < 2 * (256 << 10)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="oom_score_adj is Linux /proc")
def test_a_call_is_the_kernels_first_choice_at_an_oom(tmp_path: Path) -> None:
    async def run():
        server = _server(tmp_path)
        port = await _listen(server)
        answer = await _call(port, _exec("cat /proc/self/oom_score_adj"))
        server.server.close()
        return answer

    assert asyncio.run(run())["stdout"].strip() == str(wsrv.OOM_SCORE_ADJ_CALL)


def test_the_counter_files_are_read_by_name() -> None:
    assert wsrv._counter("low 0\noom 2\noom_kill 3\n", "oom_kill") == 3
    assert wsrv._counter("pgfault 9\n", "oom_kill") == 0


def test_the_kill_reaches_the_shell_result_after_the_return_code() -> None:
    from motet.core.execution.models import ExecutionResult
    from motet.core.tools.builtin import shell_common

    r = ExecutionResult(exit_code=-9, killed_for="memory", killed_note="killed: out of memory")
    result = shell_common._lead({"process_status": shell_common.process_status(r), "returncode": -9, "stdout": ""}, r)
    assert list(result) == ["process_status", "returncode", "killed_for", "killed_note", "stdout"]
    assert result["process_status"] == "failed" and result["killed_note"] == "killed: out of memory"
    plain = ExecutionResult(exit_code=1)
    assert "killed_for" not in shell_common._lead({"process_status": "failed", "returncode": 1}, plain)


def test_a_full_scratch_warns_after_the_return_code_and_a_roomy_one_says_nothing() -> None:
    from motet.core.execution.models import ExecutionResult
    from motet.core.tools.builtin import shell_common

    full = ExecutionResult(exit_code=0, scratch={"used_bytes": 9 << 28, "total_bytes": 10 << 28})
    result = shell_common._lead({"process_status": "succeeded", "returncode": 0, "stdout": ""}, full)
    assert list(result) == ["process_status", "returncode", "workspace_disk", "stdout"]
    assert result["workspace_disk"]["used_percent"] == 90
    assert result["workspace_disk"]["note"].startswith("/scratch is 90% full (2.25 GiB of 2.50 GiB)")
    roomy = ExecutionResult(exit_code=0, scratch={"used_bytes": 8 << 28, "total_bytes": 10 << 28})  # 80%: not past it
    assert "workspace_disk" not in shell_common._lead({"process_status": "succeeded", "returncode": 0}, roomy)
    unknown = ExecutionResult(exit_code=0)
    assert "workspace_disk" not in shell_common._lead({"process_status": "succeeded", "returncode": 0}, unknown)


def test_workspace_sizes_by_kind_and_the_host_agent_names_the_same_classes() -> None:
    from motet.core.distributed.seats import roles

    assert roles.workspace_size({"skill_name": "pdf"}).size_class.name == "small"
    assert roles.workspace_size({"skill_name": "pdf"}).volume_bytes == 2 << 30
    assert roles.workspace_size({}).size_class.name == "medium" and roles.workspace_size({}).volume_bytes == 5 << 30
    host_src = Path(__file__).resolve().parents[3] / "hosting" / "firecracker" / "src"
    if str(host_src) not in sys.path:
        sys.path.insert(0, str(host_src))
    from motet_firecracker.bake import roles as host_roles

    assert {n: (c.mem_mib, c.vcpus) for n, c in roles.SIZE_CLASSES.items()} == {
        n: (c.mem_mib, c.vcpus) for n, c in host_roles.SIZE_CLASSES.items()
    }
    # A workspace golden per class is cut against a volume of the class's size: the two tables name the same.
    assert {n: int(size[:-1]) << 30 for n, size in host_roles.WORKSPACE_VOLUME_SIZES.items()} == roles.WORKSPACE_VOLUME_BYTES
    # A skill that names medium runs in 1 GiB, 2 vCPUs and 5 GiB, as the conversation's does.
    medium = roles.workspace_size({"skill_name": "pdf", "size_class": "medium"})
    assert (medium.size_class.mem_mib, medium.size_class.vcpus, medium.volume_bytes) == (1024, 2, 5 << 30)
    assert medium.describe() == "1 GiB memory, 2 vCPUs, 5 GiB disk"
    assert roles.workspace_class_size("small").describe() == "512 MiB memory, 1 vCPU, 2 GiB disk"
