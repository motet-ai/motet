"""
Motet - A bundle secret delivered into one call: the wire and the files

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    ``motet_sdk.process.delivered`` reads a request's ``delivered`` rows
    and writes a call's files. The rows name a credential, ``env`` or
    ``file``, a variable the workspace does not set itself, and a value of
    bounded size, each name and variable once. A file is written ``0600``
    under a directory of the call's own in a directory in memory, and
    ``take_back`` zeroes and removes it; ``drop`` removes whatever is left.
    A directory that is not in memory is made one or refused.

Dependencies:
    - motet_sdk.process.delivered: the module under test

Usage:
    pytest tests/unit/sdk/test_process_delivered.py -q
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import List

import pytest

from motet_sdk.process.delivered import (
    DeliveredFiles, DeliveryRefused, MAX_DELIVERED, MAX_VALUE_BYTES, env_name_problem, memory_only, parse_delivered,
)

ENV = {"name": "db_password", "delivery": "env", "env": "PGPASSWORD", "value": "pg-secret-0123"}
FILE = {"name": "gcp_sa", "delivery": "file", "env": "GOOGLE_APPLICATION_CREDENTIALS", "value": "{\"k\": \"v\"}"}


def _files(tmp_path: Path, **kwargs) -> DeliveredFiles:
    return DeliveredFiles(str(tmp_path / "shm"), in_memory=lambda _p: True, **kwargs)


def test_the_rows_are_read_and_each_name_and_variable_is_once() -> None:
    assert parse_delivered(None) == []
    rows = parse_delivered([ENV, FILE])
    assert [(r.name, r.delivery, r.env) for r in rows] == [
        ("db_password", "env", "PGPASSWORD"), ("gcp_sa", "file", "GOOGLE_APPLICATION_CREDENTIALS")]
    for broken in ({**ENV, "delivery": "socket"}, {**ENV, "env": "PATH"}, {**ENV, "env": "https_proxy"},
                   {**ENV, "name": "Bad Name"}, {**ENV, "value": 7}, {**ENV, "extra": 1},
                   {**ENV, "value": "x" * (MAX_VALUE_BYTES + 1)}):
        with pytest.raises(DeliveryRefused):
            parse_delivered([broken])
    with pytest.raises(DeliveryRefused, match="its own name and its own variable"):
        parse_delivered([ENV, {**FILE, "env": "PGPASSWORD"}])
    with pytest.raises(DeliveryRefused, match="at most"):
        parse_delivered([{**ENV, "name": f"s{i}", "env": f"S{i}"} for i in range(MAX_DELIVERED + 1)])
    with pytest.raises(DeliveryRefused):
        parse_delivered({"name": "x"})


def test_a_variable_the_workspace_sets_or_that_runs_code_is_refused() -> None:
    assert env_name_problem("PGPASSWORD") == "" and env_name_problem("GOOGLE_APPLICATION_CREDENTIALS") == ""
    for name in ("PATH", "HOME", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS", "NODE_OPTIONS",
                 "PYTHONPATH", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "MOTET_UPSTREAM_DEEPL", "BASH_ENV"):
        assert "set by the workspace itself" in env_name_problem(name), name
    for name in ("lower", "1ABC", "A-B", "", None, "X" * 65):
        assert "not an environment variable name" in env_name_problem(name), name


def test_a_file_is_written_for_one_call_and_zeroed_and_removed_after(tmp_path: Path) -> None:
    files = _files(tmp_path)
    given = files.give(parse_delivered([ENV, FILE]))
    path = given.env["GOOGLE_APPLICATION_CREDENTIALS"]
    assert given.env["PGPASSWORD"] == ENV["value"] and given.binds == ()
    assert Path(path).read_text() == FILE["value"] and Path(path).parent == Path(given.directory)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and stat.S_IMODE(os.stat(given.directory).st_mode) == 0o700
    written: List[bytes] = []
    real_rmtree = __import__("shutil").rmtree

    def peek(directory, ignore_errors=False):  # what is on the file at the moment it is removed
        written.append(Path(path).read_bytes())
        real_rmtree(directory, ignore_errors=ignore_errors)

    import motet_sdk.process.delivered as module

    module.shutil.rmtree, saved = peek, module.shutil.rmtree
    try:
        files.take_back(given)
    finally:
        module.shutil.rmtree = saved
    assert written == [b"\0" * len(FILE["value"])]  # overwritten before the unlink
    assert not os.path.exists(given.directory) and files.given == []


def test_an_env_only_call_writes_nothing(tmp_path: Path) -> None:
    files = _files(tmp_path)
    given = files.give(parse_delivered([ENV]))
    assert given.directory == "" and not (tmp_path / "shm").exists()


def test_a_guest_binds_the_file_into_the_calls_view(tmp_path: Path) -> None:
    files = _files(tmp_path, bind_root="/run/motet/secrets/")
    given = files.give(parse_delivered([FILE]))
    ((source, seen),) = given.binds
    assert seen == "/run/motet/secrets/gcp_sa" == given.env["GOOGLE_APPLICATION_CREDENTIALS"]
    assert Path(source).read_text() == FILE["value"]
    files.take_back(given)
    assert not os.path.exists(source)


def test_drop_removes_every_calls_files_for_a_quiesce(tmp_path: Path) -> None:
    files = _files(tmp_path)
    first, second = files.give(parse_delivered([FILE])), files.give(parse_delivered([FILE]))
    assert first.directory != second.directory
    assert files.drop() == 2
    assert os.listdir(tmp_path / "shm") == [] and files.given == []
    files.take_back(first)  # the call's own take-back after a quiesce finds nothing to do


def test_a_directory_that_is_not_in_memory_is_made_one_or_refused(tmp_path: Path) -> None:
    mounted: List[str] = []
    state = {"memory": False}

    def make(path: str) -> bool:
        mounted.append(path)
        state["memory"] = True
        return True

    files = DeliveredFiles(str(tmp_path / "shm"), in_memory=lambda _p: state["memory"], make_memory=make)
    files.take_back(files.give(parse_delivered([FILE])))
    assert mounted == [str(tmp_path / "shm")]

    refusing = DeliveredFiles(str(tmp_path / "disk"), in_memory=lambda _p: False, make_memory=lambda _p: False)
    with pytest.raises(DeliveryRefused, match="no place in memory"):
        refusing.give(parse_delivered([FILE]))
    assert refusing.given == [] and os.listdir(tmp_path / "disk") == []
    # A variable needs no place: it is refused for nothing.
    assert refusing.give(parse_delivered([ENV])).env == {"PGPASSWORD": ENV["value"]}


def test_memory_only_reads_the_mount_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import motet_sdk.process.delivered as module

    table = tmp_path / "mountinfo"
    table.write_text(
        "22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
        "30 22 0:25 / /dev/shm rw,nosuid,nodev shared:4 - tmpfs tmpfs rw\n"
        "31 22 0:26 / /run rw,nosuid shared:5 - tmpfs tmpfs rw\n")
    real = module._mount_fs
    monkeypatch.setattr(module, "_mount_fs", lambda path: real(path, mounts=str(table)))
    monkeypatch.setattr(module.os.path, "realpath", lambda p: p)
    assert memory_only("/dev/shm/motet-delivered") and memory_only("/run/motet/delivered")
    assert not memory_only("/scratch/x") and not memory_only("/dev/shmother")
