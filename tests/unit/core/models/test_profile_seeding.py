"""
Motet - Model profile seeding tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Startup seeding stores each profile in its tenant's own Valkey. A
    profile whose tenant has none (no such tenant, or not provisioned yet)
    is skipped and counted, and so is one whose Valkey sleeps; the seeding, and so the process's startup,
    goes on: the API and workers start on a stack where the seed file names
    a tenant that does not exist.

Dependencies:
    - motet.core.models.profile_seeding: the module under test
    - motet.core.distributed.plane_router: TenantValkeyUnmapped
    - pytest monkeypatch: the profile store and the seed lock are fakes

Usage:
    pytest tests/unit/core/models/test_profile_seeding.py -q
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, List

import pytest

from motet.core.distributed.plane_router import TenantValkeyUnmapped
from motet.core.models import profile_seeding as seeding

pytestmark = pytest.mark.unit


class _Lock:
    def release_sync(self) -> None:
        pass

    async def release(self) -> None:
        pass


def _setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> List[str]:
    seed = tmp_path / "profiles.json"
    seed.write_text('{"profiles": [{"tenant_id": "default", "name": "default"}, {"tenant_id": "acme", "name": "default"}, {"tenant_id": "globex", "name": "default"}]}')
    stored: List[str] = []

    def _load(*, tenant_id: str, profile_name: str) -> None:
        if tenant_id == "default":
            raise TenantValkeyUnmapped(f"tenant {tenant_id!r} has no Valkey of its own")
        if tenant_id == "globex":
            raise RuntimeError("ASLEEP tenant 'globex''s Valkey is asleep")

    def _store(*, profile: Any) -> None:
        stored.append(f"{profile.tenant_id}/{profile.name}")

    async def _aload(**kw: Any) -> None:
        _load(**kw)

    async def _astore(**kw: Any) -> None:
        _store(**kw)

    async def _alock(*_a: Any, **_kw: Any) -> _Lock:
        return _Lock()

    monkeypatch.setattr(seeding, "load_model_profile_sync", _load)
    monkeypatch.setattr(seeding, "store_model_profile_sync", _store)
    monkeypatch.setattr(seeding, "load_model_profile", _aload)
    monkeypatch.setattr(seeding, "store_model_profile", _astore)
    monkeypatch.setattr(seeding, "acquire_distributed_lock_sync", lambda *a, **kw: _Lock())
    monkeypatch.setattr(seeding, "acquire_distributed_lock", _alock)
    return stored


def test_a_profile_whose_tenant_has_no_valkey_is_skipped_not_fatal(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    stored = _setup(monkeypatch, tmp_path)
    cfg = SimpleNamespace(seed_model_profiles_on_startup=True, model_profile_seed_file=str(tmp_path / "profiles.json"),
                          model_profile_seed_overwrite=True)
    report = seeding.seed_model_profiles_if_configured_sync(cfg)
    assert report["seeded"] == 1 and report["unprovisioned"] == ["default/default"] and stored == ["acme/default"]
    assert report["not_read"] == ["globex/default"]
    stored.clear()
    report = asyncio.run(seeding.seed_model_profiles_if_configured(cfg))
    assert report["seeded"] == 1 and report["unprovisioned"] == ["default/default"] and stored == ["acme/default"]
