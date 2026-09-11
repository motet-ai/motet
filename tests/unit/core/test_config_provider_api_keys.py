"""
Motet - Config Provider API Key Aliases

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-10

Description:
    Verifies Config reads OpenAI and Anthropic keys from both MOTET_* names
    and the vendor-standard unprefixed environment variables.

Dependencies:
    - pytest: test runner and monkeypatch
    - motet.core.config: Config settings model
    - motet.core.models.provider_credentials: has_api_key used by GET /api/v1/models

Usage:
    pytest tests/unit/core/test_config_provider_api_keys.py -q

Notes:
    - Constructs Config with _env_file=None so a local .env does not leak keys
    - MOTET_* aliases win when both prefixed and unprefixed names are set
"""

from __future__ import annotations

from typing import Any

from motet.core.config import Config
from motet.core.models.provider_credentials import provider_has_api_key


def _isolated_config(monkeypatch: Any, **env: str) -> Config:
    for name in (
        "MOTET_OPENAI_API_KEY",
        "OPENAI_API_KEY",
        "MOTET_ANTHROPIC_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Config(_env_file=None)


def test_openai_key_from_motet_prefix(monkeypatch: Any) -> None:
    cfg = _isolated_config(monkeypatch, MOTET_OPENAI_API_KEY="sk-motet")
    assert cfg.openai_api_key == "sk-motet"
    assert provider_has_api_key("openai", cfg=cfg) is True


def test_openai_key_from_unprefixed_env(monkeypatch: Any) -> None:
    cfg = _isolated_config(monkeypatch, OPENAI_API_KEY="sk-unprefixed")
    assert cfg.openai_api_key == "sk-unprefixed"
    assert provider_has_api_key("openai", cfg=cfg) is True


def test_openai_motet_prefix_wins_over_unprefixed(monkeypatch: Any) -> None:
    cfg = _isolated_config(
        monkeypatch,
        MOTET_OPENAI_API_KEY="sk-motet",
        OPENAI_API_KEY="sk-unprefixed",
    )
    assert cfg.openai_api_key == "sk-motet"


def test_anthropic_key_from_motet_prefix(monkeypatch: Any) -> None:
    cfg = _isolated_config(monkeypatch, MOTET_ANTHROPIC_API_KEY="sk-ant-motet")
    assert cfg.anthropic_api_key == "sk-ant-motet"
    assert provider_has_api_key("anthropic", cfg=cfg) is True


def test_anthropic_key_from_unprefixed_env(monkeypatch: Any) -> None:
    cfg = _isolated_config(monkeypatch, ANTHROPIC_API_KEY="sk-ant-unprefixed")
    assert cfg.anthropic_api_key == "sk-ant-unprefixed"
    assert provider_has_api_key("anthropic", cfg=cfg) is True


def test_missing_openai_and_anthropic_keys_are_absent(monkeypatch: Any) -> None:
    cfg = _isolated_config(monkeypatch)
    assert cfg.openai_api_key is None
    assert cfg.anthropic_api_key is None
    assert provider_has_api_key("openai", cfg=cfg) is False
    assert provider_has_api_key("anthropic", cfg=cfg) is False
