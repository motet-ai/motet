"""
Motet - Hot Bundle Sync Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    A hot install has a record and no bytes: a worker's sync copies the
    tree from the ``hot:<path>`` fingerprint, registers from what is under
    PLUGIN_ROOT when that path is gone, and writes the version marker the
    next sync reads (a restart re-registers from disk without a copy).

Dependencies:
    - pytest
    - motet.core.bundles.bundle_reload: sync_installs, _bring_up
    - tests.fixtures.memory_redis: the registry

Usage:
    pytest tests/unit/core/orchestration/test_bundle_sync_hot.py -v
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet.core.bundles import bundle_reload
from tests.fixtures.memory_redis import MemoryRedis


def _write_min_bundle(root: Path, name: str = "hello-world") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.yaml").write_text(
        f'format_version: "1"\ntype: tools\nnamespace: "{name}"\nname: "{name}"\nversion: "0.1.0"\n',
        encoding="utf-8",
    )
    (root / "commands").mkdir(exist_ok=True)
    (root / "commands" / "hello_world.py").write_text(
        "from motet import motet\n"
        "from pydantic import BaseModel\n"
        "class Input(BaseModel):\n"
        "    value: str\n"
        "@motet.command()\n"
        "def hello_world(data: Input):\n"
        "    return {'ok': True}\n",
        encoding="utf-8",
    )


@pytest.fixture()
def worker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Dict[str, Any]:
    """A worker with an empty PLUGIN_ROOT whose loads are recorded, not run."""
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    loaded: List[Any] = []

    def _load(bundle_id: str, path: Path, *_a: Any, **_k: Any) -> Dict[str, Any]:
        loaded.append((bundle_id, path))
        return {"commands": [f"{bundle_id}.hello_world"], "tools": []}

    monkeypatch.setattr(bundle_reload, "PLUGIN_ROOT", plugin)
    monkeypatch.setattr(bundle_reload, "_load_bundle", _load)
    monkeypatch.setattr(bundle_reload, "_prune_stale_bundle_registrations", lambda *_a, **_k: None)
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "worker-a")
    redis = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *_a, **_k: redis)
    monkeypatch.setattr(bundle_reload, "_sync_owners", lambda _client: ["platform"])
    bundle_reload.reset_for_tests()
    yield {"plugin": plugin, "loaded": loaded, "redis": redis, "tmp": tmp_path}
    bundle_reload.reset_for_tests()


def _hot_entry(bundle_version: str, source: str) -> Dict[str, Any]:
    return {"bundle_id": "hello-world", "bundle_version": bundle_version, "mode": "hot",
            "source_fingerprint": f"hot:{source}", "owner": "platform", "publisher": "platform", "targeting": None}


def test_a_hot_install_is_copied_from_its_path_and_the_marker_written(worker: Dict[str, Any], monkeypatch) -> None:
    source = worker["tmp"] / "src"
    _write_min_bundle(source)
    monkeypatch.setattr(bundle_reload, "_registry_entries", lambda _client: [_hot_entry("ver-hot-2", source)])

    outcome = bundle_reload.sync_installs("startup")

    assert outcome["loaded"] == ["hello-world"] and outcome["failed"] == {}
    bundle_dir = worker["plugin"] / "hello-world"
    assert (bundle_dir / "manifest.yaml").exists()
    assert (bundle_dir / ".bundle_version").read_text() == "ver-hot-2"
    assert worker["loaded"] == [("hello-world", bundle_dir)]
    held = bundle_reload._held["hello-world"]
    assert (held["load_status"], held["mode"], held["source"]) == ("loaded", "hot", "hot_source")
    assert held["registered_commands"] == ["hello-world.hello_world"]


def test_a_hot_install_whose_path_is_gone_registers_from_plugin_root(worker: Dict[str, Any], monkeypatch) -> None:
    bundle_dir = worker["plugin"] / "hello-world"
    _write_min_bundle(bundle_dir)
    monkeypatch.setattr(bundle_reload, "_registry_entries",
                        lambda _client: [_hot_entry("ver-hot", "/missing/path/does-not-exist")])

    outcome = bundle_reload.sync_installs("startup")

    assert outcome["loaded"] == ["hello-world"]
    assert worker["loaded"] == [("hello-world", bundle_dir)]
    assert (bundle_dir / ".bundle_version").read_text() == "ver-hot"
    assert bundle_reload._held["hello-world"]["source"] == "plugin_root"
    # With neither a path nor a tree the load fails, and the sync reports it.
    bundle_reload.reset_for_tests()
    import shutil

    shutil.rmtree(bundle_dir)
    outcome = bundle_reload.sync_installs("startup")
    assert "hello-world" in outcome["failed"] and "has no tree" in outcome["failed"]["hello-world"]
    assert bundle_reload._held["hello-world"]["load_status"] == "failed"


def test_a_restart_registers_a_tree_at_the_marked_version_without_copying(worker: Dict[str, Any], monkeypatch) -> None:
    source = worker["tmp"] / "src"
    _write_min_bundle(source)
    monkeypatch.setattr(bundle_reload, "_registry_entries", lambda _client: [_hot_entry("ver-1", source)])
    bundle_reload.sync_installs("startup")
    (source / "commands" / "extra.py").write_text("# not copied again\n")

    # The process restarted: nothing is held in memory, the tree and its marker are on disk.
    bundle_reload.reset_for_tests()
    outcome = bundle_reload.sync_installs("startup")

    assert outcome["loaded"] == ["hello-world"]
    assert bundle_reload._held["hello-world"]["source"] == "disk"
    assert not (worker["plugin"] / "hello-world" / "commands" / "extra.py").exists()
    # A new version copies again.
    monkeypatch.setattr(bundle_reload, "_registry_entries", lambda _client: [_hot_entry("ver-2", source)])
    outcome = bundle_reload.sync_installs("notice")
    assert outcome["loaded"] == ["hello-world"]
    assert (worker["plugin"] / "hello-world" / "commands" / "extra.py").exists()
    assert (worker["plugin"] / "hello-world" / ".bundle_version").read_text() == "ver-2"
