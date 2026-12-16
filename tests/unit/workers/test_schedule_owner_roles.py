"""
Motet - A scheduled run carries its owner's current roles

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Each fire reads its owner's roles from the identity provider
    (``scheduling.owner_roles``) and runs with those, whatever the stored
    target carried:

    - a person's role groups in the schedule's organization, and
      ``motet-admin`` only in ``operator``; no roles for a principal that
      is no person;
    - an identity provider that cannot be read: the fire does not run, no
      failure is counted, and the schedule is due again in
      ``ROLES_RETRY_SECONDS``;
    - an owner who is no enabled member: the fire is refused.

Dependencies:
    - motet.core.orchestration.scheduling.owner_roles
    - motet.core.workers.schedule_tasks: the fire
    - tests.unit.core.test_schedule_storage: the plaintext sealing stand-in for schedule rows

Usage:
    pytest tests/unit/workers/test_schedule_owner_roles.py -q
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import httpx
import pytest

from motet.core.commands.distributed import ScheduleType
from motet.core.orchestration.scheduling import due, owner_roles as roles_module
from motet.core.orchestration.scheduling.manager import ScheduledCommandManager
from motet.core.orchestration.scheduling.models import ScheduleMetadata, ScheduleStatus
from motet.core.orchestration.scheduling.owner_roles import NotAMember, RolesUnreadable, owner_roles
from motet.core.orchestration.scheduling.storage import ScheduleStorage
from motet.core.security.keycloak_organizations import (
    KeycloakNotMember, KeycloakPeopleError, OrganizationMember,
)
from motet.core.workers import schedule_tasks
from tests.fixtures.memory_redis import MemoryRedis
from tests.unit.core.test_schedule_storage import _open, _seal

pytestmark = pytest.mark.unit

DUE = datetime.now(timezone.utc) - timedelta(seconds=5)


class _Keycloak:
    def __init__(self, roles: List[str], realm: List[str], *, enabled: bool = True, error: Exception = None) -> None:
        self.roles, self.realm, self.enabled, self.error = roles, realm, enabled, error

    def organization_id(self, alias: str) -> str:
        return f"org-{alias}"

    def member(self, org_id: str, person_id: str) -> OrganizationMember:
        if self.error is not None:
            raise self.error
        return OrganizationMember(id=person_id, enabled=self.enabled, roles=list(self.roles))

    def realm_roles(self, person_id: str) -> List[str]:
        return list(self.realm)


def _keycloak(monkeypatch: pytest.MonkeyPatch, client: Any) -> None:
    monkeypatch.setattr("motet.core.security.keycloak_organizations.platform_client", lambda: client)


def test_a_persons_roles_are_their_role_groups_and_motet_admin_only_in_operator(
        monkeypatch: pytest.MonkeyPatch) -> None:
    _keycloak(monkeypatch, _Keycloak(["approver", "tenant-admin"], ["default-roles-motet", "motet-admin"]))
    assert owner_roles("acme", "ada") == ["approver", "tenant-admin"]
    assert owner_roles("operator", "ada") == ["approver", "tenant-admin", "motet-admin"]


def test_a_principal_that_is_no_person_has_no_roles_and_asks_nobody(monkeypatch: pytest.MonkeyPatch) -> None:
    _keycloak(monkeypatch, None)  # never asked
    for principal in ("service:sales", "service-account:ci", "seat:w1", "system"):
        assert owner_roles("acme", principal) == []


def test_an_identity_provider_that_cannot_be_read_raises_roles_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    _keycloak(monkeypatch, None)
    with pytest.raises(RolesUnreadable, match="not configured"):
        owner_roles("acme", "ada")
    for error in (KeycloakPeopleError("down", status=503), httpx.ConnectError("refused")):
        _keycloak(monkeypatch, _Keycloak([], [], error=error))
        with pytest.raises(RolesUnreadable):
            owner_roles("acme", "ada")


def test_an_owner_who_is_no_enabled_member_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _keycloak(monkeypatch, _Keycloak([], [], error=KeycloakNotMember("not a member", status=404)))
    with pytest.raises(NotAMember):
        owner_roles("acme", "ada")
    _keycloak(monkeypatch, _Keycloak(["approver"], [], enabled=False))
    with pytest.raises(NotAMember, match="disabled"):
        owner_roles("acme", "ada")


@pytest.fixture
def fire(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Store a schedule of ``u-1`` and fire it with ``owner_roles`` answering ``answer``."""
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
        data=SimpleNamespace(context={"principal_roles": ["stale"]}),
        distributed_context=SimpleNamespace(tenant_id="acme", principal_id="u-1", project_id="default",
                                            metadata={"principal_roles": ["stale"], "role": "tenant-admin"},
                                            user_grant=None, cancel_scopes=[])))
    monkeypatch.setattr(schedule_tasks, "_fire_outcome", lambda *args: None)
    monkeypatch.setattr("motet.core.workers.tasks._create_worker_context", lambda: {})
    monkeypatch.setattr("motet.core.security.user_grant_dispatch.mint_for", lambda command, **_k: True)

    def run(answer: Any) -> Dict[str, Any]:
        storage.store_schedule(ScheduleMetadata(
            schedule_id="s1", command_id="c1", command_type="core.agent_turn", schedule_type=ScheduleType.DELAYED,
            tenant_id="acme", project_id="default", scheduled_at=DUE, next_execution_at=DUE,
            status=ScheduleStatus.ACTIVE, created_by="u-1", made_by="u-1", max_consecutive_failures=5, metadata={}))
        storage._redis.zrem(due.DUE_KEY, "s1")

        def read(tenant_id: Any, principal_id: Any) -> List[str]:
            if isinstance(answer, Exception):
                raise answer
            return list(answer)

        monkeypatch.setattr(roles_module, "owner_roles", read)
        ran: List[Any] = []
        monkeypatch.setattr("motet.core.workers.invoker_context.get_distributed_invoker", lambda: SimpleNamespace(
            execute_command=lambda command: ran.append(command) or {"status": "completed"}))
        data = json.dumps({"schedule_id": "s1", "tenant_id": "acme", "due_at": DUE.isoformat(), "one_time": True,
                           "command_data": {"messages": [{"role": "user", "content": "hi"}]},
                           "distributed_context": {"tenant_id": "acme", "principal_id": "u-1",
                                                   "project_id": "default", "conversation_id": "conv-1"}})
        task = schedule_tasks.schedule_distributed_command
        result = getattr(task, "original_func", task)(data)
        return {"result": result, "ran": ran, "schedule": manager.get_schedule("s1", tenant_id="acme"),
                "due": due.next_at(storage._redis, ["s1"]).get("s1")}

    return run


def test_a_fire_runs_with_the_owners_roles_now(fire: Any) -> None:
    out = fire(["approver"])
    assert out["result"]["status"] == "success"
    (command,) = out["ran"]
    assert command.distributed_context.metadata["principal_roles"] == ["approver"]
    assert command.distributed_context.metadata["role"] == ""  # a stored hint never stands in for them
    assert command.data.context["principal_roles"] == ["approver"]


def test_while_the_roles_cannot_be_read_the_fire_waits_and_counts_no_failure(fire: Any) -> None:
    before = datetime.now(timezone.utc)
    out = fire(RolesUnreadable("down"))
    assert out["result"]["status"] == "deferred" and out["ran"] == []
    assert out["schedule"].consecutive_failures == 0 and out["schedule"].status == ScheduleStatus.ACTIVE
    retry = out["due"]
    assert retry is not None
    assert before + timedelta(seconds=schedule_tasks.ROLES_RETRY_SECONDS - 1) <= retry
    assert retry <= datetime.now(timezone.utc) + timedelta(seconds=schedule_tasks.ROLES_RETRY_SECONDS + 1)


def test_an_owner_who_is_no_member_is_refused_the_fire(fire: Any) -> None:
    out = fire(NotAMember("u-1 is not a member of acme"))
    assert out["result"]["reason"] == "not_a_member" and out["ran"] == []
    assert out["schedule"].status == ScheduleStatus.FAILED
