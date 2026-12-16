"""
Motet - Setup CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
Unit tests for `motet setup` configuration behavior.

Dependencies:
- pytest: Test framework
- click.testing: CliRunner
- motet_sdk.cli.setup: setup_group
"""

from __future__ import annotations

from typing import Any, Dict

import pytest
from click.testing import CliRunner

from motet_sdk.cli.setup import setup_group


def test_setup_set_saves_the_api_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """setup set persists the default API URL without a trailing slash."""
    written: Dict[str, Any] = {}
    monkeypatch.setattr("motet_sdk.cli.setup.set_cli_config_value", lambda k, v: written.__setitem__(k, v))

    result = CliRunner().invoke(setup_group, ["set", "--api-url", "http://localhost:8000/"])

    assert result.exit_code == 0, result.output
    assert written == {"api_url": "http://localhost:8000"}


def test_setup_set_requires_the_api_url() -> None:
    """setup set without --api-url is a usage error."""
    result = CliRunner().invoke(setup_group, ["set"])
    assert result.exit_code != 0
    assert "--api-url" in result.output
