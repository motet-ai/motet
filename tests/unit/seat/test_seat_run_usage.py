"""
Motet - Seat run usage at quiesce tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    A seat's quiesce marker ends with what its run used: ``peak_mib`` (the
    bundle process cgroup's ``memory.peak``, else the largest process's
    ``VmHWM``) and ``oom_kills`` (the bundle cgroup's ``oom_kill``, else the
    guest's, less the count at the last quiesce, which the guest keeps in
    memory so a restored version starts from its own count).

Dependencies:
    - pytest: tmp_path and monkeypatch stand in for /sys and /proc
    - motet.core.seat.entry: ``_seat_usage_summary`` and ``_quiesce_summary``

Usage:
    pytest tests/unit/seat/test_seat_run_usage.py -q

Notes:
    - The host reads ``peak_mib`` with the memory fields and ``oom_kills``
      on its own (``hosting/firecracker`` tests cover the parse).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from motet.core.seat import entry


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cgroup = tmp_path / "motet-bundle"
    monkeypatch.setattr(entry, "BUNDLE_CGROUP", str(cgroup))
    monkeypatch.setattr(entry, "OOM_BASELINE_PATH", str(tmp_path / "run" / "oom_kills_at_quiesce"))
    monkeypatch.setattr(entry, "VMSTAT_PATH", str(tmp_path / "vmstat"))
    monkeypatch.setattr(entry, "_log", lambda line: None)
    return tmp_path


def test_a_bundle_seat_reports_its_cgroups_peak_and_this_runs_kills(paths: Path) -> None:
    cgroup = paths / "motet-bundle"
    cgroup.mkdir()
    (cgroup / "memory.peak").write_text(str(600 * (1 << 20)) + "\n")
    (cgroup / "memory.events").write_text("low 0\nhigh 0\nmax 4\noom 2\noom_kill 2\n")
    assert entry._seat_usage_summary() == "peak_mib=600 oom_kills=2"
    # The next run counts only its own kills.
    (cgroup / "memory.events").write_text("low 0\nhigh 0\nmax 4\noom 3\noom_kill 3\n")
    assert entry._seat_usage_summary() == "peak_mib=600 oom_kills=1"


def test_another_seat_reports_its_largest_process_and_the_guests_kills(
    paths: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(entry, "_largest_process_peak_kib", lambda: 300 * 1024)
    (paths / "vmstat").write_text("pgfault 10\noom_kill 0\n")
    assert entry._seat_usage_summary() == "peak_mib=300 oom_kills=0"


def test_nothing_readable_leaves_the_usage_out(paths: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entry, "_largest_process_peak_kib", lambda: 0)
    assert entry._seat_usage_summary() == ""


def test_the_quiesce_summary_carries_the_memory_and_the_usage(paths: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entry, "_guest_mem_summary", lambda: "memtotal_mib=1990")
    monkeypatch.setattr(entry, "_seat_usage_summary", lambda: "peak_mib=640 oom_kills=0")
    assert entry._quiesce_summary() == "memtotal_mib=1990 peak_mib=640 oom_kills=0"
