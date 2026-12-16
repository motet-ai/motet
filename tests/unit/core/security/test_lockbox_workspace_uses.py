"""
Motet - Lockbox Workspace Use Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    The use records of the agent's own code in a workspace. A chat, one of
    the person's own workspaces and "all my chats" are consumers of a
    person's entry, each allowed in one project; such a use carries an
    access level that starts at ``read`` and that switching the use on or
    off never changes. One workspace's use is found in layers: an own
    workspace by its own record alone, a chat by its own record when it
    has one (switched off included) and by the default for all chats
    otherwise. A consumer that is gone has its records forgotten, every
    entry and project at once, for that person only.

Dependencies:
    - motet.core.security.lockbox_uses
    - tests.fixtures.memory_redis: the store

Usage:
    pytest tests/unit/core/security/test_lockbox_workspace_uses.py -q
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from motet.core.security import lockbox_uses as uses
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

CHAT, OTHER_CHAT, OWN = "conversation:c1", "conversation:c2", "workspace:ws-notes"


@pytest.fixture
def redis() -> MemoryRedis:
    return MemoryRedis()


def _set(redis: MemoryRedis, consumer: str, *, project: str = "research", principal: str = "ada", **kw):
    return uses.set_use("acme", "github", project, principal, consumer, redis=redis, **kw)


def _found(redis: MemoryRedis, *, project: str = "research", principal: str = "ada", **kw):
    return uses.workspace_use("acme", "github", project, principal, redis=redis, **kw)


def test_the_consumer_ids_name_what_they_are() -> None:
    assert uses.conversation_consumer(" c1 ") == CHAT and uses.consumer_conversation(CHAT) == "c1"
    assert uses.workspace_consumer("ws-notes") == OWN and uses.consumer_workspace(OWN) == "ws-notes"
    assert uses.consumer_conversation(OWN) == "" and uses.consumer_workspace("mcp:github") == ""
    for consumer in (CHAT, OWN, uses.ALL_CONVERSATIONS_CONSUMER):
        assert uses.is_workspace_code(consumer)
    for consumer in ("mcp:github", "bundle:crm-tools", "conversation:", "workspace:", "conversationsx", ""):
        assert not uses.is_workspace_code(consumer)


def test_one_rule_names_a_conversation_workspaces_consumer_its_place_and_its_level() -> None:
    # One of the person's own workspaces is its own consumer, whatever chat it is used from.
    assert uses.code_consumer(conversation_id="c1") == CHAT
    assert uses.code_consumer(conversation_id="c1", workspace_id="ws-notes") == OWN
    assert uses.code_place(CHAT) == "this chat" and uses.code_place(OWN) == "this workspace"
    assert uses.level_words("read") == "read only" and uses.level_words("write") == "read and write"
    assert uses.level_words("") == "read only"
    # The levels are the SDK's, which the workspace's proxy enforces: one definition.
    from motet_sdk import entry_rules

    assert (uses.ACCESS_READ, uses.ACCESS_WRITE, uses.ACCESS_LEVELS) == (
        entry_rules.ACCESS_READ, entry_rules.ACCESS_WRITE, entry_rules.ACCESS_LEVELS)


def test_the_codes_access_is_the_chats_the_defaults_or_the_workspaces(redis: MemoryRedis) -> None:
    def access(consumer: str):
        return uses.code_access("acme", "github", "research", "ada", consumer, redis=redis)

    assert access(CHAT) is None and access(OWN) is None and access(uses.ALL_CONVERSATIONS_CONSUMER) is None
    _set(redis, uses.ALL_CONVERSATIONS_CONSUMER)
    assert access(uses.ALL_CONVERSATIONS_CONSUMER) == "read" and access(CHAT) == "read"
    assert access(OWN) is None  # the default never covers one of the person's own workspaces
    _set(redis, CHAT, on=False)
    assert access(CHAT) is None  # a chat switched off stays off under the default
    _set(redis, OWN)
    assert access(OWN) == "read" and access("mcp:github") is None


def test_a_workspaces_use_starts_at_read_and_a_switch_never_changes_its_level(redis: MemoryRedis) -> None:
    first = _set(redis, CHAT)
    assert (first["on"], first["access"]) == (True, "read")
    assert _set(redis, CHAT, access="write")["access"] == "write"
    # Switched off and on again, it is still the level the person chose, and still when they first allowed it.
    off = _set(redis, CHAT, on=False)
    back = _set(redis, CHAT)
    assert (off["on"], off["access"], back["on"], back["access"]) == (False, "write", True, "write")
    assert back["since"] == first["since"]
    assert _set(redis, CHAT, access="read")["access"] == "read"
    with pytest.raises(ValueError, match="access is one of read, write"):
        _set(redis, CHAT, access="admin")
    # A server's or a bundle's use has no level: its code holds the value and its calls pass no proxy.
    assert "access" not in _set(redis, "mcp:github") and "access" not in _set(redis, "bundle:crm-tools", access="write")
    listed = {use["consumer"]: use for use in uses.uses_of("acme", "github", "ada", redis=redis)}
    assert listed[CHAT]["access"] == "read" and "access" not in listed["mcp:github"]


def test_a_record_with_no_level_or_one_it_does_not_know_is_read() -> None:
    assert uses.access_of(None) == "read" and uses.access_of({}) == "read"
    assert uses.access_of({"access": "write"}) == "write" and uses.access_of({"access": "admin"}) == "read"


def test_a_chat_is_granted_by_its_own_use(redis: MemoryRedis) -> None:
    assert _found(redis, conversation_id="c1") is None
    _set(redis, CHAT, access="write")
    assert _found(redis, conversation_id="c1") == {"consumer": CHAT, "access": "write"}
    # Another chat, another project and another person have nothing.
    assert _found(redis, conversation_id="c2") is None
    assert _found(redis, conversation_id="c1", project="billing") is None
    assert _found(redis, conversation_id="c1", principal="bob") is None
    _set(redis, CHAT, on=False)
    assert _found(redis, conversation_id="c1") is None
    assert _found(redis) is None  # no chat and no workspace named: nothing to grant


def test_the_default_covers_every_chat_but_one_switched_off(redis: MemoryRedis) -> None:
    _set(redis, uses.ALL_CONVERSATIONS_CONSUMER)
    assert _found(redis, conversation_id="c1") == {"consumer": "conversations", "access": "read"}
    assert _found(redis, conversation_id="c-new") == {"consumer": "conversations", "access": "read"}
    # One chat's own use wins over the default: its own level, or off.
    _set(redis, CHAT, access="write")
    assert _found(redis, conversation_id="c1") == {"consumer": CHAT, "access": "write"}
    _set(redis, OTHER_CHAT, on=False)
    assert _found(redis, conversation_id="c2") is None
    assert _found(redis, conversation_id="c3") == {"consumer": "conversations", "access": "read"}
    # The default switched off leaves only the chats granted on their own.
    _set(redis, uses.ALL_CONVERSATIONS_CONSUMER, on=False)
    assert _found(redis, conversation_id="c3") is None and _found(redis, conversation_id="c1") is not None


def test_the_use_for_all_chats_is_read_only_and_one_chat_is_raised_on_its_own(redis: MemoryRedis) -> None:
    import json

    with pytest.raises(ValueError, match="The use for all your chats is read only"):
        _set(redis, uses.ALL_CONVERSATIONS_CONSUMER, access="write")
    assert uses.uses_of("acme", "github", "ada", redis=redis) == []  # nothing stored by the refusal
    stored = _set(redis, uses.ALL_CONVERSATIONS_CONSUMER, access="read")
    assert stored["access"] == "read"
    # A record stored at write before the rule is read as read only everywhere: the grant, the listing, the level.
    field = next(iter(redis.hgetall(uses._key("acme"))))
    redis.hset(uses._key("acme"), field, json.dumps({**stored, "access": "write"}))
    assert _found(redis, conversation_id="c1") == {"consumer": "conversations", "access": "read"}
    assert uses.code_access("acme", "github", "research", "ada", uses.ALL_CONVERSATIONS_CONSUMER, redis=redis) == "read"
    assert [use["access"] for use in uses.uses_of("acme", "github", "ada", redis=redis)] == ["read"]
    # Switching it off and on keeps it read only.
    assert _set(redis, uses.ALL_CONVERSATIONS_CONSUMER, on=False)["access"] == "read"
    # One chat is given read and write on its own: its own record wins over the default.
    _set(redis, CHAT, access="write")
    assert _found(redis, conversation_id="c1") == {"consumer": CHAT, "access": "write"}
    assert _found(redis, conversation_id="c2") is None


def test_one_of_the_persons_own_workspaces_is_granted_on_the_workspace_alone(redis: MemoryRedis) -> None:
    # Neither the chat it is attached to nor the default grants it: the proxy holds a credential per workspace.
    _set(redis, CHAT, access="write")
    _set(redis, uses.ALL_CONVERSATIONS_CONSUMER)
    assert _found(redis, conversation_id="c1", workspace_id="ws-notes") is None
    _set(redis, OWN)
    assert _found(redis, conversation_id="c1", workspace_id="ws-notes") == {"consumer": OWN, "access": "read"}
    assert _found(redis, conversation_id="c2", workspace_id="ws-notes") == {"consumer": OWN, "access": "read"}
    assert _found(redis, workspace_id="ws-other") is None


def test_consumers_that_are_gone_have_their_uses_forgotten_and_nothing_else(redis: MemoryRedis) -> None:
    for entry in ("github", "linear"):
        for project in ("research", "billing"):
            uses.set_use("acme", entry, project, "ada", CHAT, redis=redis)
    uses.set_use("acme", "github", "research", "ada", OTHER_CHAT, redis=redis)
    uses.set_use("acme", "github", "research", "ada", "mcp:github", redis=redis)
    uses.set_use("acme", "github", "research", "bob", CHAT, redis=redis)
    uses.set_use("acme", "github", "research", "ada", OWN, redis=redis)
    assert uses.forget_consumers("acme", [], redis=redis) == 0
    assert uses.forget_consumers("acme", [CHAT, OWN, "conversation:never"], redis=redis) == 6  # bob's with ada's
    assert uses.forget_consumers("acme", [CHAT], redis=redis) == 0
    left = {use["consumer"] for use in uses.uses_of("acme", "github", "ada", redis=redis)}
    assert left == {OTHER_CHAT, "mcp:github"}
    assert uses.record("acme", "github", "research", "bob", CHAT, redis=redis) is None
    with pytest.raises(ValueError):
        uses.forget_consumers("", [CHAT], redis=redis)


# ------------------------------------------------------------------ a skills bundle's two levels


def test_a_skills_bundles_use_carries_what_the_person_allowed_and_what_the_bundle_asked() -> None:
    redis = MemoryRedis()

    def _set(**kw: Any) -> Dict[str, Any]:
        return uses.set_use("acme", "github", "research", "ada", "bundle:gh-skills", redis=redis, **kw)

    # The person answers: both levels are stored.
    assert {k: v for k, v in _set(access="read", asked="write").items() if k != "since"} == {
        "allowed": True, "on": True, "access": "read", "asked": "write"}
    # A switch is not an answer: off and on again keep both.
    assert (_set(on=False)["access"], _set(on=False)["asked"], _set()["access"], _set()["asked"]) == (
        "read", "write", "read", "write")
    assert _set(access="write", asked="write")["access"] == "write"
    listed = uses.uses_of("acme", "github", "ada", redis=redis)
    assert [(u["consumer"], u["access"], u["asked"]) for u in listed] == [("bundle:gh-skills", "write", "write")]
    for bad in ({"access": "admin", "asked": "write"}, {"access": "read", "asked": "all"}):
        with pytest.raises(ValueError):
            _set(**bad)
    # A bundle's record that was never given what the bundle asked carries no level: a tools bundle's.
    tools = uses.set_use("acme", "github", "research", "ada", "bundle:crm-tools", access="write", redis=redis)
    assert "access" not in tools and "asked" not in tools
    assert "access" not in uses.uses_of("acme", "github", "ada", redis=redis)[1]


@pytest.mark.parametrize("record, declared, level, again", [
    # allowed at the declared level
    ({"access": "write", "asked": "write"}, "write", "write", False),
    ({"access": "read", "asked": "read"}, "read", "read", False),
    # the person held it to read against a declared write: read, and not asked again
    ({"access": "read", "asked": "write"}, "write", "read", False),
    # the version moved to read: the lower level, and nobody is asked
    ({"access": "write", "asked": "write"}, "read", "read", False),
    # the version moved from read to write: the person is asked again, and nothing is in force meanwhile
    ({"access": "read", "asked": "read"}, "write", None, True),
    # a record with no levels (never answered for one), or with one that is not a level
    ({}, "read", None, True),
    ({"access": "write"}, "write", None, True),
    ({"access": "all", "asked": "write"}, "write", None, False),
    # a level the version declares that is not one admits nothing
    ({"access": "write", "asked": "write"}, "admin", None, False),
])
def test_the_level_in_force_is_the_lower_of_the_declared_level_and_what_the_person_allowed(
        record: Dict[str, Any], declared: str, level: Any, again: bool) -> None:
    stored = {"allowed": True, "on": True, "since": 1.0, **record}
    assert uses.level_in_force(stored, declared) == level
    assert uses.asks_again(stored, declared) is again
    # Not allowed, switched off or absent: nothing is in force, whatever the levels.
    for dead in ({**stored, "on": False}, {**stored, "allowed": False}, None, {}):
        assert uses.level_in_force(dead, declared) is None
    assert uses.above("write", "read") and not uses.above("read", "write") and not uses.above("read", "read")
    assert not uses.above("admin", "read") and uses.above("read", None)


@pytest.mark.parametrize("record, declared, less", [
    ({"asked": "write"}, "read", True),
    ({"asked": "write"}, "write", False),
    ({"asked": "read"}, "write", False),  # asking for more is asks_again's
    ({"asked": "read"}, "read", False),
    ({}, "read", False),  # a record never answered for a level has nothing to lower
    ({"asked": "write"}, "admin", False),  # nor does a level that is not one lower it
    ({"asked": "write"}, "", False),
])
def test_a_version_asks_for_less_only_below_a_level_the_record_holds(
        record: Dict[str, Any], declared: str, less: bool) -> None:
    assert uses.asks_less(record, declared) is less
    assert uses.asks_less(None, "read") is False


def test_a_schedules_use_is_its_persons_approval_of_one_schedule_for_one_target(redis: MemoryRedis) -> None:
    assert uses.schedule_consumer("s1") == "schedule:s1" and uses.consumer_schedule("schedule:s1") == "s1"
    assert uses.consumer_schedule(CHAT) == "" and not uses.is_workspace_code("schedule:s1")

    def ask(schedule: str = "s1", target: str = "t1", project: str = "research", principal: str = "ada"):
        return uses.schedule_use("acme", "github", project, principal, schedule, target, redis=redis)

    assert ask() is None  # nobody approved it
    stored = _set(redis, "schedule:s1", target="t1")
    assert (stored["access"], stored["target"]) == ("read", "t1")  # it starts at read
    assert ask() == "read"
    # Only that schedule, for what it ran when the person approved it, for that person, in that project.
    assert ask(target="t2") is None and ask(target="") is None and ask(schedule="s2") is None
    assert ask(principal="ben") is None and ask(project="default") is None

    assert _set(redis, "schedule:s1", access="write")["target"] == "t1" and ask() == "write"
    off = _set(redis, "schedule:s1", on=False)
    assert (off["on"], off["access"], off["target"]) == (False, "write", "t1") and ask() is None
    _set(redis, "schedule:s1", on=True)
    assert ask() == "write"  # a switch keeps the level and the target

    # Approved again after what it runs changed: the new target, and no longer the old one.
    _set(redis, "schedule:s1", target="t2")
    assert ask(target="t2") == "write" and ask() is None

    [use] = uses.uses_of("acme", "github", "ada", redis=redis)
    assert (use["consumer"], use["access"], use["target"]) == ("schedule:s1", "write", "t2")
    # A listed use says what it was approved for, so a reader can tell one that no longer holds.
    assert uses.approval_changed(use, "t3") and not uses.approval_changed(use, "t2")
    # A deleted schedule's approvals go with it.
    assert uses.forget_consumers("acme", ["schedule:s1"], redis=redis) == 1 and ask(target="t2") is None


def test_an_approval_given_for_something_else_than_the_schedule_runs_now_has_changed(redis: MemoryRedis) -> None:
    """One rule for the fire and the screens: a record approves only the target it names."""
    stored = _set(redis, "schedule:s1", access="write", target="t1")
    assert not uses.approval_changed(stored, "t1") and not uses.approval_changed(stored, " t1 ")
    assert uses.approval_changed(stored, "t2") and uses.approval_changed(stored, "")
    # Switched off, it is still an approval of something else; one never given is not an approval at all.
    assert uses.approval_changed(_set(redis, "schedule:s1", on=False), "t2")
    assert not uses.approval_changed(None, "t2") and not uses.approval_changed({}, "t2")
    assert not uses.approval_changed({"allowed": False, "on": True, "target": "t1"}, "t2")
    # A record that names no target approves nothing a schedule runs.
    assert uses.approval_changed({"allowed": True, "on": True}, "t2")
    # What a fire is given follows the same rule: the changed approval is no level, switched on or not.
    _set(redis, "schedule:s1", on=True)
    assert uses.schedule_use("acme", "github", "research", "ada", "s1", "t2", redis=redis) is None
    assert uses.schedule_use("acme", "github", "research", "ada", "s1", "t1", redis=redis) == "write"
    # Only an approval moves the target; a switch or a level alone never does.
    assert _set(redis, "schedule:s1", access="read")["target"] == "t1"


def test_the_lower_of_two_levels_is_read_unless_both_are_write() -> None:
    assert uses.lower_level("write", "write") == "write"
    for level, other in (("read", "write"), ("write", "read"), ("read", "read"), ("write", None), ("admin", "write")):
        assert uses.lower_level(level, other) == "read", (level, other)


def test_a_deleted_schedule_takes_its_approvals_with_it(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from motet.core.orchestration.scheduling.manager import ScheduledCommandManager

    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: redis)
    rows = {"s1": SimpleNamespace(tenant_id="acme")}
    manager = ScheduledCommandManager.__new__(ScheduledCommandManager)
    manager.storage = SimpleNamespace(
        retrieve_schedule=lambda schedule_id, decrypt_sensitive=True, tenant_id=None: rows.get(schedule_id),
        delete_schedule=lambda schedule_id, tenant_id=None: rows.pop(schedule_id, None) is not None)
    _set(redis, "schedule:s1", target="t1")
    _set(redis, "schedule:s2", target="t1")
    _set(redis, CHAT)

    assert manager.delete_schedule("s-none") is False  # nothing deleted, nothing forgotten
    assert manager.delete_schedule("s1") is True
    assert uses.record("acme", "github", "research", "ada", "schedule:s1", redis=redis) is None
    assert uses.record("acme", "github", "research", "ada", "schedule:s2", redis=redis) is not None
    assert uses.record("acme", "github", "research", "ada", CHAT, redis=redis) is not None

    # A use record that cannot be reached does not undo the delete.
    rows["s2"] = SimpleNamespace(tenant_id="acme")

    def unreachable(*_a: object, **_k: object) -> object:
        raise ConnectionError("valkey is away")

    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", unreachable)
    assert manager.delete_schedule("s2") is True
