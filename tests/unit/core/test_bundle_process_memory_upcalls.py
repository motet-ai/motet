"""
Motet - Bundle process memory upcalls (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-13

Description:
    The memory upcalls of the bundle process interface as the interface
    schema and the seat's ``CallServicer`` serve them: ``memory.store``
    takes the fact's text and fields (``kind``, ``subject``, ``source``,
    ``entities``, ``confidence``, ``pinned``, ``evidence_span``) and refuses
    ``admin`` and the old ``content`` / ``type`` / ``tags``;
    ``memory.recall`` takes ``query``, ``limit`` and ``include_superseded``;
    ``memory.forget`` takes ``memory_ids``, ``description`` and
    ``subject``. There is no ``memory.tag``. The servicer passes each
    upcall to ``motet.memory`` as the helper takes it and answers with the
    helper's public models, which the interface's result schemas accept.

Dependencies:
    - motet_sdk.process.interface: the interface schema and its validator
    - motet_sdk.permissions: upcall_refusal (what a seat refuses by manifest)
    - motet.core.bundles.process.servicer: CallServicer

Usage:
    pytest tests/unit/core/test_bundle_process_memory_upcalls.py -q

Notes:
    - The servicer runs ``_serve`` against a context whose ``memory`` is a
      Mock; with no running bundle the manifest check passes.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from motet_sdk.models import Fact, FactRef, ForgetResult, StoreResult
from motet_sdk.process.interface import interface, validate_params, validate_result

LISBON = Fact(id="m1", text="You live in Lisbon", kind="profile", subject="home city", source="user_stated",
              owner="you", status="current", valid_from=datetime(2026, 5, 1, tzinfo=timezone.utc), relevance=0.8)


def test_the_interface_has_store_recall_forget_and_no_tag() -> None:
    memory = sorted(name for name in interface().upcalls() if name.startswith("memory."))
    assert memory == ["memory.forget", "memory.recall", "memory.store"]


def test_memory_store_params_are_the_facts_fields() -> None:
    assert validate_params("memory.store", {
        "call": "c1", "text": "You live in Lisbon", "kind": "profile", "subject": "home city",
        "source": "user_stated", "entities": ["Lisbon"], "confidence": 1.0, "pinned": True,
        "evidence_span": "I moved to Lisbon",
    }) == []
    assert validate_params("memory.store", {"call": "c1", "text": "x", "source": "admin"})
    assert validate_params("memory.store", {"call": "c1", "text": "x", "kind": "gossip"})
    for old in ({"content": "x"}, {"text": "x", "type": "note"}, {"text": "x", "tags": ["a"]},
                {"text": "x", "metadata": {}}):
        assert validate_params("memory.store", {"call": "c1", **old}), old


def test_memory_recall_and_forget_params() -> None:
    assert validate_params("memory.recall", {"call": "c1", "query": "where", "limit": 3,
                                             "include_superseded": True}) == []
    assert validate_params("memory.recall", {"call": "c1"}) == []
    assert validate_params("memory.recall", {"call": "c1", "tags": ["a"]})
    assert validate_params("memory.forget", {"call": "c1", "memory_ids": ["m1"], "description": None,
                                             "subject": "home city"}) == []
    assert validate_params("memory.forget", {"call": "c1", "conversation_id": "conv-1"})
    assert validate_params("memory.forget", {"call": "c1", "filter_tag": "a"})


def test_a_read_only_bundle_may_recall_but_not_store_or_forget() -> None:
    from motet_sdk.permissions import parse_permissions, upcall_refusal

    declared, _ = parse_permissions({"permissions": {"memory": "read"}})
    assert upcall_refusal("sales", "memory.recall", {"call": "c1"}, permissions=declared) is None
    assert upcall_refusal("sales", "memory.store", {"call": "c1", "text": "x"}, permissions=declared)
    assert upcall_refusal("sales", "memory.forget", {"call": "c1", "memory_ids": ["m1"]}, permissions=declared)


@pytest.fixture
def servicer() -> SimpleNamespace:
    from motet.core.bundles.process.servicer import CallServicer

    memory = Mock()
    memory.store.return_value = StoreResult(id="m1", stored=True, status="current")
    memory.recall.return_value = [LISBON]
    memory.forget.return_value = ForgetResult(forgotten=[FactRef(id="m1", text="You live in Lisbon")])
    motet = SimpleNamespace(memory=memory, conversation_id="conv-1", principal_id="ada", tenant_id="acme")
    return SimpleNamespace(memory=memory, serve=CallServicer(motet, object(), "call-1")._serve)


def test_the_servicer_stores_a_fact_with_its_fields(servicer: SimpleNamespace) -> None:
    out = servicer.serve("memory.store", {"call": "c1", "text": "You live in Lisbon", "kind": "profile",
                                          "subject": "home city", "source": "user_stated", "pinned": None})
    assert out == {"result": {"id": "m1", "stored": True, "status": "current", "superseded": [],
                              "duplicate_of": None}}
    assert validate_result("memory.store", out) == []
    servicer.memory.store.assert_called_once_with("You live in Lisbon", kind="profile", subject="home city",
                                                  source="user_stated")


def test_the_servicer_recalls_and_forgets_as_the_helper_takes_them(servicer: SimpleNamespace) -> None:
    out = servicer.serve("memory.recall", {"call": "c1", "query": "where", "limit": 3, "include_superseded": True})
    assert out == {"facts": [LISBON.model_dump(mode="json")]}
    assert out["facts"][0]["valid_from"] == "2026-05-01T00:00:00Z"
    assert validate_result("memory.recall", out) == []
    servicer.memory.recall.assert_called_once_with("where", 3, include_superseded=True)

    servicer.serve("memory.recall", {"call": "c1"})
    servicer.memory.recall.assert_called_with("", 10, include_superseded=False)

    out = servicer.serve("memory.forget", {"call": "c1", "description": "where I live", "subject": "home city"})
    assert out == {"result": {"forgotten": [{"id": "m1", "text": "You live in Lisbon"}], "cascaded": [],
                              "candidates": []}}
    assert validate_result("memory.forget", out) == []
    servicer.memory.forget.assert_called_once_with(None, description="where I live", subject="home city")


def test_the_servicer_does_not_serve_memory_tag(servicer: SimpleNamespace) -> None:
    with pytest.raises(LookupError, match="memory.tag"):
        servicer.serve("memory.tag", {"call": "c1", "tags": ["a"], "memory_ids": ["m1"]})
    servicer.memory.tag.assert_not_called()


def test_the_servicer_passes_a_project_scope(servicer: SimpleNamespace) -> None:
    servicer.serve("memory.store", {"call": "c1", "text": "Our fiscal year starts in April", "scope": "project",
                                    "kind": "knowledge", "subject": "fiscal year start"})
    servicer.memory.store.assert_called_once_with("Our fiscal year starts in April", kind="knowledge",
                                                  subject="fiscal year start", scope="project")
    servicer.serve("memory.forget", {"call": "c1", "subject": "fiscal year start", "scope": "project"})
    servicer.memory.forget.assert_called_once_with(None, description=None, subject="fiscal year start",
                                                   scope="project")
    assert validate_params("memory.store", {"call": "c1", "text": "x", "scope": "everyone"}) != []
