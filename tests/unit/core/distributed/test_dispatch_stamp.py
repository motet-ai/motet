"""
Motet - Dispatch stamp tests: the gateway's stamp from XADD to the platform's checks

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20

Description:
    The stamp end to end without a server: the gateway finds XADD's fields
    past its options, refuses a client that writes the stamp field, and
    appends its own; the receiving broker turns the entry field into a
    label (dropping a label the sender forged, and any stamped entry for a
    task other than command processing); the command task refuses a
    stamped envelope under another tenant; the caller checks tell the
    platform from a tenant's seat; routing lets a tenant's seat request
    reach the platform worker and nothing else; a fleet worker running a
    platform command may compose a child under a product tenant; reloads
    go to each worker under its tenant; a tenant releases only its seats;
    a worker seat asks the platform to announce only its own tenant's
    installed MCP server.

Dependencies:
    - motet.core.distributed.dispatch_stamp, motet.core.tenancy.caller
    - motet.core.workers.taskiq_app.StampedStreamBroker
    - motet.core.workers.routing.filters.tenant.explicit_target_exempt

Usage:
    pytest tests/unit/core/distributed/test_dispatch_stamp.py -q
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, List

import pytest

from motet.core.distributed import dispatch_stamp as ds
from motet.core.distributed.dispatch_stamp import DispatchStamp

pytestmark = pytest.mark.unit

ACME_SEAT = DispatchStamp(tenant_id="acme", seat_id="core_ab12cd34", role="worker")
ACME_BUNDLE = DispatchStamp(tenant_id="acme", seat_id="bundle_acme", role="bundle")


def _b(*words: str) -> List[bytes]:
    return [w.encode() for w in words]


def _transport(tenant: str) -> str:
    return json.dumps({"envelope": {"tenant_id": tenant, "command_type": "core.x"}})


@pytest.fixture(autouse=True)
def _no_stamp():
    ds.set_current_stamp(None)
    yield
    ds.set_current_stamp(None)


# --- gateway side ---


@pytest.mark.parametrize(
    "words, start",
    [
        (("XADD", "s", "*", "data", "1"), 3),
        (("XADD", "s", "NOMKSTREAM", "*", "data", "1"), 4),
        (("XADD", "s", "MAXLEN", "~", "100", "*", "data", "1"), 6),
        (("XADD", "s", "MAXLEN", "100", "*", "data", "1"), 5),
        (("XADD", "s", "MINID", "=", "0-1", "LIMIT", "10", "1-0", "data", "1", "b", "2"), 8),
        (("XADD", "s", "*", "data"), None),
        (("XADD", "s"), None),
    ],
)
def test_xadd_fields_start_after_the_options_and_the_id(words, start) -> None:
    assert ds.xadd_field_start(_b(*words)) == start


def test_a_client_may_not_write_the_stamp_field() -> None:
    assert ds.carries_stamp(_b("XADD", "acme:worker.p", "*", "data", "1", "motet_stamp", "{}"))
    # A value equal to the name is data, not a field.
    assert not ds.carries_stamp(_b("XADD", "acme:worker.p", "*", "data", "motet_stamp"))
    assert not ds.carries_stamp(_b("XADD", "worker.p", "MAXLEN", "~", "5", "*", "data", "1"))


def test_the_gateway_appends_the_stamp_after_the_fields() -> None:
    args = ds.stamp_xadd(_b("XADD", "worker.p", "MAXLEN", "~", "5", "*", "data", "1"), ACME_SEAT)
    start = ds.xadd_field_start(args)
    fields = dict(zip(args[start::2], args[start + 1::2]))
    assert fields[b"data"] == b"1"
    assert DispatchStamp.decode(fields[ds.STAMP_FIELD]) == ACME_SEAT


def test_the_rule_engine_refuses_a_client_stamp() -> None:
    from motet.core.valkey_gateway.rules import Identity, RuleEngine

    ident = Identity(seat_id="core_ab12cd34", tenant_id="acme", role="worker")
    spec = SimpleNamespace(name="xadd", acl_categories=set(), keys=lambda args: [(args[1], "write")])
    engine = RuleEngine(may_dispatch_to=lambda tenant, worker: True)
    assert engine.decide(ident, _b("XADD", "acme:worker.p", "*", "data", "1"), spec).allowed
    refused = engine.decide(ident, _b("XADD", "acme:worker.p", "*", "data", "1", "motet_stamp", "{}"), spec)
    assert not refused.allowed and "motet_stamp" in refused.reason


# --- receiver side ---


def _message(labels: dict | None = None, task_name: str = "imf.commands.process") -> bytes:
    return json.dumps({"task_id": "t", "task_name": task_name, "labels": labels or {}, "args": [], "kwargs": {}}).encode()


def test_the_entry_stamp_becomes_the_label_and_a_forged_label_is_dropped() -> None:
    stamped = json.loads(ds.stamped_message_data(_message(), ACME_SEAT.encode()))
    assert DispatchStamp.decode(stamped["labels"][ds.STAMP_LABEL]) == ACME_SEAT
    forged = _message({ds.STAMP_LABEL: DispatchStamp("globex", "x", "worker").encode().decode(), "queue_name": "q"})
    cleaned = json.loads(ds.stamped_message_data(forged, None))
    assert ds.STAMP_LABEL not in cleaned["labels"] and cleaned["labels"]["queue_name"] == "q"
    plain = _message({"queue_name": "q"})
    assert ds.stamped_message_data(plain, None) is plain  # nothing to do: untouched


def test_the_broker_keeps_the_stamp_and_drops_stamped_non_commands() -> None:
    from motet.core.workers.taskiq_app import StampedStreamBroker

    broker = StampedStreamBroker(url="redis://localhost:6379/0", queue_name="worker.p")
    acked: list = []
    broker._ack_generator = lambda id, queue_name: (lambda: _record(acked, id))  # type: ignore[method-assign]

    async def _run():
        command = await broker._received(b"worker.p", b"1-0", {b"data": _message(), ds.STAMP_FIELD: ACME_SEAT.encode()})
        other = await broker._received(
            b"worker.p", b"2-0", {b"data": _message(task_name="imf.commands.schedule"), ds.STAMP_FIELD: ACME_SEAT.encode()}
        )
        direct = await broker._received(b"worker.p", b"3-0", {b"data": _message(task_name="imf.commands.schedule")})
        return command, other, direct

    command, other, direct = asyncio.run(_run())
    assert DispatchStamp.decode(json.loads(command.data)["labels"][ds.STAMP_LABEL]) == ACME_SEAT
    assert other is None and acked == [b"2-0"]  # acked so it is not redelivered
    assert direct is not None  # an unstamped entry runs any task, as before


async def _record(acked: list, msg_id: Any) -> None:
    acked.append(msg_id)


def test_a_stamped_envelope_must_name_the_stamps_tenant() -> None:
    assert ds.envelope_refusal(_transport("globex")) is None  # unstamped: not checked here
    assert ds.envelope_refusal(_transport("acme"), ACME_SEAT) is None
    assert "under tenant 'platform'" in ds.envelope_refusal(_transport("platform"), ACME_SEAT)
    assert ds.envelope_refusal(_transport("globex"), ACME_SEAT)
    assert ds.envelope_refusal("not json", ACME_SEAT)
    blank = DispatchStamp(tenant_id="", seat_id="core_blank", role="worker")
    assert ds.envelope_refusal(_transport(""), blank)


def test_the_command_task_refuses_before_running(monkeypatch) -> None:
    from motet.core.workers import command_tasks

    monkeypatch.setattr(command_tasks, "_process_distributed_command_body",
                        lambda *a, **k: pytest.fail("a refused command must not run"))
    import motet.core.audit.events as audit_events

    monkeypatch.setattr(audit_events.CommandAuditRecorder, "from_transport",
                        classmethod(lambda cls, *a, **k: pytest.fail("nor be audited under the claimed tenant")))
    ds.set_current_stamp(ACME_SEAT)
    out = command_tasks._process_distributed_command_sync(_transport("platform"))
    assert out["status"] == "refused" and out["success"] is False


# --- caller checks ---


def _motet(tenant: str) -> Any:
    return SimpleNamespace(tenant_id=tenant)


def test_platform_operations_refuse_any_stamped_caller() -> None:
    from motet.core.tenancy.caller import require_platform_caller

    require_platform_caller(_motet("platform"), "core.x")
    with pytest.raises(PermissionError):
        require_platform_caller(_motet("acme"), "core.x")
    ds.set_current_stamp(DispatchStamp(tenant_id="platform", seat_id="core_s", role="worker"))
    with pytest.raises(PermissionError):
        require_platform_caller(_motet("platform"), "core.x")


def test_a_tenant_asks_only_for_its_own_seats() -> None:
    from motet.core.tenancy.caller import require_platform_or_seat_of

    assert require_platform_or_seat_of(_motet("platform"), "core.x", "globex") is None
    # Unstamped (no gateway on this host): the envelope's tenant, and no other.
    assert require_platform_or_seat_of(_motet("acme"), "core.x", "acme") is None
    with pytest.raises(PermissionError):
        require_platform_or_seat_of(_motet("acme"), "core.x", "globex")
    with pytest.raises(PermissionError):
        require_platform_or_seat_of(_motet("acme"), "core.x", "")
    ds.set_current_stamp(ACME_BUNDLE)
    assert require_platform_or_seat_of(_motet("acme"), "core.x", "acme", role="bundle") == ACME_BUNDLE
    with pytest.raises(PermissionError):
        require_platform_or_seat_of(_motet("acme"), "core.x", "acme", role="worker")
    with pytest.raises(PermissionError):
        require_platform_or_seat_of(_motet("platform"), "core.x", "acme")  # a seat is never the platform
    ds.set_current_stamp(ACME_SEAT)
    with pytest.raises(PermissionError):
        require_platform_or_seat_of(_motet("acme"), "core.x", "acme", seat_id="core_other")
    assert require_platform_or_seat_of(_motet("acme"), "core.x", "acme", seat_id=ACME_SEAT.seat_id) == ACME_SEAT


def test_a_claim_comes_only_from_a_platform_process() -> None:
    from motet.core.tenancy.caller import require_platform_process

    require_platform_process(_motet("platform"), "core.claim_tenant_worker", "acme")
    require_platform_process(_motet("acme"), "core.claim_tenant_worker", "acme")
    with pytest.raises(PermissionError):
        require_platform_process(_motet("globex"), "core.claim_tenant_worker", "acme")
    ds.set_current_stamp(ACME_SEAT)
    with pytest.raises(PermissionError):
        require_platform_process(_motet("acme"), "core.claim_tenant_worker", "acme")


def _admin_request(tenant: str) -> Any:
    return SimpleNamespace(tenant_id=tenant, _command=SimpleNamespace(command_id="c1"))


def test_an_admin_read_needs_operator_and_a_grant_that_signs_the_platform_role(monkeypatch) -> None:
    from motet.core.tenancy.caller import require_operator_admin

    signed: List[Any] = [["motet-admin"]]

    def roles(command: Any) -> List[str]:
        if isinstance(signed[0], Exception):
            raise signed[0]
        return signed[0]

    monkeypatch.setattr("motet.core.security.user_grant_check.verified_grant_roles", roles)
    require_operator_admin(_admin_request("operator"), "core.admin_read")
    ds.set_current_stamp(DispatchStamp(tenant_id="operator", seat_id="core_op1", role="worker"))
    require_operator_admin(_admin_request("operator"), "core.admin_read")
    # Another tenant's seat, or the platform's own tenant, is never an admin's turn.
    ds.set_current_stamp(ACME_SEAT)
    with pytest.raises(PermissionError, match="operator"):
        require_operator_admin(_admin_request("operator"), "core.admin_read")
    with pytest.raises(PermissionError):
        require_operator_admin(_admin_request("acme"), "core.admin_read")
    ds.set_current_stamp(None)
    with pytest.raises(PermissionError):
        require_operator_admin(_admin_request("platform"), "core.admin_read")
    # The grant decides, never the roles the seat wrote.
    signed[0] = ["tenant-admin"]
    with pytest.raises(PermissionError, match="platform role"):
        require_operator_admin(_admin_request("operator"), "core.admin_read")
    signed[0] = PermissionError("user grant refused: missing")
    with pytest.raises(PermissionError, match="missing"):
        require_operator_admin(_admin_request("operator"), "core.admin_read")


# --- routing and composition ---


def test_a_tenants_seat_request_reaches_the_platform_worker_only(monkeypatch) -> None:
    from motet.core.workers.routing.filters.tenant import explicit_target_exempt


    def ctx(command_type: str, tenant: str, target: str = "platform") -> Any:
        return SimpleNamespace(tenant_id=tenant, command_type=command_type, target_worker_id=target)

    assert explicit_target_exempt(ctx("core.ensure_workspace_seat", "acme"))
    assert explicit_target_exempt(ctx("core.ensure_tenant_seat", "acme"))
    assert not explicit_target_exempt(ctx("core.ensure_workspace_seat", "acme", target="core_globex_1"))
    assert not explicit_target_exempt(ctx("core.provision_tenant", "acme"))
    assert explicit_target_exempt(ctx("core.provision_tenant", "platform"))


def test_only_a_fleet_worker_running_platform_work_acts_for_a_tenant(monkeypatch) -> None:
    from motet.core.commands import distributed
    from motet.core.workers import worker_assignment

    monkeypatch.setattr(worker_assignment, "serves_whole_fleet", lambda: True)
    assert distributed._platform_may_act_for("platform", "acme")
    assert not distributed._platform_may_act_for("acme", "globex")
    assert not distributed._platform_may_act_for("acme", "platform")
    ds.set_current_stamp(ACME_SEAT)
    assert not distributed._platform_may_act_for("platform", "acme")
    ds.set_current_stamp(None)
    monkeypatch.setattr(worker_assignment, "serves_whole_fleet", lambda: False)
    assert not distributed._platform_may_act_for("platform", "acme")


# --- platform to seat ---


def test_a_tenants_seat_that_enforces_grants_accepts_the_platforms_control_command(monkeypatch) -> None:
    from motet.core.commands.builtin.tenancy import claim_tenant_worker
    from motet.core.commands.command_data_classes import ClaimTenantWorkerData
    from motet.core.commands.distributed import child_for_tenant
    from motet.core.security import user_grant_check
    from motet.core.workers import worker_assignment

    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "enforce")
    monkeypatch.setattr(worker_assignment, "serves_whole_fleet", lambda: False)
    motet = SimpleNamespace(task_id="t", conversation_id="c", tenant_id="platform", principal_id="motet-admin",
                            project_id="prod", command_id="parent")
    data = ClaimTenantWorkerData(tenant_id="acme", requested_by="platform")
    child = child_for_tenant(motet, claim_tenant_worker, "ACME", data, target_worker_id="bundle_1")
    assert child.distributed_context.principal_id == "service:acme"
    assert child.distributed_context.parent_command_id == "parent"
    assert user_grant_check.check_command_grant(child) is None
    # The same command as the operator is what the seat refused.
    child.distributed_context.principal_id = "motet-admin"
    assert user_grant_check.check_command_grant(child) == "user grant refused: missing"
    # Under the caller's own tenant nothing changes.
    own = child_for_tenant(motet, claim_tenant_worker, "", data)
    assert (own.distributed_context.tenant_id, own.distributed_context.principal_id) == ("platform", "motet-admin")


def test_a_tenant_releases_only_its_own_seats(monkeypatch) -> None:
    from motet.core.commands.builtin import tenancy
    from motet.core.distributed.seats import registry

    records = {"ws_acme": SimpleNamespace(tenant_id="acme"), "ws_globex": SimpleNamespace(tenant_id="globex")}
    monkeypatch.setattr(registry, "get_seat_registry", lambda: SimpleNamespace(get=records.get))
    tenancy._require_seat_of_tenant("ws_acme", "acme", "core.release_workspace_seat")
    for seat_id in ("ws_globex", "ws_unknown"):
        with pytest.raises(PermissionError):
            tenancy._require_seat_of_tenant(seat_id, "acme", "core.release_workspace_seat")


def test_only_the_platform_releases_an_mcp_server_seat(monkeypatch) -> None:
    """A worker starts an MCP server seat and never stops one: the release refuses a tenant and any seat."""
    from motet.core.commands.builtin import tenancy
    from motet.core.commands.command_data_classes import ReleaseMcpServerSeatData
    from motet.core.distributed.seats import tenant as tenant_seats
    from motet.core.workers.routing.filters.tenant import SEAT_REQUEST_COMMANDS

    released: list = []
    monkeypatch.setattr(tenancy, "_require_platform_worker", lambda _c: None)
    monkeypatch.setattr(tenant_seats, "release_mcp_server_seat", lambda **kw: released.append(kw) or {"outcome": "discarded"})
    impl = getattr(tenancy.release_mcp_server_seat, "__wrapped__", tenancy.release_mcp_server_seat)
    data = ReleaseMcpServerSeatData(seat_id="mcp_acme", tenant_id="acme", keep_memory=False)

    with pytest.raises(PermissionError):
        impl(data=data, motet=_motet("acme"))  # the tenant's own envelope, unstamped
    ds.set_current_stamp(ACME_SEAT)
    with pytest.raises(PermissionError):
        impl(data=data, motet=_motet("acme"))  # one of the tenant's worker seats
    assert released == []
    ds.set_current_stamp(None)
    assert impl(data=data, motet=_motet("platform")) == {"outcome": "discarded"}
    assert released == [{"seat_id": "mcp_acme", "tenant_id": "acme", "keep_memory": False, "generation": 0}]
    # Nor is it one of the requests a platform worker answers a seat for; the ensure is.
    assert "core.release_mcp_server_seat" not in SEAT_REQUEST_COMMANDS
    assert "core.ensure_mcp_server_seat" in SEAT_REQUEST_COMMANDS


def test_a_worker_seat_asks_the_platform_to_announce_only_its_own_tenants_installed_server(monkeypatch) -> None:
    """A worker that stored a server's changed tool view asks the platform to tell its tenant's workers: the
    platform publishes ``service_ready`` for a worker seat of that tenant and a server it has installed, then
    writes the server's tool-search entries again; a failed write is answered, never raised."""
    from motet.core.bundles import mcp_discovery, mcp_installs
    from motet.core.commands.builtin import tenancy
    from motet.core.commands.command_data_classes import AnnounceMcpToolsChangedData
    from motet.core.workers.components import PLATFORM, component_of
    from motet.core.workers.routing.filters.tenant import SEAT_REQUEST_COMMANDS

    announced: list = []
    monkeypatch.setattr(tenancy, "_require_platform_worker", lambda _c: None)
    monkeypatch.setattr(tenancy, "require_tenant_enabled", lambda *_a: None)
    monkeypatch.setattr(mcp_installs, "installed_mcp_services",
                        lambda tenant, **_k: {"weather": {}} if tenant == "acme" else {"crm": {}})
    monkeypatch.setattr(mcp_installs, "announce_installed",
                        lambda owner, changed, removed: announced.append((owner, list(changed), list(removed))) or 1)
    synced: list = []

    def _sync(_redis, tenant, server, **_k):
        announced.append("sync")  # after the workers were told
        synced.append((tenant, server))
        if len(synced) > 1:
            raise RuntimeError("the embedding service is down")
        return "published"

    monkeypatch.setattr(mcp_discovery, "sync_server", _sync)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: object())
    impl = getattr(tenancy.announce_mcp_tools_changed, "__wrapped__", tenancy.announce_mcp_tools_changed)
    data = AnnounceMcpToolsChangedData(tenant_id="acme", service_id="weather")

    ds.set_current_stamp(ACME_SEAT)
    assert impl(data=data, motet=_motet("acme")) == {"tenant_id": "acme", "service_id": "weather", "signals": 1,
                                                     "discovery": "published"}
    assert announced == [("acme", ["weather"], []), "sync"] and synced == [("acme", "weather")]
    # The tool search could not be written: the workers were told all the same, and the answer says so.
    assert impl(data=data, motet=_motet("acme"))["discovery"] == "failed: RuntimeError"
    del announced[1:]

    # A worker of another tenant, whatever envelope it sends under.
    ds.set_current_stamp(DispatchStamp(tenant_id="globex", seat_id="core_globex1", role="worker"))
    for envelope in ("acme", "globex"):
        with pytest.raises(PermissionError):
            impl(data=data, motet=_motet(envelope))
    # A seat of the tenant that is not a worker.
    ds.set_current_stamp(ACME_BUNDLE)
    with pytest.raises(PermissionError, match="worker seat"):
        impl(data=data, motet=_motet("acme"))
    # A server the tenant has not installed (another tenant's, or none at all).
    ds.set_current_stamp(ACME_SEAT)
    for service_id in ("crm", "nothing"):
        with pytest.raises(PermissionError, match="not installed"):
            impl(data=AnnounceMcpToolsChangedData(tenant_id="acme", service_id=service_id), motet=_motet("acme"))
    assert announced == [("acme", ["weather"], [])]

    # Platform work a worker seat may ask for, like the seat's ensure.
    assert "core.announce_mcp_tools_changed" in SEAT_REQUEST_COMMANDS
    assert component_of("core.announce_mcp_tools_changed") == PLATFORM
