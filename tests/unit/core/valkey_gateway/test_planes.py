"""
Motet - Valkey gateway: every key family has one plane (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Holds the key-family inventory to its planes: every family is the
    platform's or a tenant's; a tenant family's keys start with the tenant,
    and no platform family's first segment is an id a tenant may take, so a
    key cannot be read as the wrong plane. ``plane_of`` places every family's
    sample key on its family's plane, places the keys the runtime's key
    helpers build, refuses a key no family covers, and every lock says its
    plane. Every ``product_key(...)`` written out in the runtime's code has a
    family. Search indexes and channels follow the same rule.

Dependencies:
    - motet.core.valkey_gateway.planes / inventory: the classifier and the families
    - motet.core.distributed.tenant_keys: the key helpers whose keys it places

Usage:
    pytest tests/unit/core/valkey_gateway/test_planes.py -q
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Iterator, Tuple

import pytest

from motet.core.distributed import tenant_keys as tk
from motet.core.valkey_gateway.inventory import FAMILIES, instantiate
from motet.core.valkey_gateway.planes import (
    PLATFORM,
    TENANT,
    Plane,
    UnclassifiedKey,
    plane_of,
    plane_of_channel,
    plane_of_index,
    tenant_segment,
)

pytestmark = pytest.mark.unit

OWN = {"tenant": "acme", "seat": "core_acme0001"}
ACME = Plane(TENANT, "acme")
PLATFORM_PLANE = Plane(PLATFORM)


@pytest.mark.parametrize("family", FAMILIES, ids=[f.key for f in FAMILIES])
def test_every_family_sample_key_is_on_its_familys_plane(family) -> None:
    key = instantiate(family.key, **OWN)
    assert plane_of(key) == (ACME if family.plane == TENANT else PLATFORM_PLANE), key


@pytest.mark.parametrize("family", [f for f in FAMILIES if f.plane == PLATFORM], ids=lambda f: f.key)
def test_no_platform_family_starts_with_an_id_a_tenant_may_take(family) -> None:
    first, sep, _ = instantiate(family.key, **OWN).partition(":")
    assert not sep or not tenant_segment(first), f"{family.key}: a tenant named {first!r} would collide"


def test_every_lock_says_its_plane() -> None:
    assert [f.key for f in FAMILIES if f.key.startswith("lock:")] == ["lock:platform:*"]
    assert plane_of(tk.scoped_lock_key("acme", "workflow_resume:r1")) == ACME
    assert plane_of(tk.scoped_lock_key(None, "roster:publish")) == PLATFORM_PLANE
    assert plane_of(tk.scoped_lock_key("platform", "schedule:s1")) == PLATFORM_PLANE


@pytest.mark.parametrize("key,plane", [
    (tk.task_wake_key("acme", "w1", "cancel"), ACME),
    (tk.task_result_done_key("acme", "w1"), ACME),
    (tk.task_wake_key("platform", "w1", "result"), PLATFORM_PLANE),
    (tk.tasks_live_index_key("acme", "u1"), ACME),
    (tk.task_response_stream("acme", "t1"), ACME),
    (tk.tenant_or_platform_key(None, "routing:analysis_decisions:2026-11-03"), PLATFORM_PLANE),
    (tk.tenant_or_platform_key("acme", "tool_shortlist:default:c1"), ACME),
    (tk.worker_stream_name("acme", "core_acme0001"), ACME),
    (tk.worker_stream_name("", "core_blank01"), PLATFORM_PLANE),
    (tk.seat_key("acme", "worker:registration:core_acme0001"), ACME),
    (tk.seat_key("", "worker:registration:core_blank01"), PLATFORM_PLANE),
    ("worker.platform:wake", PLATFORM_PLANE),
    ("lock:platform:seats:ensure:acme", PLATFORM_PLANE),
    ("platform:cmd:meta:c1", PLATFORM_PLANE),
    # Live shapes the first dev-ovh census found outside the old samples.
    ("acme:cmd:spawn_child:o1:c1", ACME),
    ("acme:cmd:wf_isolate:o1:run", ACME),
    ("acme:cmd:wf_run:o1", ACME),
    ("acme:bundle_state:evt-watch:p:default:seen:k1", ACME),
    ("acme:bundle_state:hosted-demo:i:p:default", ACME),
    # What approvers approved for a task: keyed by the task's id, read by the seat that runs the call.
    ("acme:approvals:decided:0f1cf8ad-95a5-4150-9b72-c4c9b3020554", ACME),
])
def test_the_key_helpers_keys_are_on_their_plane(key: str, plane: Plane) -> None:
    assert plane_of(key) == plane


@pytest.mark.parametrize("key", ["acme:brand_new:x", "mystery_family:42", "motet:never_declared", "", "Acme:mem:m1"])
def test_a_key_no_family_covers_is_refused(key: str) -> None:
    with pytest.raises(UnclassifiedKey):
        plane_of(key)


def _written_product_keys() -> Iterator[Tuple[str, str]]:
    """Where, and the key, for each ``product_key(...)`` whose family is written out; an id in it reads as ``p1``."""
    root = Path(tk.__file__).resolve().parents[2]
    for path in sorted(root.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "product_key(" not in source:
            continue
        for call in ast.walk(ast.parse(source)):
            if not (isinstance(call, ast.Call) and call.args
                    and "product_key" in (getattr(call.func, "id", ""), getattr(call.func, "attr", ""))):
                continue
            words = call.args[0].values if isinstance(call.args[0], ast.JoinedStr) else [call.args[0]]
            if isinstance(words[0], ast.Constant):
                key = "".join(str(w.value) if isinstance(w, ast.Constant) else "p1" for w in words)
                yield f"{path.relative_to(root)}:{call.lineno}", tk.product_key(key + "p1" if key.endswith(":") else key)


def test_every_product_key_in_the_code_has_a_family() -> None:
    """A key without one works on a single Valkey and is refused on a stack that routes by plane."""
    found, unknown = 0, []
    for where, key in _written_product_keys():
        found += 1
        try:
            plane_of(key)
        except UnclassifiedKey as exc:
            unknown.append(f"{where}: {exc}")
    assert found > 50 and unknown == []


def test_indexes_and_channels_follow_the_first_segment_rule() -> None:
    assert plane_of_index("artifact_chunks:acme") == ACME
    assert plane_of_index("imf_memory_vectors_idx:acme") == ACME
    assert plane_of_index("imf_function_discovery_idx_acme") == ACME
    assert plane_of_index("imf_function_discovery_idx") == PLATFORM_PLANE
    assert plane_of_channel(tk.event_bus_channel("acme")) == ACME
    assert plane_of_channel(tk.event_bus_channel(None)) == PLATFORM_PLANE
    assert plane_of_channel("acme:records:changed") == ACME
    assert plane_of_channel(tk.event_bus_channel("platform")) == PLATFORM_PLANE
    with pytest.raises(UnclassifiedKey):
        plane_of_index("artifact_chunks:platform")
    with pytest.raises(UnclassifiedKey):
        plane_of_channel("worker.platform")


def test_a_tenants_seat_is_allowed_no_platform_key_but_its_own_rows() -> None:
    """Every row a tenant's seat can use reaches its tenant's keys, its own seat-keyed rows (a blank-pool
    process before its claim) or, read only, the platform roster group."""
    from motet.core.valkey_gateway.rules import DENY, READ_ONLY, WORKER_RULES, Identity, _expand

    for role in ("worker", "bundle"):
        seat = Identity(seat_id="core_acme0001", tenant_id="acme", role=role,
                        bundle_id="b1", namespace="n1")
        for rule in WORKER_RULES:
            if rule.access == DENY or not rule.applies_to(seat):
                continue
            pattern = _expand(rule.pattern, seat)
            if pattern is None:
                continue
            first, _, _rest = pattern.partition(":")
            own_row = "{S}" in rule.pattern
            platform_roster = rule.pattern.startswith("motet:roster:") and rule.access == READ_ONLY
            assert tenant_segment(first) == "acme" or own_row or platform_roster, (
                f"{role} may reach {rule.pattern!r} on the platform")


def _line(*words: str) -> list:
    return [w.encode() for w in words]


@pytest.mark.parametrize("words,kind,planes", [
    (("HSET", "acme:mem:a", "f", "v"), "keyed", [ACME]),
    (("PING",), "keyless", []),
    (("EVAL", "return 1", "0"), "keyless", []),
    (("EVAL_RO", "return 1", "1", "acme:mem:a"), "keyed", [ACME]),
    (("SCRIPT", "LOAD", "return 1"), "every", []),
    (("FUNCTION", "FLUSH"), "every", []),
    (("FT._LIST",), "every", []),
    (("PSUBSCRIBE", "*:events:channel"), "every", []),
    (("FT.SEARCH", "artifact_chunks:acme", "*"), "index", [ACME]),
    (("PUBLISH", "motet:events:channel", "x"), "channel", [PLATFORM_PLANE]),
    (("SPUBLISH", "acme:events:channel", "x"), "channel", [ACME]),
    (("SUBSCRIBE", "acme:events:channel", "motet:events:channel"), "channel", [ACME, PLATFORM_PLANE]),
    (("SCAN", "0", "MATCH", "acme:mem:*", "COUNT", "10"), "pattern", [ACME]),
    (("KEYS", "motet:seats:*"), "pattern", [PLATFORM_PLANE]),
    (("SORT", "acme:mem:a", "STORE", "motet:seats:b"), "keyed", [ACME, PLATFORM_PLANE]),
    (("MIGRATE", "h", "6379", "", "0", "1000", "KEYS", "acme:mem:a"), "keyed", [ACME]),
    (("BLPOP", "acme:mem:a", "motet:seats:b", "5"), "keyed", [ACME, PLATFORM_PLANE]),
])
def test_a_wire_line_says_what_it_touches_and_where(words: tuple, kind: str, planes: list) -> None:
    from motet.core.valkey_gateway.commands import CommandTable
    from motet.core.valkey_gateway.planes import wire_planes

    assert wire_planes(CommandTable.recorded(), _line(*words)) == (kind, planes)


@pytest.mark.parametrize("words,error", [
    (("NO_SUCH_COMMAND", "acme:mem:a"), "UnroutableCommand"),
    (("SCAN", "0"), "CrossPlaneOperation"),
    (("KEYS", "*:mem:*"), "CrossPlaneOperation"),
])
def test_a_wire_line_that_cannot_be_placed_raises(words: tuple, error: str) -> None:
    from motet.core.valkey_gateway import planes
    from motet.core.valkey_gateway.commands import CommandTable

    with pytest.raises(getattr(planes, error)):
        planes.wire_planes(CommandTable.recorded(), _line(*words))


def test_placing_a_key_costs_about_a_microsecond() -> None:
    import time

    keys = ["acme:mem:m1", "acme:worker.core_abc12345", "motet:seats:rec:core_1", "acme:task:t1:response"] * 2500
    started = time.perf_counter()
    for key in keys:
        plane_of(key)
    assert (time.perf_counter() - started) / len(keys) < 20e-6


def test_the_shared_discovery_identitys_keys_are_the_platforms() -> None:
    """MCP discovery runs as discovery-tenant, which has no Valkey: its KEK's vault rows live on the platform plane."""
    assert plane_of("discovery-tenant:vault:credentials:encryption:tenant:discovery-tenant") == PLATFORM_PLANE
    assert plane_of("acme:vault:credentials:encryption:tenant:acme") == Plane(TENANT, "acme")
    # It stays a tenant id (the vault finds its KEK under it), but no organization may take its name.
    from motet.core.security.vault_record import fixed_home
    from motet.core.tenancy.tenant_registry import TenantValidationError, validate_catalog_id

    assert tk.is_usable_tenant_id("discovery-tenant")
    assert fixed_home("encryption:tenant:discovery-tenant", "discovery-tenant") == "discovery-tenant"
    with pytest.raises(TenantValidationError, match="MCP discovery identity"):
        validate_catalog_id("discovery-tenant", field_name="tenant_id")
