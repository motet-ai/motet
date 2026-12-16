"""
Motet - Tenant Circuit Breaker Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-19

Description:
    The per-tenant dispatch breaker in ``motet.core.workers.command_executor``:
    it opens after the failure threshold, lets exactly one probe through once
    the recovery timeout has passed (the others wait for that probe's
    report), closes on the probe's success, reopens on its failure, and frees
    the probe slot when a probe never reports. Also: only a transport fault
    counts as a breaker failure (``_is_transport_error``); a programming
    error in the dispatch path does not.

Dependencies:
    - pytest: monkeypatch for the clock

Usage:
    pytest tests/unit/workers/test_tenant_circuit_breakers.py -q

Notes:
    - The clock is ``command_executor.time.time``, patched so no test sleeps.
"""

from __future__ import annotations

import pytest

from motet.core.workers import command_executor as ce


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(ce.time, "time", lambda: now["t"])
    return now


def test_half_open_admits_one_probe_and_refuses_the_rest(clock) -> None:
    breakers = ce.TenantCircuitBreakers(failure_threshold=2, recovery_timeout=30.0)
    breakers.record_failure("acme")
    breakers.record_failure("acme")
    assert breakers.allow("acme") is False  # open
    clock["t"] += 31
    assert breakers.allow("acme") is True  # the probe
    assert breakers.allow("acme") is False  # waits for the probe's report
    assert breakers.allow("acme") is False
    assert breakers.allow("other") is True  # another tenant is untouched


def test_the_probe_closes_or_reopens_the_breaker(clock) -> None:
    breakers = ce.TenantCircuitBreakers(failure_threshold=1, recovery_timeout=30.0)
    breakers.record_failure("acme")
    clock["t"] += 31
    assert breakers.allow("acme") is True
    breakers.record_success("acme")
    assert breakers.allow("acme") is True and breakers.allow("acme") is True  # closed again

    breakers.record_failure("acme")
    clock["t"] += 31
    assert breakers.allow("acme") is True
    breakers.record_failure("acme")  # the probe failed: open for another timeout
    assert breakers.allow("acme") is False
    clock["t"] += 31
    assert breakers.allow("acme") is True


def test_a_probe_that_never_reports_frees_the_slot_after_the_timeout(clock) -> None:
    breakers = ce.TenantCircuitBreakers(failure_threshold=1, recovery_timeout=30.0)
    breakers.record_failure("acme")
    clock["t"] += 31
    assert breakers.allow("acme") is True
    assert breakers.allow("acme") is False
    clock["t"] += 31
    assert breakers.allow("acme") is True  # a new probe
    assert breakers.allow("acme") is False


def test_only_transport_faults_count_as_breaker_failures() -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    assert ce._is_transport_error(RedisConnectionError("gone")) is True
    assert ce._is_transport_error(TimeoutError()) is True
    assert ce._is_transport_error(ConnectionRefusedError()) is True
    assert ce._is_transport_error(TypeError("'NoneType' object is not subscriptable")) is False
    assert ce._is_transport_error(KeyError("worker_id")) is False
