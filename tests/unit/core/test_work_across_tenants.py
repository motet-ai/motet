"""
Motet - work across tenants goes one tenant at a time (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    ``for_each_tenant`` names the tenants in the index (the platform's
    first when asked) and ``scan_each_tenant`` scans each one's keys in
    turn, so no SCAN spans planes. A static check holds the runtime to it:
    no SCAN in ``motet/`` takes a pattern that starts with a wildcard,
    which would walk every tenant's keys at once.

Dependencies:
    - motet.core.tenancy.tenant_projection: for_each_tenant, scan_each_tenant
    - tests.fixtures.plane_guard: records which planes each scan reached

Usage:
    pytest tests/unit/core/test_work_across_tenants.py -q
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from motet.core.tenancy.tenant_projection import TENANT_INDEX_KEY, for_each_tenant, scan_each_tenant
from tests.fixtures.memory_redis import MemoryRedis
from tests.fixtures.plane_guard import PlaneGuard

pytestmark = pytest.mark.unit

MOTET = Path(__file__).resolve().parents[3] / "motet"
# ``match=`` or ``pattern =`` given a literal (or f-string) that starts with ``*``.
_WILDCARD_FIRST = re.compile(r"""(?:match=|scan_keys\(|pattern\s*=\s*)f?["']\*""")


def test_the_tenants_are_the_index_and_the_platform_when_asked() -> None:
    redis = MemoryRedis()
    redis.sadd(TENANT_INDEX_KEY, "globex", "acme", "platform")
    assert for_each_tenant(redis) == ["acme", "globex"]
    assert for_each_tenant(redis, platform=True) == ["platform", "acme", "globex"]


def test_a_scan_across_tenants_reads_one_tenant_at_a_time() -> None:
    store = MemoryRedis()
    store.sadd(TENANT_INDEX_KEY, "acme", "globex")
    store.set("acme:mem:m1", "1")
    store.set("globex:mem:m2", "1")
    store.set("platform:mem:m3", "1")
    guard = PlaneGuard(store)

    found = sorted(str(k) for k in scan_each_tenant(guard, "mem:*"))

    assert found == ["acme:mem:m1", "globex:mem:m2"]
    assert guard.violations == []


def test_no_scan_in_the_runtime_starts_with_a_wildcard() -> None:
    offenders = []
    for path in sorted(MOTET.rglob("*.py")):
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            if _WILDCARD_FIRST.search(line):
                offenders.append(f"{path.relative_to(MOTET.parent)}:{number}: {line.strip()}")
    assert not offenders, "scans over every tenant's keys:\n" + "\n".join(offenders)
