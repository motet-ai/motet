"""
Motet - Identity providers CLI tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    ``motet identity-providers``: what each command sends to
    ``/api/v1/identity-providers`` (only the fields the command line
    gave, public keys read from a JWK or JWKS file) and what it prints.

Dependencies:
    - click.testing.CliRunner
    - motet_sdk.cli.identity_providers: the commands under test

Usage:
    pytest tests/unit/cli/test_identity_providers_cli.py -q
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli.identity_providers import identity_providers_group

API = "http://api.test"
URL = f"{API}/api/v1/identity-providers"
PROVIDER: Dict[str, Any] = {
    "tenant_id": "acme", "provider_id": "portal", "issuer": "https://login.acme.example",
    "audiences": ["acme-portal"], "jwks_url": "https://login.acme.example/jwks.json", "public_keys": [],
    "project_id": "support", "surfaces": ["partner_portal"], "origins": ["https://portal.acme.example"],
    "daily_limit_usd": 25.0, "monthly_limit_usd": None, "disabled_at": None,
}


class _Resp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def json(self) -> Any:
        return self._payload


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    made: List[Dict[str, Any]] = []

    def _request(method: str, url: str, **kwargs: Any) -> _Resp:
        made.append({"method": method, "url": url, **kwargs})
        if url.endswith("/people"):
            first = "cursor" not in kwargs["params"]
            person = {"principal_id": "idp:portal:u1" if first else "idp:portal:u2",
                      "display_name": "Ada" if first else "", "last_seen_at": "2026-12-28T10:00:00+00:00"}
            return _Resp({"tenant_id": "acme", "provider_id": "portal", "people": [person], "total": 2,
                          "next_cursor": "next" if first else None})
        return _Resp({"providers": [PROVIDER], "total": 1, "tenant_id": "acme"} if method == "GET" else PROVIDER)

    monkeypatch.setattr("motet_sdk.cli.identity_providers.get_api_headers", lambda: {"Authorization": "Bearer t"})
    monkeypatch.setattr("motet_sdk.cli.identity_providers.api_request", _request)
    return made


def _run(*args: str) -> Any:
    return CliRunner().invoke(identity_providers_group, [*args, "--api-url", API])


def test_list_shows_each_provider_and_json_prints_the_answer(calls: List[Dict[str, Any]]) -> None:
    shown = _run("list", "--tenant-id", "acme")
    assert shown.exit_code == 0, shown.output
    assert (calls[0]["method"], calls[0]["url"], calls[0]["params"]) == ("GET", URL, {"tenant_id": "acme"})
    assert "portal: https://login.acme.example [enabled]" in shown.output
    assert "project support, surfaces partner_portal" in shown.output
    assert "spend limits: daily $25.00" in shown.output
    raw = _run("list", "--json")
    assert json.loads(raw.output)["providers"][0]["provider_id"] == "portal" and calls[1]["params"] == {}


def test_add_sends_only_what_was_given(calls: List[Dict[str, Any]]) -> None:
    added = _run("add", "portal", "--issuer", "https://login.acme.example", "--audience", "acme-portal",
                 "--audience", "acme-mobile", "--project", "support", "--surface", "partner_portal",
                 "--origin", "https://portal.acme.example", "--daily-limit-usd", "25")
    assert added.exit_code == 0, added.output
    assert (calls[0]["method"], calls[0]["url"]) == ("POST", URL)
    assert calls[0]["json"] == {
        "provider_id": "portal", "issuer": "https://login.acme.example", "audiences": ["acme-portal", "acme-mobile"],
        "project_id": "support", "surfaces": ["partner_portal"], "origins": ["https://portal.acme.example"],
        "daily_limit_usd": 25.0,
    }
    assert "Added identity provider portal" in added.output


def test_public_keys_are_read_from_a_jwk_or_a_jwks_file(calls: List[Dict[str, Any]], tmp_path: Path) -> None:
    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "abc", "kid": "k1"}
    one, many, junk = tmp_path / "one.json", tmp_path / "many.json", tmp_path / "junk.json"
    one.write_text(json.dumps(jwk))
    many.write_text(json.dumps({"keys": [jwk, {**jwk, "kid": "k2"}]}))
    junk.write_text("not json")
    assert _run("update", "portal", "--public-key-file", str(one)).exit_code == 0
    assert calls[0]["json"] == {"public_keys": [jwk]}
    assert _run("update", "portal", "--public-key-file", str(many)).exit_code == 0
    assert [key["kid"] for key in calls[1]["json"]["public_keys"]] == ["k1", "k2"]
    refused = _run("update", "portal", "--public-key-file", str(junk))
    assert refused.exit_code != 0 and "not a readable JSON key file" in refused.output and len(calls) == 2


def test_update_changes_named_fields_and_zero_clears_a_limit(calls: List[Dict[str, Any]]) -> None:
    changed = _run("update", "portal", "--monthly-limit-usd", "0", "--max-token-seconds", "900")
    assert changed.exit_code == 0, changed.output
    assert (calls[0]["method"], calls[0]["url"]) == ("PATCH", f"{URL}/portal")
    assert calls[0]["json"] == {"monthly_limit_usd": 0.0, "max_token_seconds": 900}
    nothing = _run("update", "portal")
    assert nothing.exit_code != 0 and "Nothing to change" in nothing.output and len(calls) == 1


def test_people_reads_one_page_or_every_page(calls: List[Dict[str, Any]]) -> None:
    one = _run("people", "portal", "--limit", "1")
    assert one.exit_code == 0, one.output
    assert "(1 of 2)" in one.output and "idp:portal:u1 Ada" in one.output and "--all" in one.output
    assert (calls[0]["method"], calls[0]["url"], calls[0]["params"]) == ("GET", f"{URL}/portal/people", {"limit": "1"})
    every = _run("people", "portal", "--all", "--tenant-id", "globex")
    assert "(2 of 2)" in every.output and "idp:portal:u2" in every.output and "--all" not in every.output
    assert [c["params"] for c in calls[1:]] == [
        {"tenant_id": "globex", "limit": "50"}, {"tenant_id": "globex", "limit": "50", "cursor": "next"}]


def test_disable_enable_and_delete(calls: List[Dict[str, Any]]) -> None:
    assert "Disabled identity provider portal" in _run("disable", "portal").output
    assert "Enabled identity provider portal" in _run("enable", "portal").output
    assert "Deleted identity provider portal" in _run("delete", "portal").output
    assert [(c["method"], c["url"], c.get("json")) for c in calls] == [
        ("PATCH", f"{URL}/portal", {"disabled": True}), ("PATCH", f"{URL}/portal", {"disabled": False}),
        ("DELETE", f"{URL}/portal", None)]
