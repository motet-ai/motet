"""
Motet - A schedule made for another person runs without their Lockbox entries

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    A schedule keeps its maker (``made_by``) apart from its owner
    (``created_by``):

    - ``core.schedule`` records the API's caller as the maker and anyone
      else's request's principal as both;
    - a fire puts a maker who is not the owner in the owner's grant
      (``maker``), which every re-mint keeps; without such a grant, where one
      is expected, the fire does not run; a schedule that names no maker
      does not fire;
    - the Lockbox answers such work ``not_a_person`` (``made_by_another``),
      the vault refuses its grant the owner's credentials, and it is never
      the owner's own schedule for their accounts.

Dependencies:
    - motet.core.workers.schedule_tasks: the fire
    - motet.core.security.user_grants / user_grant_dispatch / user_grant_check: the grant's ``maker``
    - motet.core.security.lockbox: ``made_by_another``, ``Lockbox.use`` and ``state``
    - motet.core.orchestration.scheduling.requests: ``is_own_schedule``

Usage:
    pytest tests/unit/workers/test_schedule_made_by_another.py -q
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.commands.distributed import ScheduleType
from motet.core.orchestration.scheduling import due
from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
from motet.core.orchestration.scheduling.models import ScheduleMetadata, ScheduleStatus
from motet.core.orchestration.scheduling.requests import is_own_schedule
from motet.core.orchestration.scheduling.storage import ScheduleStorage
from motet.core.security import lockbox, user_grant_check
from motet.core.security.user_grants import GrantKeyRing, mint_user_grant, verify_user_grant
from motet.core.workers import schedule_tasks
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.core.test_schedule_storage import _open, _seal

pytestmark = pytest.mark.unit

DUE = datetime.now(timezone.utc) - timedelta(seconds=5)


def _schedule(made_by: str) -> ScheduleMetadata:
    return ScheduleMetadata(
        schedule_id="s1", command_id="c1", command_type="core.tool_execution", schedule_type=ScheduleType.DELAYED,
        tenant_id="acme", project_id="default", scheduled_at=DUE, next_execution_at=DUE,
        status=ScheduleStatus.ACTIVE, created_by="u-1", made_by=made_by, max_consecutive_failures=5, metadata={})


@pytest.fixture
def fire(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Store ``_schedule(made_by)`` and fire it; the fire's result, what ``mint_for`` was given, what ran."""
    storage = ScheduleStorage.__new__(ScheduleStorage)
    storage._record = None
    storage._redis = MemoryRedis()
    storage._encryption_service = None
    storage._encrypt_sensitive_fields = _seal
    storage._decrypt_sensitive_fields = _open
    manager = ScheduledCommandManager.__new__(ScheduledCommandManager)
    manager.storage = storage
    monkeypatch.setattr(schedule_tasks, "ScheduledCommandManager", lambda: manager)
    monkeypatch.setattr(schedule_tasks, "_deserialize_scheduled", lambda data_json, command_type, tenant_id: SimpleNamespace(
        command_id=json.loads(data_json)["envelope"]["command_id"], get_command_type=lambda: command_type,
        distributed_context=SimpleNamespace(**{k: v for k, v in json.loads(data_json)["envelope"].items()
                                               if k in ("tenant_id", "principal_id", "project_id")},
                                            user_grant=None, cancel_scopes=[])))
    monkeypatch.setattr(schedule_tasks, "_fire_outcome", lambda *args: None)
    monkeypatch.setattr("motet.core.workers.tasks._create_worker_context", lambda: {})
    monkeypatch.setattr("motet.core.orchestration.scheduling.owner_roles.owner_roles", lambda *_a: [])  # no identity provider here

    def run(made_by: str, *, minted: bool = True) -> Dict[str, Any]:
        storage.store_schedule(_schedule(made_by))
        storage._redis.zrem(due.DUE_KEY, "s1")
        given: List[Dict[str, Any]] = []
        ran: List[Any] = []
        monkeypatch.setattr("motet.core.security.user_grant_dispatch.mint_for",
                            lambda command, **kw: given.append(kw) or minted)
        monkeypatch.setattr("motet.core.workers.invoker_context.get_distributed_invoker", lambda: SimpleNamespace(
            execute_command=lambda command: ran.append(command) or {"status": "completed"}))
        data = json.dumps({"schedule_id": "s1", "tenant_id": "acme", "due_at": DUE.isoformat(), "one_time": True,
                           "command_data": {"tool_name": "mcp.github.get_me", "parameters": {}},
                           "distributed_context": {"tenant_id": "acme", "principal_id": "u-1",
                                                   "project_id": "default", "conversation_id": "conv-1"}})
        task = schedule_tasks.schedule_distributed_command
        result = getattr(task, "original_func", task)(data)
        storage._redis = MemoryRedis()  # each run stores its own
        return {"result": result, "given": given, "ran": ran}

    return run


def test_an_own_schedules_fire_names_the_owner_as_its_maker(fire: Any) -> None:
    out = fire("u-1")
    assert out["result"]["status"] == "success" and len(out["ran"]) == 1
    assert out["given"][0]["maker"] == "u-1"  # equal to the principal: mint_for adds no claim


def test_a_schedule_made_for_another_person_carries_its_maker_in_the_fires_grant(fire: Any) -> None:
    out = fire("motet-admin")
    assert out["result"]["status"] == "success" and len(out["ran"]) == 1
    assert out["given"][0]["maker"] == "motet-admin"


def test_without_a_grant_naming_its_maker_it_does_not_run(fire: Any) -> None:
    out = fire("motet-admin", minted=False)
    assert out["result"]["reason"] == "maker_not_carried" and out["ran"] == []


def test_a_schedule_that_names_no_maker_does_not_fire(fire: Any) -> None:
    out = fire("")
    assert out["result"]["reason"] == "no_maker" and out["ran"] == [] and out["given"] == []


def test_the_grant_carries_its_maker_through_every_re_mint(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security import user_grant_dispatch as dispatch

    ring = GrantKeyRing.generate()
    grant = mint_user_grant(ring, tenant_id="acme", principal_id="u-1", root="r1", maker="motet-admin")
    claims = verify_user_grant(grant, ring.jwks())
    assert claims.maker == "motet-admin"
    assert verify_user_grant(mint_user_grant(ring, tenant_id="acme", principal_id="u-1", root="r1"),
                             ring.jwks()).maker is None
    monkeypatch.setattr("motet.core.security.user_grant_keys.grant_key_ring", lambda **_k: ring)
    monkeypatch.setattr("motet.core.security.user_grant_revocations.refusal_for", lambda _c: None)
    monkeypatch.setattr(dispatch, "_mints_here", lambda: True)
    monkeypatch.setattr(dispatch, "user_grant_mode", lambda *_a: "enforce")
    fresh = dispatch.refreshed_grant(grant, tenant_id="acme")
    assert verify_user_grant(fresh, ring.jwks()).maker == "motet-admin"


def test_mint_for_names_a_maker_only_when_it_is_not_the_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security import user_grant_dispatch as dispatch

    ring = GrantKeyRing.generate()
    monkeypatch.setattr(dispatch, "user_grant_mode", lambda *_a: "enforce")
    monkeypatch.setattr(dispatch, "_mints_here", lambda: True)
    monkeypatch.setattr("motet.core.security.user_grant_keys.grant_key_ring", lambda **_k: ring)
    monkeypatch.setattr("motet.core.security.user_grant_revocations.principal_refusal", lambda *_a: None)

    def minted(maker: str) -> Any:
        command = SimpleNamespace(command_id="c1", distributed_context=SimpleNamespace(
            tenant_id="acme", principal_id="u-1", metadata={}, user_grant=None))
        assert dispatch.mint_for(command, maker=maker)
        return verify_user_grant(command.distributed_context.user_grant, ring.jwks()).maker

    assert minted("u-1") is None
    assert minted("motet-admin") == "motet-admin"


def test_the_vault_refuses_a_grant_made_by_another_the_owners_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    ring = GrantKeyRing.generate()
    monkeypatch.setattr("motet.core.security.user_grant_keys.verifier_jwks", lambda: ring.jwks())
    monkeypatch.setattr("motet.core.security.user_grant_revocations.refusal_for", lambda _c: None)
    other = mint_user_grant(ring, tenant_id="acme", principal_id="u-1", root="r1", maker="motet-admin").reveal()
    own = mint_user_grant(ring, tenant_id="acme", principal_id="u-1", root="r1").reveal()
    outcome = user_grant_check.resolve_grant_outcome
    assert outcome(other, tenant_id="acme", principal_id="u-1", lease_hash=None) == user_grant_check.MADE_BY_ANOTHER
    assert outcome(own, tenant_id="acme", principal_id="u-1", lease_hash=None) == "ok"
    assert user_grant_check.verified_maker(other, tenant_id="acme", principal_id="u-1", lease_hash=None) == "motet-admin"
    assert user_grant_check.verified_maker(own, tenant_id="acme", principal_id="u-1", lease_hash=None) == ""


async def test_the_lockbox_answers_work_made_by_another_as_no_person(monkeypatch: pytest.MonkeyPatch) -> None:
    assert lockbox.made_by_another("u-1", "motet-admin") == lockbox.REASON_MADE_BY_ANOTHER
    assert lockbox.made_by_another("u-1", "u-1") is None and lockbox.made_by_another("u-1", "") is None
    monkeypatch.setattr("motet.core.security.lockbox_org.grant_maker", lambda: "motet-admin")
    assert lockbox.made_by_another("u-1") == lockbox.REASON_MADE_BY_ANOTHER  # the running command's grant
    box = lockbox.Lockbox.__new__(lockbox.Lockbox)
    used = await box.use("github", "acme", "default", "u-1", "mcp:github", maker="motet-admin")
    assert (used.state, used.reason) == (lockbox.STATE_NOT_A_PERSON, lockbox.REASON_MADE_BY_ANOTHER)
    state = await box.state("github", "acme", "default", "u-1", "mcp:github", maker="motet-admin")
    assert (state.state, state.reason) == (lockbox.STATE_NOT_A_PERSON, lockbox.REASON_MADE_BY_ANOTHER)


def test_a_schedule_made_for_someone_is_not_their_own_for_their_accounts() -> None:
    own = _schedule("u-1")
    assert is_own_schedule(own, "acme", "default", "u-1")
    assert not is_own_schedule(_schedule("motet-admin"), "acme", "default", "u-1")
    assert not is_own_schedule(_schedule(""), "acme", "default", "u-1")


def test_core_schedule_records_the_apis_caller_as_maker_and_anyone_elses_principal_as_both() -> None:
    from motet.core.commands.builtin.schedule import schedule_maker

    assert schedule_maker(SimpleNamespace(metadata={"made_by": "motet-admin"}, principal_id="u-1")) == "motet-admin"
    assert schedule_maker(SimpleNamespace(metadata={}, principal_id="u-1")) == "u-1"
    with pytest.raises(ValueError, match="names who made it"):
        ScheduledCommandManager.__new__(ScheduledCommandManager).schedule_command(SimpleNamespace(), made_by=" ")
