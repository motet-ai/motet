"""
Motet - Command Placement Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-14

Description:
    Unit tests for portal vs bundle-thread placement from transport JSON:
    ``core.*`` commands run on the portal, every other command on the bundle
    thread pool, and an envelope that does not parse stays on the portal.

Dependencies:
    - pytest
    - motet.core.workers.sync_portal
"""

from __future__ import annotations

import asyncio
import json

from motet.core.workers.sync_portal import (
    has_command_portal,
    peek_command_placement,
    run_command_body,
    run_sync_command_with_portal,
)


def _envelope(command_type: str) -> str:
    return json.dumps(
        {
            "envelope": {
                "command_type": command_type,
                "command_id": "c1",
            },
            "payload": {},
        }
    )


def test_peek_core_stays_portal() -> None:
    assert peek_command_placement(_envelope("core.tool_execution")) == ("portal", "core.tool_execution")


def test_peek_bundle_runs_on_the_bundle_thread() -> None:
    assert peek_command_placement(_envelope("acme.scrape")) == ("bundle_thread", "acme.scrape")


def test_peek_bad_json_stays_portal() -> None:
    assert peek_command_placement("not-json") == ("portal", "unknown")


def test_run_command_body_bundle_has_no_portal() -> None:
    seen: list[bool] = []

    def _body(_data: str) -> str:
        seen.append(has_command_portal())
        return "ok"

    result = asyncio.run(run_command_body(_body, _envelope("acme.scrape")))
    assert result == "ok"
    assert seen == [False]


def test_run_command_body_core_has_portal() -> None:
    seen: list[bool] = []

    def _body(_data: str) -> str:
        seen.append(has_command_portal())
        return "ok"

    result = asyncio.run(run_command_body(_body, _envelope("core.gather")))
    assert result == "ok"
    assert seen == [True]


def test_in_process_portal_helper_unchanged() -> None:
    def _body() -> bool:
        return has_command_portal()

    assert asyncio.run(run_sync_command_with_portal(_body)) is True
