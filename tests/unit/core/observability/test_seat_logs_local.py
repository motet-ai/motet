"""
Motet - Local seat log store tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    A local stack's Docker seats keep the tenant channel in per-seat
    files. ``LocalSeatLogStore`` lists them under the bucket layout's keys
    by tenant, day and seat, labels every line from the backend's
    ``meta.json`` (a line naming another tenant or the host is relabelled),
    refuses keys outside the store, and has no operator channel. Through
    ``seat_logs`` the window read, the live tail, retention and a deleted
    tenant's purge work on it with ``MOTET_SEAT_LOGS_DIR`` and no S3
    prefix. The Docker backend mounts each tenant and bundle seat's own
    inbox and points its emitter there; a workspace container gets none
    (its calling worker writes its lines). A sealed content line keeps its
    ``sealed`` field through the store.

Dependencies:
    - motet.core.observability.seat_logs, seat_logs_local
    - motet.core.distributed.seats.backends_docker._seat_log_args

Usage:
    pytest tests/unit/core/observability/test_seat_logs_local.py -q

Notes:
    - Seat runs from the usage record are left out (``include_runs=False``).
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet.core.observability import seat_logs
from motet.core.observability.seat_logs_local import LocalSeatLogStore

T0 = datetime(2026, 10, 7, 12, 0, tzinfo=timezone.utc).timestamp()
DAY = "2026-10-07"


def _write(store: LocalSeatLogStore, seat: str, lines: List[Dict[str, Any]], day: str = DAY) -> Path:
    path = store.inbox(seat) / f"tenant-log-{day}.jsonl"
    with open(path, "a") as handle:
        for line in lines:
            handle.write((json.dumps(line) if isinstance(line, dict) else line) + "\n")
    return path


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalSeatLogStore:
    for name in ("MOTET_SEAT_LOGS_S3", "MOTET_FC_RUNTIME_S3"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MOTET_SEAT_LOGS_DIR", str(tmp_path / "seat-logs"))
    store = LocalSeatLogStore(tmp_path / "seat-logs")
    store.prepare_seat("bundle_1", tenant_id="Acme", role="bundle")
    store.prepare_seat("core_w_1", tenant_id="acme", role="manager")
    store.prepare_seat("core_g_1", tenant_id="globex", role="worker")
    _write(store, "bundle_1", [
        {"t": T0 + 10, "w": T0 + 10.5, "source": "bundle", "stream": "stderr", "line": "Traceback", "command_id": "cmd-1"},
        {"t": T0 + 30, "source": "host", "line": "a seat may not speak as the host", "tenant": "globex"},
        "not json", {"source": "bundle"},
    ])
    _write(store, "core_w_1", [{"t": T0 + 20, "source": "mcp", "stream": "stderr", "line": "mcp says hi"}])
    _write(store, "core_g_1", [{"t": T0 + 15, "source": "bundle", "line": "globex only"}])
    _write(store, "bundle_1", [{"t": T0 - 86400 * 20, "source": "bundle", "line": "long ago"}], day="2026-09-17")
    return store


def test_the_store_lists_by_tenant_day_and_seat_and_labels_each_line_itself(store: LocalSeatLogStore) -> None:
    assert seat_logs.seat_logs_location() == (str(store.root), "local")
    keys = store.list_keys(f"local/tenant/acme/{DAY}/")
    assert keys == [f"local/tenant/acme/{DAY}/bundle_1/tenant-log.jsonl", f"local/tenant/acme/{DAY}/core_w_1/tenant-log.jsonl"]
    assert store.list_keys("local/tenant/acme/2026-10-07/core_w_1/") == keys[1:]
    assert store.list_keys("local/operator/acme/") == [] and store.list_keys("elsewhere/tenant/acme/") == []
    lines = [json.loads(text) for text in store.get(keys[0]).decode().splitlines()]
    assert lines[0] == {"t": T0 + 10, "tenant": "acme", "seat": "bundle_1", "role": "bundle", "host": "local",
                        "source": "bundle", "stream": "stderr", "line": "Traceback", "rt": T0 + 10.5, "command_id": "cmd-1"}
    assert (lines[1]["tenant"], lines[1]["source"]) == ("acme", "runtime") and len(lines) == 2
    for bad in (f"local/tenant/globex/{DAY}/bundle_1/tenant-log.jsonl", f"local/tenant/acme/{DAY}/../tenant-log.jsonl"):
        with pytest.raises(FileNotFoundError):
            store.get(bad)


def test_reads_live_retention_and_purge_run_on_the_local_store(store: LocalSeatLogStore) -> None:
    page = seat_logs.read_seat_logs("acme", since=T0, until=T0 + 60, include_runs=False)
    assert [(line["seat"], line["line"]) for line in page["lines"]] == [
        ("bundle_1", "Traceback"), ("core_w_1", "mcp says hi"), ("bundle_1", "a seat may not speak as the host")]
    mine = seat_logs.read_seat_logs("acme", since=T0, until=T0 + 60, command_ids={"cmd-1"}, include_runs=False)
    assert [line["line"] for line in mine["lines"]] == ["Traceback"]
    assert seat_logs.read_seat_logs("acme", since=T0, until=T0 + 60, channel="operator")["lines"] == []

    now = time.time()
    path = _write(store, "core_w_1", [{"t": now - 1, "w": now - 0.5, "source": "mcp", "line": "just now"}],
                  day=time.strftime("%Y-%m-%d", time.gmtime(now)))
    live = seat_logs.live_seat_logs("acme", after=now - 5)
    assert [line["line"] for line in live["lines"]] == ["just now"] and live["last_t"] == now - 0.5
    assert seat_logs.live_seat_logs("acme", after=live["last_t"])["lines"] == []
    assert seat_logs.live_seat_logs("globex", after=now - 5)["lines"] == []

    report = seat_logs.apply_retention({"acme": 14}, now=T0)
    assert report["deleted"] == {"tenant/acme/2026-09-17": 1}
    assert not (store.inbox("bundle_1") / "tenant-log-2026-09-17.jsonl").exists()
    acme_files = len(store.list_keys("local/tenant/acme/"))
    assert seat_logs.delete_tenant_seat_logs("acme") == acme_files and acme_files >= 2
    assert not path.exists() and store.list_keys("local/tenant/globex/")


def test_the_docker_backend_mounts_each_seat_its_own_inbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.distributed.seats import backends_docker
    from motet.core.observability import seat_logs_local

    root = tmp_path / "app" / ".motet" / "seat-logs"
    monkeypatch.setenv("MOTET_SEAT_LOGS_DIR", "/app/.motet/seat-logs")
    real = seat_logs_local.LocalSeatLogStore
    monkeypatch.setattr(seat_logs_local, "LocalSeatLogStore", lambda _root: real(root))
    args = backends_docker._seat_log_args(["/home/dev/imf:/app", "/var/run/docker.sock:/var/run/docker.sock"],
                                          "bundle_1", "acme", "bundle")
    assert args == ["-v", "/home/dev/imf/.motet/seat-logs/seats/bundle_1/inbox:/run/motet/seat-log",
                    "-e", "MOTET_TENANT_LOG_DIR=/run/motet/seat-log"]
    assert json.loads((root / "seats" / "bundle_1" / "meta.json").read_text())["tenant"] == "acme"
    assert oct(os.stat(root / "seats" / "bundle_1" / "inbox").st_mode & 0o777) == "0o777"
    assert backends_docker._seat_log_args(["/srv:/srv"], "bundle_2", "acme", "bundle") == []  # no checkout at /app
    monkeypatch.delenv("MOTET_SEAT_LOGS_DIR")
    assert backends_docker._seat_log_args(["/home/dev/imf:/app"], "bundle_3", "acme", "bundle") == []
    names = [backends_docker._container_file_name(p) for p in backends_docker._workspace_link_files()]
    assert "_seat_tenant_log.py" not in names  # a workspace container holds no key: its caller writes its lines


def test_a_sealed_content_line_keeps_its_sealed_field_and_opens_for_a_reader(store: LocalSeatLogStore,
                                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.observability.log_content import UNREADABLE_LINE, open_lines
    from motet.core.seat import log_seal
    from motet.core.seat.log_seal import LineSealer

    sealer = LineSealer("acme", b"d" * 32, {"k": "wrapped-1", "i": "iv"})
    entry = sealer.seal_entry({"t": T0 + 40, "source": "bundle", "stream": "stdout", "line": "ada's order 4411",
                               "command_id": "cmd-1"})
    _write(store, "bundle_1", [entry])
    keys = store.list_keys(f"local/tenant/acme/{DAY}/bundle_1/")
    (line,) = [json.loads(t) for t in store.get(keys[0]).decode().splitlines() if "sealed" in t]
    assert line["line"] == "" and "4411" not in json.dumps(line)

    monkeypatch.setattr(log_seal.KeyCache, "dek", lambda self, tenant_id, sealed: b"d" * 32)
    (opened,) = open_lines([line], tenant_id="acme")
    assert opened["line"] == "ada's order 4411" and "sealed" not in opened
    moved = {**line, "command_id": "cmd-2"}  # bound to its command: moved, it does not open
    assert open_lines([moved], tenant_id="acme")[0]["line"] == UNREADABLE_LINE
    assert open_lines([line], tenant_id="globex")[0]["line"] == UNREADABLE_LINE
