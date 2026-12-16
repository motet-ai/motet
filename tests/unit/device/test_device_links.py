"""
Motet - Device links tests: the broker side of every device link

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    Real ``DeviceRuntime`` devices and a ``DeviceLinks`` broker meet through
    a relay on localhost. A call runs on the principal's device; the device
    a call names, then the conversation's last device, then the newest one
    takes it; another person's device never does; no device is an error at
    once, except that a call waits (within its deadline) for a device the
    relay holds that has not linked yet; a device with a key its record does not hold never links; a
    device past the calls it takes answers Busy; a broker that stops
    waiting cancels the call on the device.

Dependencies:
    - motet.core.devices.links: the broker side under test
    - motet.core.device_relay.server: the relay (authenticators faked)
    - motet_device.runtime: the devices
    - tests/unit/device/conftest.py: relay, device and auth fixtures

Usage:
    pytest tests/unit/device/test_device_links.py -q

Notes:
    - Plain TCP on 127.0.0.1.
"""

from __future__ import annotations

import asyncio
import shlex
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import pytest

from motet.core.device_relay.server import BrokerIdentity
from motet.core.devices.links import DeviceLinks, DeviceUnavailable
from motet.core.devices.registry import DeviceIdentity
from motet_device.config import DeviceConfig
from motet_device.runtime import DeviceRuntime
from motet_sdk.link import noise
from motet_sdk.link.device import E_BUSY, E_REFUSED, INTERFACE_VERSION
from motet_sdk.link.peer import LinkError
from tests.fixtures.device_exec import exec_config

BROKER_KEYS = noise.KeyPair.generate()
KEYS = {name: noise.KeyPair.generate() for name in ("dev_laptop", "dev_desktop", "dev_bob", "dev_stranger")}
OWNERS = {"dev_laptop": "alice", "dev_desktop": "alice", "dev_bob": "bob", "dev_stranger": "alice"}
ON_RECORD = {name: keys.public for name, keys in KEYS.items() if name != "dev_stranger"}


async def _device_key(device_id: str, principal_id: str) -> Optional[bytes]:
    return ON_RECORD.get(device_id)


# What the relays hold, as the broker reads it from presence (the attaching test sets it).
HELD: Dict[str, Set[str]] = {}
# Each conversation's last device, as the broker keeps it in presence.
LAST: Dict[str, str] = {}


async def _last_used(conversation_id: str) -> Optional[str]:
    return LAST.get(conversation_id)


async def _note_used(conversation_id: str, device_id: str) -> None:
    LAST[conversation_id] = device_id


async def _attaching(principal_id: str, linked: Set[str]) -> bool:
    return bool(HELD.get(principal_id, set()) - linked)


@pytest.fixture()
async def stack(start_relay: Any, start_device: Any, relay_auth: Any) -> Any:
    HELD.clear()
    LAST.clear()
    for device_id, owner in OWNERS.items():
        relay_auth.devices[f"tok_{device_id}"] = DeviceIdentity(device_id=device_id, tenant_id="acme",
                                                                principal_id=owner)
    relay_auth.brokers["sl_acme"] = BrokerIdentity(seat_id="", tenant_id="acme")
    relay = await start_relay()
    links = DeviceLinks(keys=BROKER_KEYS, device_key=_device_key,
                        relays=[lambda: asyncio.open_connection("127.0.0.1", relay.broker_port)], lease="sl_acme",
                        seat_id="broker_acme", attaching=_attaching, last_used=_last_used, note_used=_note_used)
    broker = asyncio.ensure_future(links.run())

    def start(device_id: str, config: DeviceConfig) -> DeviceRuntime:
        return start_device(relay, device_id, token=f"tok_{device_id}", keys=KEYS[device_id],
                            broker_public=BROKER_KEYS.public, config=config)

    yield links, start
    links.stop()
    broker.cancel()


async def test_a_call_runs_on_the_principals_device(stack: Any, tmp_path: Path, until: Any) -> None:
    links, start_device = stack
    (tmp_path / "notes.md").write_text("from the laptop", encoding="utf-8")
    start_device("dev_laptop", DeviceConfig(folders=(tmp_path,)))
    await until(lambda: links.devices("alice"))
    [laptop] = links.devices("alice")
    assert "device_file_read" in laptop.tools and laptop.folders == [str(tmp_path.resolve())]
    answer = await links.call(principal_id="alice", tool="device_file_read", args={"path": str(tmp_path / "notes.md")},
                              deadline=10)
    assert answer["content"] == b"from the laptop"


async def test_named_then_last_used_then_newest_device_takes_the_call(stack: Any, tmp_path: Path, until: Any) -> None:
    links, start_device = stack
    laptop_dir, desktop_dir = tmp_path / "laptop", tmp_path / "desktop"
    for folder in (laptop_dir, desktop_dir):
        folder.mkdir()
        (folder / "who.txt").write_text(folder.name, encoding="utf-8")
    start_device("dev_laptop", DeviceConfig(folders=(laptop_dir,)))
    await until(lambda: len(links.devices("alice")) == 1)
    start_device("dev_desktop", DeviceConfig(folders=(desktop_dir,)))
    await until(lambda: len(links.devices("alice")) == 2)

    async def who(**kwargs: Any) -> str:
        # Only the laptop may read its own folder; the desktop refuses the path.
        tool_args = {"path": str(laptop_dir / "who.txt")}
        try:
            await links.call(principal_id="alice", tool="device_file_read", args=tool_args, deadline=10, **kwargs)
        except LinkError as exc:
            assert exc.name == E_REFUSED
            return "desktop"
        return "laptop"

    assert await who() == "desktop"  # the newest
    assert await who(device_id="dev_laptop", conversation_id="c1") == "laptop"  # named
    assert await who(conversation_id="c1") == "laptop"  # the conversation's last device
    assert await who(conversation_id="c2") == "desktop"


async def test_no_device_and_another_persons_device_are_errors_at_once(stack: Any, tmp_path: Path, until: Any) -> None:
    links, start_device = stack
    start_device("dev_laptop", DeviceConfig(folders=(tmp_path,)))
    await until(lambda: links.devices("alice"))
    with pytest.raises(DeviceUnavailable, match="no connected device of bob"):
        await links.call(principal_id="bob", tool="device_file_read", args={"path": "/x"})
    with pytest.raises(DeviceUnavailable, match="not connected"):
        await links.call(principal_id="bob", tool="device_file_read", args={"path": "/x"}, device_id="dev_laptop")
    with pytest.raises(DeviceUnavailable, match="does not offer device_shell"):
        await links.call(principal_id="alice", tool="device_shell", args={"command": "true"}, device_id="dev_laptop")


async def test_a_device_on_another_interface_version_is_refused_with_the_cause(
    start_relay: Any, start_device: Any, relay_auth: Any, tmp_path: Path, until: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    relay_auth.devices["tok_dev_laptop"] = DeviceIdentity(device_id="dev_laptop", tenant_id="acme", principal_id="alice")
    relay_auth.brokers["sl_acme"] = BrokerIdentity(seat_id="", tenant_id="acme")
    relay = await start_relay()
    refused: List[Tuple[str, str, str]] = []

    async def on_refused(device_id: str, principal_id: str, reason: str) -> None:
        refused.append((device_id, principal_id, reason))

    links = DeviceLinks(keys=BROKER_KEYS, device_key=_device_key, lease="sl_acme", seat_id="broker_acme",
                        relays=[lambda: asyncio.open_connection("127.0.0.1", relay.broker_port)], on_refused=on_refused)
    broker = asyncio.ensure_future(links.run())
    try:
        monkeypatch.setattr("motet_device.runtime.INTERFACE_VERSION", INTERFACE_VERSION - 1)  # an older motet-device
        start_device(relay, "dev_laptop", token="tok_dev_laptop", keys=KEYS["dev_laptop"],
                     broker_public=BROKER_KEYS.public, config=DeviceConfig(folders=(tmp_path,)))
        await until(lambda: refused)
        [(device_id, principal_id, reason)] = refused
        assert (device_id, principal_id) == ("dev_laptop", "alice") and not links.devices("alice")
        assert reason.endswith(f"speaks device interface {INTERFACE_VERSION - 1} and this broker serves version "
                               f"{INTERFACE_VERSION}"), reason
    finally:
        links.stop()
        broker.cancel()


async def test_a_call_waits_for_a_device_the_relay_holds_that_has_not_linked_yet(
    stack: Any, tmp_path: Path, until: Any
) -> None:
    links, start_device = stack
    (tmp_path / "notes.md").write_text("after the wake", encoding="utf-8")
    HELD["alice"] = {"dev_laptop"}  # the relay holds it; the broker has just woken
    call = asyncio.ensure_future(links.call(principal_id="alice", tool="device_file_read",
                                            args={"path": str(tmp_path / "notes.md")}, deadline=10))
    await asyncio.sleep(0.2)
    assert not call.done()
    start_device("dev_laptop", DeviceConfig(folders=(tmp_path,)))
    assert (await asyncio.wait_for(call, 10))["content"] == b"after the wake"
    with pytest.raises(DeviceUnavailable):  # bob's relays hold nothing: at once, never a wait
        await asyncio.wait_for(links.call(principal_id="bob", tool="device_file_read", args={"path": "/x"}), 1)


async def test_a_call_waits_no_longer_than_its_deadline(stack: Any) -> None:
    links, _start = stack
    HELD["alice"] = {"dev_laptop"}  # held, but it never links
    started = asyncio.get_running_loop().time()
    with pytest.raises(DeviceUnavailable):
        await links.call(principal_id="alice", tool="device_file_read", args={"path": "/x"}, deadline=0.3)
    assert asyncio.get_running_loop().time() - started < 2


async def test_a_device_whose_key_is_not_on_record_never_links(stack: Any, tmp_path: Path, until: Any) -> None:
    links, start_device = stack
    start_device("dev_stranger", DeviceConfig(folders=(tmp_path,)))
    start_device("dev_bob", DeviceConfig(folders=(tmp_path,)))
    await until(lambda: links.devices("bob"))
    await asyncio.sleep(0.2)
    assert [d.device_id for d in links.devices()] == ["dev_bob"]


async def test_a_device_past_its_calls_answers_busy_and_a_broker_that_stops_waiting_cancels(
        stack: Any, tmp_path: Path, until: Any) -> None:
    links, start_device = stack
    runtime = start_device("dev_laptop", exec_config(folders=(tmp_path,), max_calls=1))
    await until(lambda: links.devices("alice"))
    slow = {"command": shlex.join([sys.executable, "-c", "import time; time.sleep(30)"]), "cwd": str(tmp_path)}
    first = asyncio.ensure_future(links.call(principal_id="alice", tool="device_shell", args=slow, deadline=30))
    await until(lambda: runtime._calls)
    with pytest.raises(LinkError) as busy:
        await links.call(principal_id="alice", tool="device_shell", args=slow, deadline=30)
    assert busy.value.name == E_BUSY
    first.cancel()
    await until(lambda: not runtime._calls)
