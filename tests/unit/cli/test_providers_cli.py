"""
Motet - motet providers tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet providers`` calls /api/v1/providers: list prints whose key
    each provider uses and never a key; set reads the key from a file, an
    environment variable or a hidden prompt (never the command line), sends
    prices, and exits non-zero when the provider refused it.

Dependencies:
    - click.testing.CliRunner
    - motet_sdk.cli.providers: providers_group

Usage:
    pytest tests/unit/cli/test_providers_cli.py -q

Notes:
    - ``api_request`` is patched in the module; no HTTP is made.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.providers import providers_group

ROW = {"provider": "openai", "label": "OpenAI", "key_source": "tenant", "refusal": None, "platform_fallback": True,
       "endpoint_allowed": True, "own_key": {"last_four": "9z9z", "base_url": None, "tested_at": "2026-10-08T12:00:00Z",
                                             "unpriced_models": []}}


class _Resp:
    def __init__(self, body: Dict[str, Any]) -> None:
        self.body = body

    def json(self) -> Dict[str, Any]:
        return self.body


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        seen.append({"method": method, "url": url, **kwargs})
        if "policy" in url:
            return _Resp({"tenant_id": "acme", "effective": {"fallback": {"openai": False}, "own_keys_only": [],
                                                             "allowance": {"usd": 25, "period": "once",
                                                                           "on_exhausted": "refuse"},
                                                             "markup_pct": 10}, "allowance_used_usd": 3})
        if method == "GET":
            return _Resp({"tenant_id": "acme", "providers": [ROW]})
        ok = "bad" not in (kwargs.get("json") or {}).get("api_key", "")
        return _Resp({"ok": ok, "message": "accepted" if ok else "OpenAI rejected the key (HTTP 401)", "status": ROW})

    monkeypatch.setattr("motet_sdk.cli.providers.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.providers.get_api_headers", lambda: {"Authorization": "Bearer t"})
    return seen


def test_list_shows_whose_key_and_last_four(calls) -> None:
    result = CliRunner().invoke(providers_group, ["list", "--tenant", "acme", "--api-url", "http://api.test"])
    assert result.exit_code == 0, result.output
    assert calls[0]["url"] == "http://api.test/api/v1/providers" and calls[0]["params"] == {"tenant_id": "acme"}
    assert "OpenAI" in result.output and "own key" in result.output and "…9z9z" in result.output


def test_set_reads_the_key_from_the_environment_and_sends_prices(calls, monkeypatch) -> None:
    monkeypatch.setenv("ACME_OPENAI", "sk-from-env")
    result = CliRunner().invoke(providers_group, ["set", "openai", "--from-env", "ACME_OPENAI", "--price",
                                                  "my-llama=0.2/0.6", "--api-url", "http://api.test"])
    assert result.exit_code == 0, result.output
    sent = calls[0]
    assert sent["method"] == "PUT" and sent["url"] == "http://api.test/api/v1/providers/openai/key"
    assert sent["json"]["api_key"] == "sk-from-env"
    assert sent["json"]["models"] == {"my-llama": {"input_per_mtok": 0.2, "output_per_mtok": 0.6}}
    assert "sk-from-env" not in result.output


def test_set_prompts_hidden_and_fails_when_refused(calls) -> None:
    result = CliRunner().invoke(providers_group, ["set", "openai", "--api-url", "http://api.test"], input="sk-bad\n")
    assert result.exit_code == 1 and "not stored" in result.output and "sk-bad" not in result.output


def test_a_bad_price_is_a_usage_error(calls) -> None:
    result = CliRunner().invoke(providers_group, ["set", "openai", "--price", "x=1", "--api-url", "http://api.test"],
                                input="sk\n")
    assert result.exit_code == 2 and calls == []


def test_policy_set_on_a_tenant_sends_the_override(calls) -> None:
    result = CliRunner().invoke(providers_group, [
        "policy", "set", "--tenant-id", "acme", "--fallback", "openai=off", "--allowance", "25", "--period", "once",
        "--markup", "10", "--api-url", "http://api.test"])
    assert result.exit_code == 0, result.output
    sent = calls[0]
    assert sent["method"] == "PUT" and sent["url"] == "http://api.test/api/v1/tenants/acme/provider-policy"
    assert sent["json"] == {"providers": {"openai": {"platform_fallback": False}}, "own_keys_only": [],
                            "allowance": {"usd": 25.0, "period": "once", "on_exhausted": "refuse"},
                            "markup_pct": 10.0}
    assert "not allowed" in result.output and "$25.00 per once" in result.output


def test_policy_set_without_a_tenant_is_the_default(calls) -> None:
    result = CliRunner().invoke(providers_group, ["policy", "set", "--default-fallback", "off",
                                                  "--api-url", "http://api.test"])
    assert result.exit_code == 0, result.output
    assert calls[0]["url"] == "http://api.test/api/v1/providers/policy"
    assert calls[0]["json"]["default"] == {"platform_fallback": False}
