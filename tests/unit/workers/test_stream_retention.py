"""
Motet - Command Stream Retention Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Taskiq command streams keep only a recent window once the audit record
    is the history: every ``worker.*`` stream and ``command_processing`` is
    trimmed by age (XTRIM MINID, approximate) to the retention window,
    which never drops below an hour. Nothing is trimmed on a worker that
    does not ingest the audit record.

Dependencies:
    - motet.core.workers.stream_retention: trim_command_streams

Usage:
    pytest tests/unit/workers/test_stream_retention.py -q

Notes:
    - Redis is a recording fake; the Docker integration test trims real
      Valkey streams.
"""

from __future__ import annotations

import fnmatch
from typing import Dict, List

import pytest

from motet.core.workers import stream_retention as sr


class _Redis:
    def __init__(self, streams: List[str], shared: bool = True) -> None:
        self.streams = streams
        self.shared = shared
        self.trims: Dict[str, tuple] = {}
        self.backlog: Dict[str, int] = {}

    def scan_iter(self, match: str, _type: str, count: int) -> List[bytes]:
        # The platform's unprefixed streams, or one tenant's: never a pattern over every tenant.
        assert not match.startswith("*") and match.endswith("worker.*") and _type == "stream"
        return [s.encode() for s in self.streams if fnmatch.fnmatchcase(s, match)]

    def smembers(self, key: str) -> set:
        return {s.split(":", 1)[0] for s in self.streams if ":" in s} if key == "motet:tenant:index" else set()

    def exists(self, key: str) -> int:
        return int(self.shared)

    def xtrim(self, key: str, minid: str, approximate: bool) -> int:
        self.trims[key] = (minid, approximate)
        backlog = self.backlog.get(key, 3)
        batch = min(backlog, 10_000)
        self.backlog[key] = backlog - batch
        return batch


def test_every_command_stream_is_trimmed_to_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_COMMAND_STREAM_RETENTION_SECONDS", "7200")
    fake = _Redis(["worker.core_a", "acme:worker.core_b"])
    report = sr.trim_command_streams(redis=fake, now=10_000.0, require_audit=False)
    assert set(fake.trims) == {"worker.core_a", "acme:worker.core_b", "command_processing"}
    assert fake.trims["worker.core_a"] == (f"{(10_000 - 7200) * 1000}-0", True)
    assert report["total"] == 9 and report["retention_seconds"] == 7200


def test_the_window_never_drops_below_an_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_COMMAND_STREAM_RETENTION_SECONDS", "60")
    assert sr.retention_seconds() == 3600
    monkeypatch.setenv("MOTET_COMMAND_STREAM_RETENTION_SECONDS", "not-a-number")
    assert sr.retention_seconds() == 86400


def test_nothing_is_trimmed_where_the_audit_record_is_not_ingested(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.audit.ingest.audit_database_url", lambda: "")
    fake = _Redis(["worker.core_a"])
    assert sr.trim_command_streams(redis=fake)["status"] == "skipped" and fake.trims == {}


def test_a_stream_far_behind_is_caught_up_in_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Redis(["worker.core_a"])
    fake.backlog["command_processing"] = 605_000
    report = sr.trim_command_streams(redis=fake, now=10_000_000.0, require_audit=False)
    assert report["removed"]["command_processing"] == 605_000


def test_a_tenant_that_falls_asleep_is_passed_over_and_the_rest_are_trimmed(monkeypatch: pytest.MonkeyPatch) -> None:
    import redis as redis_lib

    class _Sleepy(_Redis):
        def xtrim(self, key: str, minid: str, approximate: bool) -> int:
            if key.startswith("acme:"):
                raise redis_lib.ResponseError("ASLEEP tenant 'acme's Valkey is asleep")
            return super().xtrim(key, minid, approximate)

    fake = _Sleepy(["acme:worker.core_b", "globex:worker.core_c"])
    report = sr.trim_command_streams(redis=fake, now=10_000_000.0, require_audit=False)
    assert report["status"] == "success" and set(report["removed"]) == {"globex:worker.core_c", "command_processing"}

    class _Down(_Redis):
        def xtrim(self, key: str, minid: str, approximate: bool) -> int:
            raise redis_lib.ConnectionError("down")

    with pytest.raises(redis_lib.ConnectionError):
        sr.trim_command_streams(redis=_Down(["acme:worker.core_b"]), now=10_000_000.0, require_audit=False)
