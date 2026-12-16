"""
Motet - SDK MemoryState and MockMotetContext.state tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    Unit tests for the SDK's in-memory ``motet.state``: that it satisfies the
    ``StateHelper`` Protocol, keeps the runtime's scopes apart, shares values
    between contexts given one ``MemoryState``, and refuses what the runtime
    refuses.

Dependencies:
    - motet_sdk: MockMotetContext, StateHelper
    - motet_sdk.testing: MemoryState

Usage:
    pytest tests/unit/sdk/test_mock_state.py -q

Notes:
    - The runtime helper's own tests are in
      tests/unit/core/commands/test_motet_state_helper.py; the two suites
      assert the same behaviour so a bundle test means what a worker does.
"""

from __future__ import annotations

import pytest

from motet_sdk import MockMotetContext, StateHelper
from motet_sdk.testing import MemoryState


def test_the_mock_has_state_by_default() -> None:
    motet = MockMotetContext()

    motet.state.set("plan", {"steps": [1, 2]}, scope="conversation")

    assert isinstance(motet.state, StateHelper)
    assert motet.state.get("plan", scope="conversation") == {"steps": [1, 2]}
    assert motet.state.get("plan") is None  # the project scope is another place
    assert motet.state.get("missing") is None


def test_the_runtime_helper_satisfies_the_protocol() -> None:
    from motet.core.commands.context.state import MotetStateHelper

    assert isinstance(MotetStateHelper.__new__(MotetStateHelper), StateHelper)


def test_contexts_that_share_a_store_keep_their_scopes_apart() -> None:
    store = MemoryState()
    sales = MockMotetContext(project_id="sales", principal_id="u1", conversation_id="c1", state=store)
    support = MockMotetContext(project_id="support", principal_id="u1", conversation_id="c2", state=store)

    sales.state.set("k", "sales")
    sales.state.set("k", "sales-user", scope="user")
    sales.state.set("k", "sales-conv", scope="conversation")
    sales.state.set("k", "everyone", scope="namespace")

    assert support.state.get("k") is None
    assert support.state.get("k", scope="user") is None
    assert support.state.get("k", scope="conversation") is None
    assert support.state.get("k", scope="namespace") == "everyone"
    assert sales.state.get("k") == "sales"


def test_keys_and_delete() -> None:
    state = MockMotetContext().state
    for name in ("docs:a", "docs:b", "issues:1"):
        state.set(name, 1, scope="namespace")

    assert state.keys(prefix="docs:", scope="namespace") == ["docs:a", "docs:b"]
    assert state.delete("docs:a", scope="namespace") is True
    assert state.delete("docs:a", scope="namespace") is False
    assert state.keys(scope="namespace") == ["docs:b", "issues:1"]


def test_if_absent_stores_once() -> None:
    state = MockMotetContext().state

    assert state.set("claim", "first", scope="namespace", if_absent=True) is True
    assert state.set("claim", "second", scope="namespace", if_absent=True) is False
    assert state.get("claim", scope="namespace") == "first"
    assert state.delete("claim", scope="namespace") is True
    assert state.set("claim", "second", scope="namespace", if_absent=True) is True


def test_an_expired_value_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    import motet_sdk.testing as testing

    now = [1000.0]
    monkeypatch.setattr(testing.time, "monotonic", lambda: now[0])
    state = MockMotetContext().state
    state.set("k", 1, ttl_seconds=60)

    now[0] += 59
    assert state.get("k") == 1
    now[0] += 2
    assert state.get("k") is None
    assert state.keys() == []


def test_it_refuses_what_the_runtime_refuses() -> None:
    state = MockMotetContext(conversation_id="").state

    with pytest.raises(ValueError, match="conversation_id"):
        state.set("k", 1, scope="conversation")
    with pytest.raises(ValueError, match="unknown state scope"):
        state.get("k", scope="tenant")
    with pytest.raises(ValueError, match="non-empty"):
        state.set("", 1)
    with pytest.raises(ValueError, match="positive"):
        state.set("k", 1, ttl_seconds=0)
    with pytest.raises(TypeError, match="JSON-serializable"):
        state.set("k", object())
