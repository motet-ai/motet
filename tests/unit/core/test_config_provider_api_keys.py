"""
Motet - Config Provider API Key Names

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-07

Description:
    Verifies Config reads each provider key from its MOTET_<PROVIDER>_API_KEY
    name only. A vendor variable in the host environment (OPENAI_API_KEY,
    GEMINI_API_KEY, GOOGLE_API_KEY, MODEL_API_KEY, …) never becomes the
    platform key, and the turn gate flag reads MOTET_TURN_GATE_SKIP_SIMPLE only.
    A platform ``{provider}_api_key`` row's key is its ``api_key`` field.

Dependencies:
    - pytest: test runner and monkeypatch
    - motet.core.config: Config settings model
    - motet.core.models.provider_keys: the platform step of the provider key resolver

Usage:
    pytest tests/unit/core/test_config_provider_api_keys.py -q

Notes:
    - Constructs Config with _env_file=None so a local .env does not leak keys
"""

from __future__ import annotations

from typing import Any

import pytest

from motet.core.config import Config
from motet.core.models.provider_keys import platform_key_value

# Config field -> its MOTET_ name and the vendor names it must ignore.
_PROVIDER_ENV = {
    "openai_api_key": ("MOTET_OPENAI_API_KEY", ("OPENAI_API_KEY",)),
    "anthropic_api_key": ("MOTET_ANTHROPIC_API_KEY", ("ANTHROPIC_API_KEY",)),
    "gemini_api_key": ("MOTET_GEMINI_API_KEY", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "moonshot_api_key": ("MOTET_MOONSHOT_API_KEY", ("MOONSHOT_API_KEY",)),
    "deepseek_api_key": ("MOTET_DEEPSEEK_API_KEY", ("DEEPSEEK_API_KEY",)),
    "xai_api_key": ("MOTET_XAI_API_KEY", ("XAI_API_KEY",)),
    "meta_api_key": ("MOTET_META_API_KEY", ("META_API_KEY", "MODEL_API_KEY")),
}


class _NoRows:
    """A vault with no platform rows: the key comes from Config."""

    def read_as_runtime(self, credential_key: str, *, tenant_id: Any, project_id: Any = None) -> Any:
        return None, ""


def provider_has_api_key(provider: str, *, cfg: Config) -> bool:
    return platform_key_value(provider, vault_client=_NoRows(), cfg=cfg) is not None


def _isolated_config(monkeypatch: Any, **env: str) -> Config:
    for motet_name, vendor_names in _PROVIDER_ENV.values():
        for name in (motet_name, *vendor_names):
            monkeypatch.delenv(name, raising=False)
    for name in ("MOTET_TURN_GATE_SKIP_SIMPLE", "TURN_GATE_SKIP_SIMPLE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Config(_env_file=None)


@pytest.mark.parametrize("field", sorted(_PROVIDER_ENV))
def test_provider_key_from_motet_name(monkeypatch: Any, field: str) -> None:
    motet_name, _ = _PROVIDER_ENV[field]
    cfg = _isolated_config(monkeypatch, **{motet_name: "sk-motet"})
    assert getattr(cfg, field) == "sk-motet"


@pytest.mark.parametrize(
    ("field", "vendor_name"),
    [(field, name) for field, (_, names) in sorted(_PROVIDER_ENV.items()) for name in names],
)
def test_vendor_env_name_is_never_the_platform_key(monkeypatch: Any, field: str, vendor_name: str) -> None:
    cfg = _isolated_config(monkeypatch, **{vendor_name: "sk-host"})
    assert getattr(cfg, field) is None


def test_openai_and_anthropic_keys_reach_the_platform_resolver(monkeypatch: Any) -> None:
    cfg = _isolated_config(
        monkeypatch,
        MOTET_OPENAI_API_KEY="sk-motet",
        MOTET_ANTHROPIC_API_KEY="sk-ant-motet",
    )
    assert provider_has_api_key("openai", cfg=cfg) is True
    assert provider_has_api_key("anthropic", cfg=cfg) is True


def test_a_host_openai_key_leaves_the_platform_without_one(monkeypatch: Any) -> None:
    cfg = _isolated_config(monkeypatch, OPENAI_API_KEY="sk-host", ANTHROPIC_API_KEY="sk-ant-host")
    assert provider_has_api_key("openai", cfg=cfg) is False
    assert provider_has_api_key("anthropic", cfg=cfg) is False


def test_turn_gate_flag_reads_its_motet_name_only(monkeypatch: Any) -> None:
    assert _isolated_config(monkeypatch, TURN_GATE_SKIP_SIMPLE="false").turn_gate_skip_simple is True
    assert _isolated_config(monkeypatch, MOTET_TURN_GATE_SKIP_SIMPLE="false").turn_gate_skip_simple is False
    assert Config(_env_file=None, turn_gate_skip_simple=False).turn_gate_skip_simple is False


class _Row:
    """A vault holding one platform row with ``data``."""

    def __init__(self, data: Any) -> None:
        self.data = data

    def read_as_runtime(self, credential_key: str, *, tenant_id: Any, project_id: Any = None) -> Any:
        return self.data, ""


def test_the_platform_row_key_is_its_api_key_field_only(monkeypatch: Any) -> None:
    """``{provider}_api_key`` rows carry the key as ``api_key``; another field is not a key."""
    cfg = _isolated_config(monkeypatch)
    assert platform_key_value("openai", vault_client=_Row({"api_key": " sk-row "}), cfg=cfg) == "sk-row"
    assert platform_key_value("openai", vault_client=_Row({"key": "sk-other-field"}), cfg=cfg) is None
