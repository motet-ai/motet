"""
Motet - Command Example Data Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    example_command_data, the example payload core.commands_list and
    core.command_describe show for a command: defaults as JSON-safe values
    (an enum default is its value), type placeholders for required fields
    (never the PydanticUndefined sentinel), an example message for message
    lists, and None for types it has no placeholder for, which
    core.command_describe drops.

Dependencies:
    - motet.core.tools.command_examples: example_command_data
    - motet.core.tools.builtin.command_describe: the described example
    - pydantic: the data classes the examples are drawn from

Usage:
    pytest tests/unit/core/tools/test_command_examples.py -q
"""

from __future__ import annotations

import json
from enum import Enum
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from pydantic import BaseModel, Field

from motet.core.tools.command_examples import example_command_data


class _Mode(Enum):
    FAST = "fast"


class _Data(BaseModel):
    query: str = Field(..., description="required")
    mode: _Mode = Field(default=_Mode.FAST)
    limit: int = 5
    verbose: bool
    count: int
    messages: List[Dict[str, Any]] = Field(default_factory=list)
    tags: List[str]
    options: Dict[str, Any]
    extra: Dict[str, Any] = Field(default_factory=dict)
    note: Optional[str]


def test_example_data_is_json_safe() -> None:
    example = example_command_data(_Data)
    assert example == {
        "query": "string_value",
        "mode": "fast",
        "limit": 5,
        "verbose": False,
        "count": 0,
        "messages": [{"role": "user", "content": "example message"}],
        "tags": [],
        "options": {},
        "extra": {},
        "note": None,
    }
    json.dumps(example)


def test_no_model_gives_an_empty_example() -> None:
    assert example_command_data(None) == {}
    assert example_command_data(object) == {}


def test_command_describe_drops_the_none_placeholders() -> None:
    from motet.core.tools.builtin import command_describe

    registration = SimpleNamespace(data_class=_Data, implementation_type=SimpleNamespace(value="decorator"),
                                   version="1", metadata={}, bundle_id=None, hot_loadable=False)
    with patch("motet.core.commands.command_type_registry.command_type_registry.get", return_value=registration):
        res = command_describe.run({"command_type": "core.example", "include_schema": False,
                                    "include_metadata": False})
    assert res["status"] == "success", res
    example = res["result"]["example_data"]
    assert "note" not in example and example["mode"] == "fast"
    assert res["result"]["example_usage"]["command_data"] == example
