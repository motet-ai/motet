"""
Motet - agent-watch Example Bundle Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Keeps the SDK's event-handler example working: the agent-watch bundle
    (``motet-sdk/examples/bundles/agent-watch``) passes the SDK contract and
    the check's permissions and handler steps, and its own tests, which
    drive every handler, command and tool through ``LocalRuntime``, run
    here as part of the unit suite.

Dependencies:
    - motet_sdk.bundle_build: the contract and the check's steps
    - the bundle's tests/test_agent_watch.py: imported and re-exported

Usage:
    pytest tests/unit/sdk/test_agent_watch_example.py -q

Notes:
    - The bundle's tests are loaded from its own directory and their
      ``test_*`` functions bound into this module, so pytest collects them
      here; ``motet bundle test`` runs the same file in the bundle's image.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from motet_sdk.bundle_build import check
from motet_sdk.bundle_build.contract import contract_errors

pytestmark = pytest.mark.unit

BUNDLE = Path(__file__).resolve().parents[3] / "motet-sdk" / "examples" / "bundles" / "agent-watch"


def _bundle_tests():
    spec = importlib.util.spec_from_file_location("agent_watch_bundle_tests", BUNDLE / "tests" / "test_agent_watch.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


globals().update({name: fn for name, fn in vars(_bundle_tests()).items() if name.startswith("test_")})


def test_the_bundle_passes_the_sdk_contract() -> None:
    assert contract_errors(check.bundle_files(BUNDLE)) == []


def test_its_handlers_and_permissions_are_what_the_platform_would_subscribe() -> None:
    files = check.bundle_files(BUNDLE)
    step = check.handlers(files)
    assert step["ok"], step["problems"]
    assert sorted(step["handlers"]) == ["agent-watch.diagnose", "agent-watch.take_alert", "agent-watch.tally_failures"]
    assert check.hosted_requirements(files) == "worker/requirements.txt"
