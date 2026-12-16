"""
Motet - Platform migration revision ids fit their version table

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    Alembic records each applied revision in ``motet_alembic_version``,
    whose ``version_num`` is ``varchar(32)``. A longer revision id fails the
    deploy only after its migration ran (the version update is refused), so
    every revision id under ``motet/core/audit/migrations/versions`` is held
    to 32 characters here, and each names its own file.

Usage:
    pytest tests/unit/core/test_migration_revisions.py -q
"""

from __future__ import annotations

import re
from pathlib import Path

VERSIONS = Path(__file__).resolve().parents[3] / "motet" / "core" / "audit" / "migrations" / "versions"
VERSION_NUM_MAX = 32


def test_every_revision_id_fits_the_version_table_and_names_its_file() -> None:
    too_long, misnamed = [], []
    for path in sorted(VERSIONS.glob("[0-9]*.py")):
        match = re.search(r'^revision = "([^"]+)"$', path.read_text(encoding="utf-8"), re.MULTILINE)
        assert match, f"{path.name} names no revision"
        revision = match.group(1)
        if len(revision) > VERSION_NUM_MAX:
            too_long.append(revision)
        if revision != path.stem:
            misnamed.append((path.name, revision))
    assert too_long == [] and misnamed == []
