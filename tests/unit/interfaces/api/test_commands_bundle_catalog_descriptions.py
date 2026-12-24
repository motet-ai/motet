"""
Motet - Unit tests for bundle catalog command descriptions in commands API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Covers catalog-sourced ``description`` and ``data_schema`` on
    GET /api/v1/commands bundle rows, read from the command's descriptor in
    the catalog's ``hosted_descriptors``. A command without a descriptor is
    listed with no description; the function-discovery manifest is not
    consulted.

Dependencies:
    - pytest
    - motet.interfaces.api.v1.commands

Usage:
    pytest tests/unit/interfaces/api/test_commands_bundle_catalog_descriptions.py -q
"""

from __future__ import annotations

from typing import Any, Dict

from motet.interfaces.api.v1 import commands as commands_api


class _FakeRedis:
    """Records every key read so a test can pin that nothing else is consulted."""

    def __init__(self, catalogs: Dict[str, Dict[str, Any]]) -> None:
        self._catalogs = catalogs
        self.reads: list[str] = []

    def get(self, key: str) -> Any:
        self.reads.append(key)
        return None


def test_bundle_catalog_commands_include_stored_descriptions(monkeypatch) -> None:
    catalogs = {
        "hello-world": {
            "bundle_version": "abc",
            "targeting": {},
            "commands": ["hello-world.hello_world"],
            "hosted_descriptors": [
                {"kind": "command", "name": "hello-world.hello_world", "description": "Return a greeting message."},
                {"kind": "tool", "name": "hello-world.hello_world", "description": "A tool of the same name."},
            ],
        }
    }
    monkeypatch.setattr(
        "motet.core.bundles.bundle_catalog._list_all_catalogs",
        lambda _redis: catalogs,
    )
    items = commands_api._get_bundle_catalog_commands(_FakeRedis(catalogs))
    assert len(items) == 1
    assert items[0]["command_type"] == "hello-world.hello_world"
    assert items[0]["description"] == "Return a greeting message."
    assert items[0]["open_to"] == "members"  # a bundle's command: its targeting and install decide


def test_bundle_catalog_commands_include_stored_schemas(monkeypatch) -> None:
    schema = {
        "title": "HelloWorldData",
        "type": "object",
        "properties": {"name": {"type": "string"}},
    }
    catalogs = {
        "hello-world": {
            "bundle_version": "abc",
            "targeting": {},
            "commands": ["hello-world.hello_world"],
            "hosted_descriptors": [{"kind": "command", "name": "hello-world.hello_world",
                                    "description": "Return a greeting message.", "schema": schema}],
        }
    }
    monkeypatch.setattr(
        "motet.core.bundles.bundle_catalog._list_all_catalogs",
        lambda _redis: catalogs,
    )
    items = commands_api._get_bundle_catalog_commands(_FakeRedis(catalogs))
    assert items[0]["data_schema"] == schema


def test_bundle_catalog_commands_without_descriptions_have_none(monkeypatch) -> None:
    catalogs = {
        "memo": {
            "bundle_version": "def",
            "targeting": {},
            "commands": ["memo.health_check"],
        }
    }
    monkeypatch.setattr(
        "motet.core.bundles.bundle_catalog._list_all_catalogs",
        lambda _redis: catalogs,
    )
    redis = _FakeRedis(catalogs)
    items = commands_api._get_bundle_catalog_commands(redis)
    assert items[0]["command_type"] == "memo.health_check"
    assert items[0]["description"] is None
    assert redis.reads == []
