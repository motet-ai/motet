"""
Motet - Valkey gateway harness (unit): every key family against the rule table

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    For every family in the inventory and every seat role: the owning
    tenant's seat is allowed exactly what the inventory says, another
    tenant's seat is refused a tenant or seat family, and another
    seat of the same tenant is refused a seat family. Key extraction uses
    the recorded Valkey ``COMMAND`` table, so a probe is decided as the
    gateway decides it. Coverage: every rule row decides at least one
    family, and every registered key prefix (``tenant_keys``) has one, so a
    new rule or family cannot land without a harness case. The table the
    gateway compiles per identity picks, for every inventory key, the row a
    top-to-bottom walk of the table picks.

Dependencies:
    - motet.core.valkey_gateway.commands: CommandTable.recorded()
    - motet.core.valkey_gateway.inventory / rules / commands

Usage:
    pytest tests/unit/core/valkey_gateway/test_key_inventory.py -q
"""

from __future__ import annotations


import pytest

from motet.core.distributed.tenant_keys import SHARED_KEY_PREFIXES, TENANT_SCOPED_PREFIXES
from motet.core.valkey_gateway.commands import CommandTable
from motet.core.valkey_gateway.inventory import (
    FAMILIES,
    PROBE_BUNDLE, PROBE_NAMESPACE,
    ROLES,
    instantiate,
    probes,
    sibling_probes,
    unclassified_shapes,
)
from motet.core.valkey_gateway.rules import Identity, RuleEngine

pytestmark = pytest.mark.unit



def _ident(tenant: str, seat: str, role: str) -> Identity:
    """What the gateway's authenticator builds: a bundle seat carries its bundle and namespace."""
    if role == "bundle":
        return Identity(seat_id=seat, tenant_id=tenant, role=role, bundle_id=PROBE_BUNDLE, namespace=PROBE_NAMESPACE)
    return Identity(seat_id=seat, tenant_id=tenant, role=role)


OWN = {"tenant": "acme", "seat": "core_acme0001"}


@pytest.fixture(scope="module")
def table() -> CommandTable:
    return CommandTable.recorded()


@pytest.fixture(scope="module")
def engine() -> RuleEngine:
    return RuleEngine()


def _run(table, engine, ident, probe) -> bool:
    args = [a.encode() for a in probe.command]
    return engine.decide(ident, args, table.lookup(args)).allowed


def _cases():
    for family in FAMILIES:
        for role in ROLES:
            yield pytest.param(family, role, id=f"{role}:{family.key}")


@pytest.mark.parametrize("family,role", list(_cases()))
def test_the_rule_table_gives_each_family_what_the_inventory_says(table, engine, family, role) -> None:
    owner = _ident("acme", "core_acme0001", role)
    stranger = _ident("globex", "core_globex01", role)
    for probe in probes(family, role, **OWN, foreign=False):
        assert _run(table, engine, owner, probe) is probe.allowed, f"own {role}: {' '.join(probe.command)}"
    for probe in probes(family, role, **OWN, foreign=True):
        assert _run(table, engine, stranger, probe) is probe.allowed, f"other tenant's {role}: {' '.join(probe.command)}"
    if family.owner == "seat":
        sibling = _ident("acme", "core_acme0002", role)
        for probe in sibling_probes(family, role, **OWN):
            assert _run(table, engine, sibling, probe) is False, f"sibling {role}: {' '.join(probe.command)}"


def test_every_rule_row_decides_at_least_one_family(engine) -> None:
    decided = set()
    for family in FAMILIES:
        key = instantiate(family.key, **OWN)
        for role in ROLES:
            # A tenant's seat, and a blank-pool seat (no tenant) for the rows only it has.
            for ident in (_ident("acme", "core_acme0001", role), _ident("", "core_acme0001", role)):
                rule = engine.matching_rule(ident, key)
                if rule is not None:
                    decided.add(rule.pattern)
    missing = [r.pattern for r in engine.rules if r.pattern not in decided]
    assert not missing, f"rule rows with no inventory family: {missing}"


def test_every_registered_prefix_has_a_family() -> None:
    keys = [f.key for f in FAMILIES]
    tenant_missing = [p for p in TENANT_SCOPED_PREFIXES if not any(k.startswith(f"{{T}}:{p}") for k in keys)]
    shared_missing = [p for p in SHARED_KEY_PREFIXES if not any(k.startswith(p) for k in keys)]
    assert not tenant_missing, f"tenant prefixes with no inventory family: {tenant_missing}"
    assert not shared_missing, f"shared prefixes with no inventory family: {shared_missing}"


def test_live_keys_outside_every_family_are_reported() -> None:
    keys = ["acme:mem:m:9", "worker:registration:core_x1", "motet:vault:credential:y", "acme:brand_new:thing:1",
            "mystery_family:42"]
    missing = unclassified_shapes(keys)
    assert set(missing) == {"acme:brand_new:thing:*", "mystery_family:*"}


def test_no_seat_writes_a_lockbox_use_record_and_a_bundle_seat_does_not_read_one(table, engine) -> None:
    def allowed(role: str, *command: str, tenant: str = "acme") -> bool:
        args = [a.encode() for a in command]
        return engine.decide(_ident(tenant, f"core_{tenant}0001", role), args, table.lookup(args)).allowed

    uses, marker = "acme:lockbox:uses", "acme:lockbox:checked:github:_all:ada"
    for role in ("worker",):
        assert allowed(role, "HGET", uses, "github\x1fdefault\x1fada\x1fmcp:github")  # the state and the build read it
        assert allowed(role, "HGETALL", uses)
        # Consent is the person's to give through the API: a seat that could write it could forge it.
        assert not allowed(role, "HSET", uses, "github\x1fdefault\x1fada\x1fmcp:github", "{}")
        assert not allowed(role, "HDEL", uses, "github\x1fdefault\x1fada\x1fmcp:github")
        assert not allowed(role, "DEL", uses)
        assert not allowed(role, "SET", marker, "1", "NX", "EX", "300") and not allowed(role, "DEL", marker)
        assert not allowed(role, "HGET", uses, "x", tenant="globex")  # another organization's seat reads nothing
    assert not allowed("bundle", "HGETALL", uses) and not allowed("bundle", "HSET", uses, "f", "{}")



def test_a_worker_seat_only_records_a_refused_run_and_a_bundle_seat_cannot_touch_one(table, engine) -> None:
    """A refused run puts a prompt on its schedule's row: a bundle's code must not be able to plant one."""
    def allowed(role: str, *command: str, tenant: str = "acme") -> bool:
        args = [a.encode() for a in command]
        return engine.decide(_ident(tenant, f"core_{tenant}0001", role), args, table.lookup(args)).allowed

    runs, field = "acme:refused_runs", "s1\x1fgithub"
    # The fire's worker records the run, and does nothing else with the hash: the API reads it, the platform
    # deletes it with the schedule.
    assert allowed("worker", "HSET", runs, field, "{}")
    for command in (("HGET", runs, field), ("HGETALL", runs), ("HKEYS", runs), ("HDEL", runs, field), ("DEL", runs),
                    ("HSETNX", runs, field, "{}"), ("EXISTS", runs)):
        assert not allowed("worker", *command), command
    assert not allowed("worker", "HSET", runs, field, "{}", tenant="globex")
    for command in (("HSET", runs, field, "{}"), ("HGET", runs, field), ("HDEL", runs, field)):
        assert not allowed("bundle", *command), command


def test_the_compiled_table_picks_the_row_a_top_to_bottom_walk_picks(engine) -> None:
    """One regex per identity decides every inventory key as reading the table row by row would."""
    from motet.core.valkey_gateway.rules import _expand, _match

    def walk(ident: Identity, key: str):
        for rule in engine.rules:
            pattern = _expand(rule.pattern, ident) if rule.applies_to(ident) else None
            if pattern is not None and _match(pattern, key):
                return rule
        return None

    keys = set()
    for family in FAMILIES:
        for owner in (OWN, {"tenant": "other", "seat": "core_other0001"}):
            key = instantiate(family.key, **owner)
            keys.update({key, key + ":x", key[:-1], "acme:" + key})
    idents = [_ident(t, s, role) for role in ROLES for t, s in (("acme", "core_acme0001"), ("", "core_acme0001"))]
    for ident in idents:
        for key in sorted(keys):
            assert engine.matching_rule(ident, key) is walk(ident, key), (ident.role, ident.tenant_id, key)
