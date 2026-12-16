"""
Motet - Device broker tools tests: a device tool call from the broker seat's stub to a real device

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    A ``DeviceBroker`` (the broker seat's service) and a real
    ``DeviceRuntime`` meet through a relay on localhost. Each device tool's
    forwarding stub runs as ``core.tool_execution`` would call it, for the
    person in the command's context: the leaf runs on the device and the
    stub returns the observation (a text window, the bytes written, the
    matching lines, an exit code). A person with no device, a call with no
    person, a path outside the shared folders and a leaf error come back as
    tool errors. A command is held to the rules for the device the call
    chose: an organization's or the device's deny refuses it, one that asks
    the person runs only with their approval for those arguments in the
    task, and an escalation is refused while the device's
    ``exec_escalation`` is off. The broker takes its device-key lookup as an
    argument (here a fake of the registry's). The relay
    takes devices on its public port and broker seats on its broker port
    only. The broker key is read only by a device broker seat's lease.

Dependencies:
    - motet.core.devices.broker / tools: the broker service and the stubs
    - motet.core.device_relay.server: the relay (authenticators faked)
    - motet_device.runtime: the device
    - tests/unit/device/conftest.py: relay, device and auth fixtures
    - tests.fixtures.memory_redis: presence, rules and approvals in place of Valkey

Usage:
    pytest tests/unit/device/test_device_broker_tools.py -q

Notes:
    - The command context is patched (``get_motet_context``); the registry
      path through ``core.tool_execution`` runs in the Docker suite.
"""

from __future__ import annotations

import asyncio
import json
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from motet.core.device_relay.server import BrokerIdentity
from motet.core.devices import broker as broker_mod
from motet.core.devices.broker import DeviceBroker, relay_addresses
from motet.core.devices.registry import DeviceIdentity, rules_key
from motet.core.devices.tools import DEVICE_TOOL_SPECS, forwarding_stub
from motet.core.oversight import approvals
from motet.core.oversight.tool_policy import COMMAND_TOOL, Effect, ToolRule
from motet_sdk.link import noise
from motet_sdk.link.relay import RelayBrokerClient, RelayError
from tests.fixtures.device_exec import SANDBOX_PROBLEM, exec_config
from tests.fixtures.memory_redis import MemoryRedis

BROKER_KEYS = noise.KeyPair.generate()
DEVICE_KEYS = noise.KeyPair.generate()
TOOLS = {tool.leaf: tool for tool in DEVICE_TOOL_SPECS}


async def _device_key(device_id: str, principal_id: str) -> Optional[bytes]:
    return DEVICE_KEYS.public if (device_id, principal_id) == ("dev_alice", "alice") else None


ORG_RULES: list = []


def _person_rule(redis: MemoryRedis, pattern: str, effect: str) -> None:
    redis.hset(rules_key("acme", "dev_alice"), pattern, json.dumps({"pattern": pattern, "effect": effect}))


@pytest.fixture()
async def device(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start_relay: Any, start_device: Any,
                 relay_auth: Any, until: Any) -> Any:
    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: redis)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *a, **k: redis)
    ORG_RULES.clear()
    monkeypatch.setattr("motet.core.oversight.tool_policy.tenant_rules", lambda tenant_id, **kw: list(ORG_RULES))
    if SANDBOX_PROBLEM is not None:  # unsandboxed here: a command asks by default, so this person allows them all
        _person_rule(redis, "*", "allow")
    relay_auth.devices["ld_alice"] = DeviceIdentity(device_id="dev_alice", tenant_id="acme", principal_id="alice")
    relay_auth.brokers["sl_acme"] = BrokerIdentity(seat_id="broker_acme", tenant_id="acme")
    relay = await start_relay()
    broker = DeviceBroker(tenant_id="acme", seat_id="broker_acme", lease="sl_acme", keys=BROKER_KEYS,
                          relays=[("127.0.0.1", relay.broker_port)], device_key=_device_key)
    broker.start()
    monkeypatch.setattr(broker_mod, "_BROKER", broker)
    caller = {"principal_id": "alice", "conversation_id": "c1", "tenant_id": "acme", "task_id": "task_1",
              "project_id": "default"}
    monkeypatch.setattr("motet.core.commands.decorator.get_motet_context", lambda: SimpleNamespace(**caller))
    shared = tmp_path / "shared"
    shared.mkdir()
    start_device(relay, "dev_alice", token="ld_alice", keys=DEVICE_KEYS, broker_public=BROKER_KEYS.public,
                 config=exec_config(folders=(shared,)))
    await until(lambda: broker.links.devices("alice"))
    yield SimpleNamespace(shared=shared, caller=caller, relay=relay, redis=redis)
    await broker.stop()


async def _run(leaf: str, params: Dict[str, Any]) -> Dict[str, Any]:
    return await forwarding_stub(TOOLS[leaf])(params)


async def test_file_tools_run_on_the_device_and_return_observations(device: Any) -> None:
    notes = device.shared / "notes.md"
    written = await _run("device_file_write", {"path": str(notes), "content": "alpha\nbeta\n"})
    assert written == {"path": str(notes.resolve()), "bytes_written": 11, "mode": "overwrite"}
    read = await _run("device_file_read", {"path": str(notes), "max_chars": 3})
    assert read["text"].startswith("alp") and read["truncated"] and read["size"] == 11
    edited = await _run("device_file_edit", {"path": str(notes), "old_string": "a", "new_string": "A", "replace_all": True})
    assert edited["replacements"] == 3 and notes.read_text() == "AlphA\nbetA\n"
    found = await _run("device_file_search", {"root": str(device.shared), "pattern": "*.md"})
    assert found["count"] == 1 and found["paths"][0].endswith("notes.md")
    grep = await _run("device_file_grep", {"root": str(device.shared), "regex": "bet"})
    assert grep["count"] == 1 and grep["text"].endswith(":2: betA")


async def test_device_shell_runs_in_a_shared_folder(device: Any) -> None:
    out = await _run("device_shell", {"command": shlex.join([sys.executable, "-c", "import os; print(os.getcwd())"]),
                                   "cwd": str(device.shared)})
    assert out["exit_code"] == 0 and out["stdout"].strip() == str(device.shared.resolve())


def _org(effect: Effect, command: str) -> None:
    ORG_RULES.append(ToolRule(rule_id=f"r{len(ORG_RULES)}", tenant_id="acme", tool=COMMAND_TOOL, effect=effect,
                              command=command))


async def test_an_organization_deny_is_refused_whatever_the_persons_rules_say(device: Any) -> None:
    _org(Effect.DENY, "git push *")
    _person_rule(device.redis, "git push *", "allow")
    out = await _run("device_shell", {"command": "git status && git push origin main"})
    assert out["status"] == "error" and "organization's tool policy does not allow 'git push origin main'" in out["error"]


async def test_a_command_that_asks_runs_only_with_the_persons_approval_for_it_in_this_task(device: Any) -> None:
    _person_rule(device.redis, "echo *", "ask")
    params = {"command": "echo approved"}
    refused = await _run("device_shell", params)
    assert refused["status"] == "error" and "needs their approval" in refused["error"]
    device.redis.set(approvals.decided_key("acme", "task_1"), json.dumps([{
        "tool_name": COMMAND_TOOL, "arguments_hash": approvals.approval_arguments_hash(COMMAND_TOOL, params),
        "approval_id": "ap_1"}]))
    ran = await _run("device_shell", params)
    assert ran["exit_code"] == 0 and ran["stdout"].strip() == "approved"
    other = await _run("device_shell", {"command": "echo something else"})
    assert other["status"] == "error" and "needs their approval" in other["error"]


async def test_an_escalation_is_refused_while_the_device_turns_escalation_off(device: Any) -> None:
    out = await _run("device_shell", {"command": "docker ps", "escalate": True, "reason": "docker needs its socket"})
    assert out["status"] == "error" and "exec_escalation is off" in out["error"]


async def test_refusals_and_absent_devices_are_tool_errors(device: Any, tmp_path: Path) -> None:
    outside = await _run("device_file_read", {"path": str(tmp_path / "secret.txt")})
    assert outside["status"] == "error" and outside["error"].startswith("Refused")
    no_clipboard = await _run("device_clipboard_read", {})
    assert "does not offer clipboard_read" in no_clipboard["error"] or "no connected device" in no_clipboard["error"]
    device.caller["principal_id"] = "bob"
    nobody = await _run("device_file_read", {"path": str(device.shared / "x")})
    assert "no connected device of bob" in nobody["error"]
    device.caller["principal_id"] = ""
    no_person = await _run("device_file_read", {"path": str(device.shared / "x")})
    assert no_person["status"] == "error" and "carries no principal" in no_person["error"]


async def test_the_relay_takes_devices_and_brokers_on_their_own_ports(device: Any, dial_device: Any) -> None:
    on_public = RelayBrokerClient(lambda: asyncio.open_connection("127.0.0.1", device.relay.port), lease="sl_acme",
                                  seat_id="broker_other")
    with pytest.raises(RelayError, match="does not take that hello"):
        async for _ in on_public.channels():
            pass
    on_broker_port = dial_device(device.relay, "dev_alice", "ld_alice", port=device.relay.broker_port)
    with pytest.raises(RelayError, match="does not take that hello"):
        await on_broker_port.attached()


def test_relay_addresses_parse_host_and_port() -> None:
    assert relay_addresses("device-relay:6394, 10.0.0.2:6394") == [("device-relay", 6394), ("10.0.0.2", 6394)]
    assert relay_addresses("") == []
    with pytest.raises(ValueError, match="MOTET_DEVICE_RELAYS entry 'device-relay' is not host:port"):
        relay_addresses("device-relay")


def test_every_worker_holds_the_schemas_and_only_the_broker_forwards() -> None:
    from motet.core.devices.tools import DEVICE_TOOL_SPECS, register_device_tools
    from motet.core.tools.registry import ToolRegistry
    from motet.core.workers.components import DEVICE_TOOLS as DEVICE_COMPONENT
    from motet_sdk.link.device import DEVICE_LEAVES, DEVICE_TOOL_NAMES, device_tool_name

    assert DEVICE_COMPONENT == DEVICE_TOOL_NAMES == {device_tool_name(leaf) for leaf in DEVICE_LEAVES}
    assert {tool.name for tool in DEVICE_TOOL_SPECS} == DEVICE_TOOL_NAMES
    elsewhere = ToolRegistry()
    register_device_tools(elsewhere)
    refused = elsewhere.get("core.device_file_read").func({"path": "/x"})
    assert refused["status"] == "error" and "device broker seat" in refused["error"]
    broker = ToolRegistry()
    register_device_tools(broker, forward=True)
    assert asyncio.iscoroutinefunction(broker.get("core.device_file_read").func)


async def test_a_refused_device_is_not_waited_for_and_a_call_names_why(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.devices import presence
    from motet.core.devices.links import DeviceUnavailable
    from tests.fixtures.memory_redis import MemoryRedis

    fake = MemoryRedis()
    monkeypatch.setattr(presence, "_client", lambda: fake)
    broker = DeviceBroker(tenant_id="acme", seat_id="broker_acme", lease="sl_acme", keys=BROKER_KEYS, relays=[],
                          device_key=_device_key)
    presence.mark_online([SimpleNamespace(device_id="dev_old", tenant_id="acme", principal_id="alice")], True)
    assert await broker._attaching("alice", set())  # online and not linked yet: worth waiting for
    await broker._record_refusal("dev_old", "alice", "its motet-device speaks device interface 1; update motet-device")
    assert not await broker._attaching("alice", set())  # refused: it will not link until it is updated

    async def nobody(**kwargs: Any) -> Dict[str, Any]:
        raise DeviceUnavailable("no connected device of alice offers device_shell")

    monkeypatch.setattr(broker.links, "call", nobody)
    with pytest.raises(DeviceUnavailable, match="device 'dev_old' was refused: .*update motet-device"):
        await broker.call(principal_id="alice", tool="device_shell", args={"command": "true"})


async def test_the_broker_writes_a_conversations_device_only_when_it_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.devices import presence

    writes: List[Any] = []
    monkeypatch.setattr(presence, "note_used", lambda tenant_id, conversation_id, device_id: writes.append(
        (conversation_id, device_id)))
    broker = DeviceBroker(tenant_id="acme", seat_id="broker_acme", lease="sl_acme", keys=BROKER_KEYS, relays=[],
                          device_key=_device_key)
    for device_id in ("dev_a", "dev_a", "dev_b", "dev_a"):
        await broker._note_used("c1", device_id)
    await broker._note_used("c2", "dev_a")
    assert writes == [("c1", "dev_a"), ("c1", "dev_b"), ("c1", "dev_a"), ("c2", "dev_a")]
