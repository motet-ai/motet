"""
Motet - Model Endpoints CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    ``motet model-endpoints``: a file's ``${NAME}`` sign-ins come from the
    environment, an unset one stops the call, and nothing secret is printed.

Dependencies:
    - click.testing
    - motet_sdk.cli.model_endpoints

Usage:
    pytest tests/unit/cli/test_model_endpoints_cli.py -q
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.model_endpoints import model_endpoints_group

pytestmark = pytest.mark.unit

_BODY = {"tenant_id": "acme", "own_endpoints_allowed": True,
         "endpoints": [{"name": "acme-gpu", "base_url": "https://llm.acme.example/v1", "protocol": "chat_completions",
                        "sign_in": {"api_key_last_four": "9f3a", "username": None, "header_names": []},
                        "models": [{"name": "qwen3"}], "not_used_reason": None}],
         "platform_endpoints": [{"name": "gpu", "models": [{"name": "llama"}]}]}

_FILE = """
base_url: https://llm.acme.example/v1
sign_in:
  api_key: ${ACME_GPU_KEY}
models: [{name: qwen3, context_window_tokens: 32768}]
"""


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []

    class _Resp:
        def json(self) -> Dict[str, Any]:
            return _BODY

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        seen.append({"method": method, "url": url, **kwargs})
        return _Resp()

    monkeypatch.setattr("motet_sdk.cli.model_endpoints.api_request", fake)
    monkeypatch.setattr("motet_sdk.cli.model_endpoints.get_api_headers", lambda: {"Authorization": "Bearer t"})
    return seen


def test_set_sends_the_file_with_its_sign_in_from_the_environment(calls, tmp_path, monkeypatch) -> None:
    path = tmp_path / "gpu.yaml"
    path.write_text(_FILE)
    args = ["set", "acme-gpu", "--file", str(path), "--api-url", "http://api.test"]
    monkeypatch.delenv("ACME_GPU_KEY", raising=False)
    unset = CliRunner().invoke(model_endpoints_group, args)
    assert unset.exit_code != 0 and "ACME_GPU_KEY" in unset.output and not calls

    monkeypatch.setenv("ACME_GPU_KEY", "sk-secret-9f3a")
    result = CliRunner().invoke(model_endpoints_group, args)
    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "PUT" and calls[0]["url"] == "http://api.test/api/v1/model-endpoints/acme-gpu"
    assert calls[0]["json"]["sign_in"] == {"api_key": "sk-secret-9f3a"}
    assert "sk-secret" not in result.output and "key …9f3a" in result.output and "platform gpu: llama" in result.output


def test_a_file_for_another_name_is_refused(calls, tmp_path) -> None:
    path = tmp_path / "other.yaml"
    path.write_text("name: other\nbase_url: https://llm.acme.example/v1\nmodels: []\n")
    result = CliRunner().invoke(model_endpoints_group, ["set", "acme-gpu", "--file", str(path)])
    assert result.exit_code != 0 and "another endpoint" in result.output and not calls
