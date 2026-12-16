"""
Motet - CLI Reference Coverage

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-09

Description:
    docs/developer_onboarding/motet-cli-reference.md lists every
    ``motet`` group and its subcommands in "All groups (alphabetical)".
    This test reads that table and the CLI's own command tree
    (``motet_sdk.cli.main_group``) and fails when a group or a subcommand is
    missing from the page, or when the page names a group the CLI does not
    have, so the reference cannot drift from the commands again.

Dependencies:
    - click: the command tree
    - motet_sdk.cli: the registered groups

Usage:
    pytest tests/unit/docs/test_cli_reference_doc.py -q
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Set

import click
import pytest

from motet_sdk.cli import main_group

pytestmark = pytest.mark.unit

DOC = Path(__file__).resolve().parents[3] / "docs" / "developer_onboarding" / "motet-cli-reference.md"


def _documented() -> Dict[str, Set[str]]:
    text = DOC.read_text(encoding="utf-8")
    section = text.split("## All groups (alphabetical)", 1)[1].split("\n## ", 1)[0]
    rows: Dict[str, Set[str]] = {}
    for line in section.splitlines():
        match = re.match(r"^\| \*\*([a-z-]+)\*\* \| (.*) \|$", line.strip())
        if not match:
            continue
        words: Set[str] = set()
        for token in re.findall(r"`([^`]+)`", match.group(2)):
            words.update(w for w in re.split(r"[\s|\\]+", token) if w)
        rows[match.group(1)] = words
    return rows


def _subcommands(group: click.Group) -> List[str]:
    names: List[str] = []
    for name, cmd in group.commands.items():
        names.append(name)
        if isinstance(cmd, click.Group):
            names.extend(_subcommands(cmd))
    return names


def test_every_group_and_subcommand_is_in_the_reference() -> None:
    documented = _documented()
    missing_groups = sorted(set(main_group.commands) - set(documented))
    unknown_groups = sorted(set(documented) - set(main_group.commands))
    missing = {
        name: sorted(set(_subcommands(cmd)) - documented.get(name, set()))
        for name, cmd in main_group.commands.items()
        if isinstance(cmd, click.Group) and name in documented
    }
    assert missing_groups == [] and unknown_groups == []
    assert {k: v for k, v in missing.items() if v} == {}


def test_the_reference_names_the_cli_package() -> None:
    text = DOC.read_text(encoding="utf-8")
    assert "motet_sdk.cli" in text and "motet.cli.main" not in text
