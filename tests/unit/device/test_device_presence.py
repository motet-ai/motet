"""
Motet - Device presence tests: which device tools a turn shows a person

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    A person with no connected device sees no device tool; a connected
    device the broker has not described shows every device tool; a
    described one shows what it offers, and two devices show their union;
    another person's device shows nothing; an entry the relay stopped
    refreshing ages out; a device that went is gone at once. Tool lists,
    the ``tools_search`` filter and ``core.tool_call`` all ask the same
    record (``drop_unoffered_for`` the command context's person).

Dependencies:
    - motet.core.devices.presence: the record under test
    - tests.fixtures.memory_redis: MemoryRedis in place of Valkey

Usage:
    pytest tests/unit/device/test_device_presence.py -q

Notes:
    - The Valkey client is patched on the presence module.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from motet.core.devices import presence
from motet_sdk.link.device import DEVICE_LEAVES, device_tool_name
from tests.fixtures.memory_redis import MemoryRedis

ALICE_LAPTOP = SimpleNamespace(device_id="dev_laptop", tenant_id="acme", principal_id="alice")
ALICE_DESKTOP = SimpleNamespace(device_id="dev_desktop", tenant_id="acme", principal_id="alice")
BOB = SimpleNamespace(device_id="dev_bob", tenant_id="acme", principal_id="bob")


@pytest.fixture(autouse=True)
def redis(monkeypatch: pytest.MonkeyPatch) -> Any:
    fake = MemoryRedis()
    monkeypatch.setattr(presence, "_client", lambda: fake)
    return fake


def test_no_connected_device_shows_no_device_tool() -> None:
    assert presence.visible_device_tools("acme", "alice") == set()
    names = ["core.device_file_read", "core.http_get", "mcp.github.list"]
    assert presence.drop_unoffered(names, tenant_id="acme", principal_id="alice") == ["core.http_get", "mcp.github.list"]


def test_an_undescribed_device_shows_every_device_tool_and_described_ones_show_their_union() -> None:
    presence.mark_online([ALICE_LAPTOP], True)
    assert presence.visible_device_tools("acme", "alice") == {device_tool_name(leaf) for leaf in DEVICE_LEAVES}
    presence.write_described("acme", "dev_laptop", ["device_file_read", "device_file_write"])
    assert presence.visible_device_tools("acme", "alice") == {"core.device_file_read", "core.device_file_write"}
    presence.mark_online([ALICE_DESKTOP], True)
    presence.write_described("acme", "dev_desktop", ["device_shell"])
    assert presence.visible_device_tools("acme", "alice") == {"core.device_file_read", "core.device_file_write", "core.device_shell"}
    assert presence.visible_device_tools("acme", "bob") == set()


def test_a_device_that_went_or_stopped_being_refreshed_shows_nothing() -> None:
    presence.mark_online([ALICE_LAPTOP, BOB], True, now=1000.0)
    presence.write_described("acme", "dev_laptop", ["device_file_read"])
    presence.mark_online([ALICE_LAPTOP], False, now=1001.0)
    assert presence.visible_device_tools("acme", "alice", now=1001.0) == set()
    assert presence.visible_device_tools("acme", "bob", now=1000.0 + presence.ONLINE_FRESH_SECONDS - 1)
    assert presence.visible_device_tools("acme", "bob", now=1000.0 + presence.ONLINE_FRESH_SECONDS + 1) == set()
    # What a woken broker waits for: the devices a relay holds now.
    assert presence.online_devices("acme", "bob", now=1000.0) == ["dev_bob"]
    assert presence.online_devices("acme", "alice", now=1001.0) == []


def test_tool_lists_tools_search_and_tool_call_ask_the_same_record(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.mcp import user_tool_views

    motet = SimpleNamespace(tenant_id="acme", principal_id="alice")
    items = [{"name": "core.device_file_read"}, {"name": "core.http_get"}]
    assert user_tool_views.drop_tools_not_offered_to_user(items, motet) == [{"name": "core.http_get"}]
    presence.mark_online([ALICE_LAPTOP], True)
    presence.write_described("acme", "dev_laptop", ["device_file_read"])
    assert user_tool_views.drop_tools_not_offered_to_user(items, motet) == items
    assert presence.drop_unoffered_for(motet, ["core.device_shell", "core.device_file_read"]) == ["core.device_file_read"]


def test_a_search_keeps_one_note_in_place_of_the_device_tools_it_takes_out(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.mcp import user_tool_views

    motet = SimpleNamespace(tenant_id="acme", principal_id="alice")
    found = [{"name": "core.http_get", "schema": {}},
             {"name": "core.device_clipboard_read", "type": "tool", "similarity_score": 0.8, "description": "d", "schema": {}},
             {"name": "core.device_clipboard_write", "schema": {}},
             {"name": "core.device_file_read", "schema": {}}]
    # No device connected: the first device tool keeps its place as a note that says how to connect one.
    noted = user_tool_views.drop_tools_not_offered_to_user(found, motet, note_device=True)
    assert noted == [found[0], {"name": "core.device_clipboard_read", "type": "tool", "similarity_score": 0.8,
                                "unavailable": True, "note": presence.NOT_CONNECTED_NOTE}]
    assert "motet device connect" in presence.NOT_CONNECTED_NOTE and "motet device configure" in presence.NOT_SHARED_NOTE
    # A connected device that shares files only: the file tool is whole, the clipboard is noted as not shared.
    presence.mark_online([ALICE_LAPTOP], True)
    presence.write_described("acme", "dev_laptop", ["device_file_read"])
    noted = presence.note_unoffered(found, tenant_id="acme", principal_id="alice")
    assert [i["name"] for i in noted] == ["core.http_get", "core.device_clipboard_read", "core.device_file_read"]
    assert noted[1]["note"] == presence.NOT_SHARED_NOTE and "motet device configure" in noted[1]["note"]
    assert noted[2] == found[3]
    # Results with no device tool, and a device that offers them all, pass as they are.
    assert presence.note_unoffered(found[:1], tenant_id="acme", principal_id="alice") == found[:1]
    presence.write_described("acme", "dev_laptop", ["device_file_read", "device_clipboard_read", "device_clipboard_write"])
    assert presence.note_unoffered(found, tenant_id="acme", principal_id="alice") == found


def test_an_unreadable_record_shows_no_device_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> Any:
        raise ConnectionError("valkey down")

    monkeypatch.setattr(presence, "_client", broken)
    assert presence.drop_unoffered(["core.device_shell", "core.web_search"], tenant_id="acme", principal_id="alice") == ["core.web_search"]
    # A search notes nothing either: it cannot tell "not connected" from "unread".
    assert presence.note_unoffered([{"name": "core.device_shell"}, {"name": "core.web_search"}],
                                   tenant_id="acme", principal_id="alice") == [{"name": "core.web_search"}]


def test_an_organizations_online_devices_are_listed_by_person() -> None:
    import time

    presence.mark_online([ALICE_LAPTOP, ALICE_DESKTOP, BOB], True)
    presence.mark_online([SimpleNamespace(device_id="dev_g", tenant_id="globex", principal_id="gina")], True)
    presence.mark_online([SimpleNamespace(device_id="dev_old", tenant_id="acme", principal_id="carol")], True,
                         now=time.time() - presence.ONLINE_FRESH_SECONDS - 5)
    assert presence.online_in_tenant("acme") == {"alice": ["dev_desktop", "dev_laptop"], "bob": ["dev_bob"]}
    assert presence.online_in_tenant("") == {}


def test_a_refused_device_shows_no_tool_until_it_links_again_and_its_reason_is_kept() -> None:
    presence.mark_online([ALICE_LAPTOP], True)
    presence.write_described("acme", "dev_laptop", ["device_shell"])
    presence.write_refusal("acme", "dev_laptop", "its motet-device speaks device interface 1; update motet-device")
    assert presence.visible_device_tools("acme", "alice") == set()  # its last offers are not shown
    assert presence.refusals("acme", ["dev_laptop", "dev_desktop"]) == {
        "dev_laptop": "its motet-device speaks device interface 1; update motet-device"}
    presence.write_described("acme", "dev_laptop", ["device_shell"])  # updated: it linked and described itself
    assert presence.refusals("acme", ["dev_laptop"]) == {}
    assert presence.visible_device_tools("acme", "alice") == {"core.device_shell"}


def test_a_call_runs_on_the_named_device_else_the_conversations_last_else_the_newest() -> None:
    newest_first = ["dev_new", "dev_old"]
    assert presence.choose_device(newest_first, named="dev_old", last="dev_new") == "dev_old"
    assert presence.choose_device(newest_first, named="dev_gone", last=None) is None
    assert presence.choose_device(newest_first, named=None, last="dev_old") == "dev_old"
    assert presence.choose_device(newest_first, named=None, last="dev_gone") == "dev_new"
    assert presence.choose_device([], named=None, last=None) is None
