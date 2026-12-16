"""
Motet - Model profile seed files

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-05

Description:
    The shipped seed files name only tenants their stacks have (the
    platform tenant on every stack, ``acme`` only in the local file), and
    the seed setting reads several comma-separated files in order.

Dependencies:
    - motet.core.models.profile_seeding: the seed file reader

Usage:
    pytest tests/unit/models/test_profile_seed_files.py -q

Notes:
    - A seed naming a tenant a stack does not have is skipped with a
      warning at every startup; these tests keep the hosted file clean.
"""

from __future__ import annotations

from pathlib import Path

from motet.core.models.profile_seeding import _read_seed_profiles

ROOT = Path(__file__).resolve().parents[3]


def test_the_hosted_seed_file_names_only_the_platform_tenant() -> None:
    profiles = _read_seed_profiles(str(ROOT / "config" / "model_profiles.yaml"))
    assert {p.tenant_id for p in profiles} == {"platform"}


def test_the_local_seed_file_names_only_acme() -> None:
    profiles = _read_seed_profiles(str(ROOT / "config" / "model_profiles.local.yaml"))
    assert {p.tenant_id for p in profiles} == {"acme"}


def test_several_seed_files_are_read_in_order() -> None:
    spec = f"{ROOT / 'config' / 'model_profiles.yaml'}, {ROOT / 'config' / 'model_profiles.local.yaml'}"
    tenants = [p.tenant_id for p in _read_seed_profiles(spec)]
    assert tenants == ["platform", "platform", "acme", "acme"]
