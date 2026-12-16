"""
Motet - Bundle Secrets CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Unit tests for `motet bundle secrets list|set|clear`: the request
    each sends to /api/v1/bundles/{bundle}/secrets (the tenant as a query
    parameter, the value only in a PUT body), a value read from a file or
    prompted for unechoed, and the status printed without a value.

Dependencies:
    - pytest: Test framework
    - click.testing: CliRunner
    - motet_sdk.cli.bundle: bundle_group

Usage:
    pytest tests/unit/cli/test_bundle_secrets_cli.py
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.bundle import bundle_group

STATUS = {
    "bundle_id": "crm", "tenant_id": "acme", "needs_setup": True, "missing": ["api_key"],
    "secrets": [
        {"name": "api_key", "description": "The CRM key", "required": True, "set": False,
         "set_at": None, "set_by": None, "last_four": None},
        {"name": "region", "description": "", "required": False, "set": True,
         "set_at": "2026-10-08T09:00:00", "set_by": "acme-admin", "last_four": "9876"},
    ],
}


class _Resp:
    def json(self) -> Dict[str, Any]:
        return STATUS


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    seen: List[Dict[str, Any]] = []

    def fake_api_request(method: str, url: str, **kwargs: Any) -> _Resp:
        seen.append({"method": method, "url": url, **kwargs})
        return _Resp()

    monkeypatch.setattr("motet_sdk.cli._auth.get_api_headers", lambda: {"Authorization": "Bearer t"})
    monkeypatch.setattr("motet_sdk.cli._api.api_request", fake_api_request)
    return seen


def test_list_prints_each_secrets_status_never_a_value(calls) -> None:
    result = CliRunner().invoke(bundle_group, ["secrets", "list", "crm", "--tenant", "acme",
                                               "--api-url", "http://api.test"])
    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"] == "http://api.test/api/v1/bundles/crm/secrets?tenant_id=acme"
    assert "needs setup (missing api_key)" in result.output
    assert "api_key  [required]  not set" in result.output
    assert "region  [optional]  set …9876" in result.output


def test_set_sends_the_value_in_the_body_only(calls, tmp_path: Path) -> None:
    result = CliRunner().invoke(bundle_group, ["secrets", "set", "crm", "api_key", "sk-crm-1234",
                                               "--api-url", "http://api.test"])
    assert result.exit_code == 0, result.output
    assert calls[-1]["method"] == "PUT" and calls[-1]["url"] == "http://api.test/api/v1/bundles/crm/secrets/api_key"
    assert calls[-1]["json"] == {"value": "sk-crm-1234"}
    assert "sk-crm-1234" not in result.output

    secret = tmp_path / "key.txt"
    secret.write_text("from-a-file\n")
    CliRunner().invoke(bundle_group, ["secrets", "set", "crm", "api_key", "--from-file", str(secret),
                                      "--api-url", "http://api.test"])
    assert calls[-1]["json"] == {"value": "from-a-file"}

    prompted = CliRunner().invoke(bundle_group, ["secrets", "set", "crm", "api_key", "--api-url", "http://api.test"],
                                  input="typed-value\n")
    assert prompted.exit_code == 0, prompted.output
    assert calls[-1]["json"] == {"value": "typed-value"} and "typed-value" not in prompted.output


def test_clear_deletes_one_secret(calls) -> None:
    result = CliRunner().invoke(bundle_group, ["secrets", "clear", "crm", "region", "--tenant", "acme",
                                               "--api-url", "http://api.test"])
    assert result.exit_code == 0, result.output
    assert calls[-1]["method"] == "DELETE"
    assert calls[-1]["url"] == "http://api.test/api/v1/bundles/crm/secrets/region?tenant_id=acme"
