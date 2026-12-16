"""
Motet - Organization CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Pins which organization CLI requests act in: the root ``--org``, else
    ``MOTET_ORGANIZATION``, else the stack's default from ``motet org
    use`` (only with the stored sign-in, never with MOTET_JWT_TOKEN or a
    service account); ``org use`` refuses an organization the sign-in does
    not list; ``org list`` marks the one in use; an organization error
    from the API says how to choose one.

Dependencies:
    - click.testing: CliRunner over the root group
    - motet_sdk.cli._auth: the credentials store in a temporary home

Usage:
    pytest tests/unit/cli/test_org_cli.py -q
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
import requests
from click.testing import CliRunner

from motet_sdk.cli import _api, _auth
from motet_sdk.cli import org as org_cli
from motet_sdk.cli.main import main_group

API = "http://localhost:8000"


class _Resp:
    def __init__(self, payload: Dict[str, Any]) -> None:
        self._payload = payload
        self.status_code = 200

    def json(self) -> Dict[str, Any]:
        return self._payload


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / ".motet" / "credentials.json"
    monkeypatch.setattr(_auth, "get_credentials_path", lambda: path)
    for name in ("MOTET_JWT_TOKEN", "MOTET_SERVICE_ACCOUNT_TOKEN", "MOTET_API_URL", "MOTET_TENANT_ID",
                 "MOTET_ORGANIZATION", "MOTET_PROJECT_ID"):
        monkeypatch.delenv(name, raising=False)
    _auth.store_credentials(jwt_token="stored-jwt", api_url=API)
    return path


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, str]]:
    seen: List[Dict[str, str]] = []

    def fake(method: str, url: str, **kwargs: Any) -> _Resp:
        seen.append(dict(kwargs["headers"]))
        return _Resp({"organizations": [{"id": "acme", "name": "Acme"}, {"id": "demo-org", "name": None}]})

    monkeypatch.setattr(org_cli, "api_request", fake)
    return seen


def test_the_organization_header_follows_org_then_env_then_the_stored_default(
    monkeypatch: pytest.MonkeyPatch, store: Path
) -> None:
    import click

    def headers(*args: str) -> Dict[str, str]:
        out: Dict[str, str] = {}

        @click.command()
        def probe() -> None:
            out.update(_auth.get_api_headers(API))

        group = click.Group(params=[click.Option(["--org"])], commands={"probe": probe})
        assert CliRunner().invoke(group, [*args, "probe"]).exit_code == 0
        return out

    assert "X-Motet-Organization" not in headers()
    _auth.set_default_organization("acme", API)
    assert headers()["X-Motet-Organization"] == "acme"
    monkeypatch.setenv("MOTET_ORGANIZATION", "Demo-Org")
    assert headers()["X-Motet-Organization"] == "demo-org"
    assert headers("--org", "globex")["X-Motet-Organization"] == "globex"
    monkeypatch.delenv("MOTET_ORGANIZATION")
    # The stored default belongs to the stored sign-in, not to another credential.
    monkeypatch.setenv("MOTET_SERVICE_ACCOUNT_TOKEN", "sa_x")
    assert "X-Motet-Organization" not in headers()


def test_org_use_stores_a_membership_and_refuses_another(store: Path, calls: List[Dict[str, str]]) -> None:
    runner = CliRunner()
    result = runner.invoke(main_group, ["org", "use", "Demo-Org", "--api-url", API])
    assert result.exit_code == 0, result.output
    assert _auth.default_organization(API) == "demo-org"
    assert "X-Motet-Organization" not in calls[-1]

    refused = runner.invoke(main_group, ["org", "use", "globex", "--api-url", API])
    assert refused.exit_code != 0
    assert "not a member of 'globex'" in refused.output
    assert _auth.default_organization(API) == "demo-org"

    cleared = runner.invoke(main_group, ["org", "use", "--clear", "--api-url", API])
    assert cleared.exit_code == 0 and _auth.default_organization(API) is None


def test_org_list_marks_the_organization_in_use(store: Path, calls: List[Dict[str, str]]) -> None:
    runner = CliRunner()
    listed = runner.invoke(main_group, ["org", "list", "--api-url", API])
    assert listed.exit_code == 0, listed.output
    assert "  acme  Acme" in listed.output and "No default" in listed.output
    _auth.set_default_organization("acme", API)
    assert "* acme  Acme" in runner.invoke(main_group, ["org", "list", "--api-url", API]).output
    assert "* demo-org" in runner.invoke(main_group, ["--org", "demo-org", "org", "list", "--api-url", API]).output


def test_an_organization_error_says_how_to_choose_one() -> None:
    response = requests.Response()
    response.status_code = 400
    response.headers["content-type"] = "application/json"
    response._content = b'{"detail": "You belong to more than one organization", "code": "organization_required"}'
    error = _api.api_error(response)
    assert "motet org use <org>" in (error.hint or "")
