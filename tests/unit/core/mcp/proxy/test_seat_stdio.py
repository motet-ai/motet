"""
Motet - The command an MCP server seat starts its server with: tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    ``ServerCommand`` reads the command an owner sends (and refuses a
    malformed one), and ``spawn_digest`` tells one command and environment
    from another, which is how a seat knows the server it runs from one it
    must start again.

Dependencies:
    - pytest
    - motet.core.mcp.proxy.seat_stdio: ServerCommand, spawn_digest

Usage:
    pytest tests/unit/core/mcp/proxy/test_seat_stdio.py -q
"""

from __future__ import annotations

from typing import Any

import pytest

from motet.core.mcp.proxy.seat_stdio import ServerCommand, spawn_digest


def test_a_command_round_trips_through_its_header() -> None:
    command = ServerCommand(command="npx", args=["@playwright/mcp", 3], working_dir="/srv")  # type: ignore[list-item]
    header = command.to_header()
    assert header == {"command": "npx", "args": ["@playwright/mcp", "3"], "working_dir": "/srv"}
    assert ServerCommand.from_header(header) == ServerCommand(command="npx", args=["@playwright/mcp", "3"],
                                                              working_dir="/srv")
    assert ServerCommand.from_header({"command": "mcp-weather"}) == ServerCommand(command="mcp-weather")


@pytest.mark.parametrize("raw,why", [
    ("npx", "is an object"),
    ({"args": []}, "names no executable"),
    ({"command": "   "}, "names no executable"),
    ({"command": "npx", "args": "x"}, "args are a list"),
])
def test_a_malformed_command_is_refused(raw: Any, why: str) -> None:
    with pytest.raises(ValueError, match=why):
        ServerCommand.from_header(raw)


def test_the_digest_follows_the_command_and_the_environment_and_nothing_else() -> None:
    command = ServerCommand(command="mcp-weather", args=["--fast"])
    digest = spawn_digest({"API_KEY": "k1", "REGION": "us"}, command)
    assert digest == spawn_digest({"REGION": "us", "API_KEY": "k1"}, ServerCommand(command="mcp-weather", args=["--fast"]))
    assert digest != spawn_digest({"API_KEY": "k2", "REGION": "us"}, command)  # a credential changed
    assert digest != spawn_digest({"API_KEY": "k1", "REGION": "us"}, ServerCommand(command="mcp-weather"))
    assert digest != spawn_digest({"API_KEY": "k1", "REGION": "us"},
                                  ServerCommand(command="mcp-weather", args=["--fast"], working_dir="/srv"))
    assert "k1" not in digest and len(digest) == 64
