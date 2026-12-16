"""
Motet - The process's shared settings (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    ``get_config()`` builds the settings once and again only when the
    settings class, the working directory or a ``MOTET_`` environment
    variable changes, so a read costs microseconds and a test that sets a
    variable still sees it. What it returns is read-only; ``own_config()``
    is a private copy that changes freely. Nothing in the runtime builds
    ``Config()`` itself outside the settings module, and command
    serialization builds none per command.

Dependencies:
    - motet.core.config: Config, get_config, own_config
    - ast / pathlib: the scan for stray ``Config()`` calls

Usage:
    pytest tests/unit/core/test_shared_config.py -q
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, List
from unittest.mock import patch

import pytest

from motet.core import config as config_module
from motet.core.config import Config, get_config, own_config

pytestmark = pytest.mark.unit

MOTET = Path(__file__).resolve().parents[3] / "motet"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_module, "_shared", None)


def _counting(built: List[int]) -> type:
    class Counting(Config):
        def __init__(self, **kwargs: Any) -> None:
            built.append(1)
            super().__init__(**kwargs)

    return Counting


def test_the_settings_are_built_once_however_often_they_are_read() -> None:
    built: List[int] = []
    with patch.object(config_module, "Config", _counting(built)):
        first = get_config()
        assert all(get_config() is first for _ in range(500))
    assert len(built) == 1


def test_a_variable_set_or_unset_is_seen_at_the_next_read(monkeypatch: pytest.MonkeyPatch) -> None:
    before = get_config()
    with monkeypatch.context() as scoped:
        scoped.setenv("MOTET_REDIS_COMMAND_COMPLEX_OBJECT_THRESHOLD", "4321")
        assert get_config().redis_command_complex_object_threshold == 4321 and get_config() is not before
    # The variable is as it was (set or not, whatever this environment has): so is the setting.
    assert get_config().redis_command_complex_object_threshold == before.redis_command_complex_object_threshold


def test_a_variable_that_is_not_a_setting_does_not_rebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    before = get_config()
    monkeypatch.setenv("SOME_OTHER_PROGRAMS_VARIABLE", "1")
    assert get_config() is before


def test_another_working_directory_reads_its_own_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_MODEL_NAME", raising=False)
    before = get_config()
    (tmp_path / ".env").write_text("MOTET_MODEL_NAME=from-the-env-file\n")
    monkeypatch.chdir(tmp_path)
    assert get_config().model_name == "from-the-env-file" and get_config() is not before


def test_the_shared_settings_are_read_only_and_a_copy_is_not() -> None:
    shared = get_config()
    with pytest.raises(AttributeError, match="read-only"):
        shared.tenant_id = "acme"
    mine = own_config()
    mine.tenant_id = "acme"
    assert mine is not shared and get_config().tenant_id != "acme" and own_config().tenant_id != "acme"
    # A Config a caller builds for itself is its own too.
    built = Config()
    built.tenant_id = "globex"
    assert built.tenant_id == "globex"


def test_a_copy_validates_what_is_assigned_to_it() -> None:
    mine = own_config()
    with pytest.raises(Exception):
        mine.redis_command_size_threshold_bytes = "not a number"


def test_a_replaced_settings_class_is_read_and_leaves_nothing_behind() -> None:
    real = get_config()
    with patch("motet.core.config.Config") as replaced:
        replaced.return_value.redis_command_size_threshold_bytes = 1024
        assert get_config().redis_command_size_threshold_bytes == 1024
        assert own_config() is replaced.return_value  # a stand-in is handed over as it is
    assert get_config().redis_command_size_threshold_bytes == real.redis_command_size_threshold_bytes


def test_command_serialization_builds_no_settings_per_command() -> None:
    from motet.core.commands.distributed_serialization import DistributedCommandSerializationMixin

    built: List[int] = []
    mixin = DistributedCommandSerializationMixin()
    with patch.object(config_module, "Config", _counting(built)):
        for _ in range(200):
            mixin._should_use_redis_storage({"a": [1, 2, 3]})
    assert len(built) == 1


def test_nothing_in_the_runtime_builds_the_settings_itself() -> None:
    """Reads go through get_config(), owners through own_config(): a bare Config() costs milliseconds each time."""
    stray: List[str] = []
    for path in sorted(MOTET.rglob("*.py")):
        rel = path.relative_to(MOTET.parent).as_posix()
        if rel == "motet/core/config.py":
            continue
        source = path.read_text()
        if "Config()" not in source:
            continue
        tree = ast.parse(source)
        # Only the settings class: a module that imports another library's Config is not ours to judge.
        ours = any(
            isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[-1] == "config"
            and "alembic" not in (node.module or "") and any(alias.name == "Config" for alias in node.names)
            for node in ast.walk(tree)
        )
        if not ours:
            continue
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and not node.args and not node.keywords
                    and isinstance(node.func, ast.Name) and node.func.id == "Config"):
                stray.append(f"{rel}:{node.lineno}")
    assert not stray, "use get_config() to read settings or own_config() for a copy to change:\n" + "\n".join(stray)
