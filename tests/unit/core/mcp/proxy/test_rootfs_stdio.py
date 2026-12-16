"""
Motet - MCP Rootfs Stdio Backend Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    An MCP server seat runs its server from an exported image tree (its mcp
    bundle version's disk) inside bubblewrap. Pins the child environment
    merge with Docker parity (image ENV over
    the seat's environment, catalog env over image ENV, HOME and
    UV_USE_IO_URING defaults), the bwrap argv (read-only root, tmpfs /tmp and
    /root, resolv.conf bind when present, PID namespace, catalog working_dir
    bound at /work), config.json error handling, the spawn with merged env
    and stdin PIPE or DEVNULL, and the refusal when bwrap is absent.

Dependencies:
    - motet.core.mcp.proxy.rootfs_stdio: load_image_config, rootfs_child_env,
      build_rootfs_argv, start_mcp_stdio_rootfs
    - tmp_path exports written by _export; asyncio.create_subprocess_exec and
      shutil.which are monkeypatched so nothing is executed

Usage:
    pytest tests/unit/core/mcp/proxy/test_rootfs_stdio.py -q

Notes:
    - --unshare-net is never passed: an HTTP server's loopback port must stay
      reachable from the seat's own link.
    - The seat's PATH must not leak into the child; the image PATH wins.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from motet.core.mcp.proxy import rootfs_stdio as rootfs


def _export(root: Path, service_id: str, **config) -> Path:
    service_dir = root / service_id
    (service_dir / "rootfs" / "usr" / "bin").mkdir(parents=True)
    base = {"image": f"registry/{service_id}:tag", "env": [], "working_dir": "", "entrypoint": [], "cmd": [], "user": ""}
    base.update(config)
    (service_dir / "config.json").write_text(json.dumps(base), encoding="utf-8")
    return service_dir


def test_child_env_matches_docker_backend_merge(tmp_path: Path):
    service_dir = _export(
        tmp_path,
        "google_workspace",
        env=["PATH=/app/.venv/bin:/usr/local/bin:/usr/bin", "PYTHONUNBUFFERED=1", "LANG=C.UTF-8"],
        working_dir="/app",
    )
    config = rootfs.load_image_config(str(service_dir))
    proxy_env = {
        "PATH": "/opt/motet/runtime/bin:/usr/bin",  # manager's PATH must not leak in
        "MOTET_REDIS_URL": "redis://x",
        "GOOGLE_BEARER_TOKEN": "tok",
        "PYTHONUNBUFFERED": "0",  # image ENV wins over the host value
    }
    env = rootfs.rootfs_child_env(proxy_env, config, {"GOOGLE_BEARER_TOKEN": "tok2"})
    assert env["PATH"] == "/app/.venv/bin:/usr/local/bin:/usr/bin"
    assert env["MOTET_REDIS_URL"] == "redis://x"
    assert env["PYTHONUNBUFFERED"] == "1"
    assert env["LANG"] == "C.UTF-8"
    assert env["GOOGLE_BEARER_TOKEN"] == "tok2"  # catalog env beats image ENV
    assert env["HOME"] == "/root"
    assert env["UV_USE_IO_URING"] == "0"  # libuv io_uring off unless the caller opts in
    assert rootfs.rootfs_child_env({"UV_USE_IO_URING": "1"}, config)["UV_USE_IO_URING"] == "1"


def test_build_argv_binds_root_readonly_with_tmpfs_and_pid_namespace(tmp_path: Path):
    service_dir = _export(tmp_path, "github", working_dir="/server")
    config = rootfs.load_image_config(str(service_dir))
    resolv = tmp_path / "resolv.conf"
    resolv.write_text("nameserver 1.1.1.1\n")
    argv = rootfs.build_rootfs_argv(
        str(service_dir), config, ["/server/github-mcp-server", "stdio"], bwrap="/usr/bin/bwrap", resolv_conf=str(resolv)
    )
    assert argv == [
        "/usr/bin/bwrap",
        "--ro-bind", str(service_dir / "rootfs"), "/",
        "--tmpfs", "/tmp",
        "--tmpfs", "/root",
        "--dev", "/dev",
        "--proc", "/proc",
        "--ro-bind", str(resolv), "/etc/resolv.conf",
        "--unshare-pid",
        "--die-with-parent",
        "--chdir", "/server",
        "--",
        "/server/github-mcp-server", "stdio",
    ]


def test_the_seats_own_root_is_bound_read_only_for_a_remote_servers_bridge(tmp_path: Path):
    argv = rootfs.build_rootfs_argv("", {}, ["python", "-m", "motet.core.mcp.remote_bridge"], bwrap="/usr/bin/bwrap",
                                    resolv_conf=str(tmp_path / "absent"), root="/")
    assert argv[:4] == ["/usr/bin/bwrap", "--ro-bind", "/", "/"]
    assert argv[-6:] == ["--chdir", "/", "--", "python", "-m", "motet.core.mcp.remote_bridge"]
    assert "--unshare-pid" in argv and "--bind" not in argv


def test_build_argv_defaults_and_catalog_working_dir(tmp_path: Path):
    service_dir = _export(tmp_path, "weather")
    config = rootfs.load_image_config(str(service_dir))
    argv = rootfs.build_rootfs_argv(str(service_dir), config, ["mcp-weather"], resolv_conf=str(tmp_path / "absent"))
    assert argv[0] == "bwrap"
    assert "--ro-bind" in argv and argv.count("--ro-bind") == 1  # no resolv.conf bind when absent
    assert argv[argv.index("--chdir") + 1] == "/"  # image without WorkingDir
    # A catalog working_dir is bound at /work like the Docker backend and becomes the cwd.
    wd = tmp_path / "wd"
    wd.mkdir()
    argv = rootfs.build_rootfs_argv(str(service_dir), config, ["mcp-weather"], working_dir=str(wd), unshare_pid=False)
    assert argv[argv.index("--bind") + 1 : argv.index("--bind") + 3] == [str(wd), "/work"]
    assert argv[argv.index("--chdir") + 1] == "/work"
    assert "--unshare-pid" not in argv


def test_load_image_config_errors(tmp_path: Path):
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "config.json").write_text("[]")
    with pytest.raises(RuntimeError, match="not a mapping"):
        rootfs.load_image_config(str(tmp_path / "bad"))
    with pytest.raises(RuntimeError, match="unreadable"):
        rootfs.load_image_config(str(tmp_path / "missing"))


def test_start_spawns_bwrap_with_merged_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    service_dir = _export(tmp_path, "playwright", env=["PLAYWRIGHT_BROWSERS_PATH=/ms-playwright"])
    calls = {}

    class FakeProc:
        pid = 4242
        returncode = None

    async def fake_exec(*argv, **kwargs):
        calls["argv"] = list(argv)
        calls["kwargs"] = kwargs
        return FakeProc()

    monkeypatch.setattr(rootfs.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(rootfs.shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)
    proc = asyncio.run(
        rootfs.start_mcp_stdio_rootfs(
            service_dir=str(service_dir),
            command="xvfb-run",
            args=["--auto-servernum", "--", "/usr/local/bin/start-playwright-mcp.sh"],
            env={"PATH": "/host/bin", "PLAYWRIGHT_HEADLESS": "true"},
            working_dir=None,
            server_id="playwright",
            service_env={"PLAYWRIGHT_BROWSERS_PATH": "/ms-playwright"},
            limit=1024,
        )
    )
    assert proc.pid == 4242
    argv = calls["argv"]
    assert argv[0] == "/usr/bin/bwrap"
    assert argv[-4:] == ["xvfb-run", "--auto-servernum", "--", "/usr/local/bin/start-playwright-mcp.sh"]
    env = calls["kwargs"]["env"]
    assert env["PLAYWRIGHT_BROWSERS_PATH"] == "/ms-playwright"
    assert env["PLAYWRIGHT_HEADLESS"] == "true"
    assert "PATH" not in env or env["PATH"] != "/host/bin"
    assert calls["kwargs"]["limit"] == 1024
    assert calls["kwargs"]["stdin"] == asyncio.subprocess.PIPE


def test_start_requires_bwrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    service_dir = _export(tmp_path, "weather")
    monkeypatch.setattr(rootfs.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="bubblewrap"):
        asyncio.run(
            rootfs.start_mcp_stdio_rootfs(
                service_dir=str(service_dir), command="mcp-weather", args=[], env={}, working_dir=None, server_id="weather"
            )
        )


def test_start_without_stdin_for_http_servers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    service_dir = _export(tmp_path, "everything_http_test")
    calls = {}

    class FakeProc:
        pid = 7
        returncode = None

    async def fake_exec(*argv, **kwargs):
        calls["argv"] = list(argv)
        calls["kwargs"] = kwargs
        return FakeProc()

    monkeypatch.setattr(rootfs.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(rootfs.shutil, "which", lambda name: "/usr/bin/bwrap")
    asyncio.run(
        rootfs.start_mcp_stdio_rootfs(
            service_dir=str(service_dir), command="mcp-server-everything", args=["streamableHttp"],
            env={"PORT": "3301"}, working_dir=None, server_id="everything_http_test", stdin=False,
        )
    )
    assert calls["kwargs"]["stdin"] == asyncio.subprocess.DEVNULL
    assert calls["argv"][-2:] == ["mcp-server-everything", "streamableHttp"]
    assert "--unshare-net" not in calls["argv"]  # loopback port must stay reachable
    assert calls["kwargs"]["env"]["PORT"] == "3301"


@pytest.mark.parametrize("config,expected", [
    ({}, (rootfs.IN_ROOT_UID, rootfs.IN_ROOT_GID, "/tmp")),
    ({"user": "root"}, (rootfs.IN_ROOT_UID, rootfs.IN_ROOT_GID, "/tmp")),
    ({"user": "0"}, (rootfs.IN_ROOT_UID, rootfs.IN_ROOT_GID, "/tmp")),
    ({"user": "1000:1001"}, (1000, 1001, None)),
    ({"user": "no-such-user-here"}, (rootfs.IN_ROOT_UID, rootfs.IN_ROOT_GID, "/tmp")),
])
def test_an_in_root_child_runs_as_the_images_non_root_user_else_its_own(config, expected) -> None:
    uid, gid, home = rootfs.child_identity(config)
    assert (uid, gid) == expected[:2]
    if expected[2] is not None:
        assert home == expected[2]


@pytest.mark.asyncio
async def test_an_in_root_spawn_refuses_without_root(monkeypatch) -> None:
    """The child drops to its own uid, so a seat runtime that is not root cannot start it."""
    monkeypatch.setattr(rootfs.os, "geteuid", lambda: 1000)
    with pytest.raises(RuntimeError, match="must run as root"):
        await rootfs.start_mcp_stdio_in_root(command="cat", args=[], env={}, working_dir=None, server_id="s", config={})


@pytest.mark.asyncio
async def test_an_in_root_spawn_starts_the_child_as_its_uid_in_the_images_directory(monkeypatch, tmp_path) -> None:
    seen: dict = {}

    async def _exec(*argv, **kwargs):
        seen.update(argv=list(argv), **kwargs)
        return type("P", (), {"pid": 7})()

    monkeypatch.setattr(rootfs.os, "geteuid", lambda: 0)
    monkeypatch.setattr(rootfs.asyncio, "create_subprocess_exec", _exec)
    config = {"user": "1000:1000", "working_dir": str(tmp_path), "env": ["NODE_ENV=production"]}
    proc = await rootfs.start_mcp_stdio_in_root(command="node", args=["server.js"], env={"API_KEY": "k"},
                                                 working_dir=None, server_id="weather", config=config)
    assert proc.pid == 7 and seen["argv"] == ["node", "server.js"]
    assert (seen["user"], seen["group"], seen["extra_groups"]) == (1000, 1000, [])
    assert seen["cwd"] == str(tmp_path) and seen["start_new_session"] is True
    assert seen["env"]["NODE_ENV"] == "production" and seen["env"]["API_KEY"] == "k"
    assert "MOTET_SEAT_WAKE" not in seen["env"]


@pytest.mark.asyncio
async def test_an_in_root_child_whose_home_cannot_be_written_gets_tmp(monkeypatch, tmp_path) -> None:
    """A Docker MCP server seat's root is read-only: only its /tmp tmpfs takes the server's caches."""
    seen: dict = {}

    async def _exec(*argv, **kwargs):
        seen.update(**kwargs)
        return type("P", (), {"pid": 8})()

    monkeypatch.setattr(rootfs.os, "geteuid", lambda: 0)
    monkeypatch.setattr(rootfs.asyncio, "create_subprocess_exec", _exec)
    monkeypatch.setattr(rootfs, "child_identity", lambda config: (1000, 1000, "/home/node"))
    monkeypatch.setattr(rootfs.os, "access", lambda path, mode: path != "/home/node")
    await rootfs.start_mcp_stdio_in_root(command="node", args=[], env={}, working_dir=None, server_id="s", config={})
    assert seen["env"]["HOME"] == "/tmp"
    monkeypatch.setattr(rootfs.os, "access", lambda path, mode: True)
    await rootfs.start_mcp_stdio_in_root(command="node", args=[], env={}, working_dir=None, server_id="s", config={})
    assert seen["env"]["HOME"] == "/home/node"
