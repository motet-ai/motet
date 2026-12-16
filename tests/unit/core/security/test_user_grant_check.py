"""
Motet - User grant checks: command acceptance

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Pins what a worker or seat checks before running a product tenant
    user's command: a platform-signed grant for the command's tenant and
    principal, root the command or one of its cancel scopes (a child that
    motet.apply's map coordinator builds included), bound to this
    seat's lease when bound; what each mode does with a failure (off: no
    check, log: logged and run, enforce: refused); and that work expecting
    no grant is never checked.

Dependencies:
    - motet.core.security.user_grant_check, user_grants, user_grant_dispatch
    - motet.core.commands.builtin.tool (a real command)

Usage:
    pytest tests/unit/core/security/test_user_grant_check.py -q
"""

from __future__ import annotations

import pytest

from motet.core.commands.builtin.tool import tool_execution
from motet.core.commands.command_data_classes import ToolExecutionData
from motet.core.security import user_grant_check as check
from motet.core.security.user_grants import GrantKeyRing, lease_confirmation, mint_user_grant

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _revocations(monkeypatch: pytest.MonkeyPatch):
    """The revocation store in memory (the platform reads it in Valkey)."""
    from tests.fixtures.memory_redis import MemoryRedis, mark_records_whole

    store = mark_records_whole(MemoryRedis())
    monkeypatch.setattr("motet.core.security.user_grant_revocations._redis", lambda: store)
    return store


@pytest.fixture()
def ring(monkeypatch: pytest.MonkeyPatch) -> GrantKeyRing:
    ring = GrantKeyRing.generate()
    monkeypatch.setattr("motet.core.security.user_grant_keys.verifier_jwks", lambda: ring.jwks())
    monkeypatch.delenv("MOTET_VAULT_AUTH_TOKEN", raising=False)
    return ring


def _command(tenant: str = "acme", principal: str = "u1"):
    return tool_execution(task_id="t1", tenant_id=tenant, principal_id=principal,
                          data=ToolExecutionData(tool_name="core.current_time", parameters={}))


def _with_grant(ring: GrantKeyRing, command, **overrides):
    kwargs = {"tenant_id": "acme", "principal_id": "u1", "root": command.command_id, **overrides}
    command.distributed_context.user_grant = mint_user_grant(ring, **kwargs)
    return command


def test_a_grant_for_this_user_and_this_command_holds(ring) -> None:
    assert check.grant_outcome(_with_grant(ring, _command())) == "ok"


def test_a_child_holds_the_roots_grant_through_its_cancel_scopes(ring) -> None:
    child = _command()
    child.distributed_context.cancel_scopes = ["t1", "root-cmd"]
    assert check.grant_outcome(_with_grant(ring, child, root="root-cmd")) == "ok"
    assert check.grant_outcome(_with_grant(ring, child, root="someone-elses-root")) == "root_mismatch"


def test_a_map_child_holds_its_callers_grant(ring) -> None:
    """motet.apply's children are built by the map coordinator, where no command context is bound (G145)."""
    from motet.core.commands.concurrency import MapCommand
    from motet.core.distributed.task_control import apply_command_cancel_scopes

    root = _with_grant(ring, _command())
    apply_command_cancel_scopes(root)
    assert root.command_id in root.distributed_context.cancel_scopes
    coordinator = MapCommand.create(
        command_type="core.tool_execution",
        inputs=[{"tool_name": "core.current_time", "parameters": {}}, {"tool_name": "core.current_time", "parameters": {}}],
        task_id="t1", tenant_id="acme", principal_id="u1", parent_command_id=root.command_id,
        cancel_scopes=list(root.distributed_context.cancel_scopes),
        user_grant=root.distributed_context.user_grant,
    )
    children = coordinator._create_command_instances()
    assert len(children) == 2
    for child in children:
        assert root.command_id in child.distributed_context.cancel_scopes
        assert child.distributed_context.user_grant == root.distributed_context.user_grant
        assert check.grant_outcome(child) == "ok"


@pytest.mark.parametrize("overrides, outcome", [
    ({"principal_id": "u2"}, "sub_mismatch"),
    ({"tenant_id": "globex"}, "tid_mismatch"),
])
def test_a_grant_for_someone_else_does_not_hold(ring, overrides, outcome) -> None:
    assert check.grant_outcome(_with_grant(ring, _command(), **overrides)) == outcome


def test_a_forged_or_missing_grant_does_not_hold(ring) -> None:
    assert check.grant_outcome(_command()) == "missing"
    forged = _with_grant(GrantKeyRing.generate(), _command())
    assert check.grant_outcome(forged) == "unknown_kid"


def test_a_bound_grant_holds_only_on_the_seat_it_names(ring, monkeypatch) -> None:
    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", "sl_this_seat")
    assert check.grant_outcome(_with_grant(ring, _command(), cnf=lease_confirmation("sl_this_seat"))) == "ok"
    assert check.grant_outcome(_with_grant(ring, _command(), cnf=lease_confirmation("sl_other_seat"))) == "cnf_mismatch"


@pytest.mark.parametrize("tenant, principal", [("platform", "u1"), ("acme", "system"), ("acme", "seat:core_w1")])
def test_work_that_expects_no_grant_is_not_checked(ring, tenant, principal) -> None:
    assert check.grant_outcome(_command(tenant, principal)) == "not_expected"


def test_each_mode_does_what_it_says_with_a_failed_check(ring, monkeypatch) -> None:
    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "off")
    monkeypatch.setattr(check, "grant_outcome", lambda _c: pytest.fail("off checks nothing"))
    assert check.check_command_grant(_command()) is None
    monkeypatch.undo()
    monkeypatch.setattr("motet.core.security.user_grant_keys.verifier_jwks", lambda: ring.jwks())
    monkeypatch.delenv("MOTET_VAULT_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "log")
    assert check.check_command_grant(_command()) is None  # logged, runs
    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "enforce")
    assert check.check_command_grant(_command()) == "user grant refused: missing"
    assert check.check_command_grant(_with_grant(ring, _command())) is None


def test_a_check_that_cannot_run_is_a_failure_not_a_pass(ring, monkeypatch) -> None:
    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "enforce")

    def _broken():
        raise RuntimeError("no keys")

    monkeypatch.setattr("motet.core.security.user_grant_keys.verifier_jwks", _broken)
    assert check.check_command_grant(_with_grant(ring, _command())) == "user grant refused: check_error:RuntimeError"


def test_a_command_whose_grant_holds_takes_the_grants_roles(ring) -> None:
    """Roles the command arrived with (anyone who writes a command can set them) give way to the signed ones."""
    command = _with_grant(ring, _command(), roles=["user"])
    command.distributed_context.metadata["principal_roles"] = ["admin"]
    assert check.grant_outcome(command) == "ok"
    assert command.distributed_context.metadata["principal_roles"] == ["user"]
    # An agent turn reads its context first: the grant's roles replace those too.
    from types import SimpleNamespace

    turn = _with_grant(ring, _command(), roles=["user"])
    turn.data = SimpleNamespace(context={"principal_roles": ["admin"], "role": "admin", "agent_id": "core.default"})
    turn.distributed_context.metadata["role"] = "admin"
    assert check.grant_outcome(turn) == "ok"
    # The single role hint (the agent turn and admin tools add it to the roles) is cleared too.
    assert turn.data.context == {"principal_roles": ["user"], "role": "", "agent_id": "core.default"}
    assert turn.distributed_context.metadata["role"] == ""


@pytest.mark.parametrize("mode", ["off", "log", "enforce"])
@pytest.mark.parametrize("principal", ["service:acme.reports", "seat:core_w1"])
def test_a_service_or_seat_principal_runs_with_no_roles(monkeypatch, mode, principal) -> None:
    """No grant signs roles for these principals, so roles their code wrote (a bundle's ``metadata=``, an
    agent turn's context) are cleared in every mode."""
    from types import SimpleNamespace

    monkeypatch.setenv("MOTET_USER_GRANT_MODE", mode)
    turn = _command(principal=principal)
    turn.distributed_context.metadata.update({"principal_roles": ["tenant-admin"], "role": "tenant-admin"})
    turn.data = SimpleNamespace(context={"principal_roles": ["tenant-admin"], "role": "tenant-admin"})

    assert check.check_command_grant(turn) is None
    assert turn.distributed_context.metadata["principal_roles"] == []
    assert turn.distributed_context.metadata["role"] == ""
    assert turn.data.context == {"principal_roles": [], "role": ""}


def test_system_and_platform_work_keep_their_roles(monkeypatch) -> None:
    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "enforce")
    for tenant, principal in (("acme", "system"), ("platform", "u1")):
        command = _command(tenant, principal)
        command.distributed_context.metadata["principal_roles"] = ["motet-admin"]
        assert check.check_command_grant(command) is None
        assert command.distributed_context.metadata["principal_roles"] == ["motet-admin"]


def test_a_grant_that_does_not_hold_changes_no_roles(ring) -> None:
    command = _with_grant(ring, _command(), roles=["user"], principal_id="someone-else")
    command.distributed_context.metadata["principal_roles"] = ["admin"]
    assert check.grant_outcome(command) != "ok"
    assert command.distributed_context.metadata["principal_roles"] == ["admin"]


def test_the_signed_roles_of_a_command_whatever_the_tenants_mode(ring, _revocations) -> None:
    """An operation that acts on a role reads the grant itself: missing, foreign or revoked grants raise."""
    command = _with_grant(ring, _command(), roles=["motet-admin"])
    command.distributed_context.metadata["principal_roles"] = ["someone-elses"]
    assert check.verified_grant_roles(command) == ["motet-admin"]
    assert command.distributed_context.metadata["principal_roles"] == ["someone-elses"]  # nothing changed
    with pytest.raises(PermissionError, match="missing"):
        check.verified_grant_roles(_command())
    with pytest.raises(PermissionError, match="root_mismatch"):
        check.verified_grant_roles(_with_grant(ring, _command(), root="another-turn"))
    with pytest.raises(PermissionError):
        check.verified_grant_roles(_with_grant(ring, _command(), principal_id="someone-else"))
    from motet.core.security.user_grant_revocations import _disabled_key

    _revocations.sadd(_disabled_key("acme"), "u1")
    with pytest.raises(PermissionError, match="principal_disabled"):
        check.verified_grant_roles(_with_grant(ring, _command(), roles=["motet-admin"]))
