"""
Motet - Vault Outage Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    A vault read that cannot reach its store raises ``VaultUnavailable``;
    only a row that is absent, denied or expired reads as "no credential".
    These tests cover the vault service, the in-process client, the readers
    built on them (OAuth status and sign-in, the MCP auth pre-check, the MCP
    environment, the previous tenant KEK, the grant signing key, provider
    keys) and the HTTP rendering, so no caller reads an outage as absent.

Dependencies:
    - motet.core.security.record_errors: VaultUnavailable, RecordUnreadable
    - motet.core.security.vault_client / vault_service: the read path
    - motet.core.security.oauth_manager: token reads and the token check
    - motet.core.tools.builtin.lockbox_ask / lockbox_list: the agent's lockbox tools, over a real Lockbox
    - fastapi.testclient: the 503 rendering

Usage:
    pytest tests/unit/core/security/test_vault_unavailable.py -q

Notes:
    - The seat's HttpVaultClient cases live in test_seat_vault_client.py.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import patch

import pytest

from motet.core.commands.base import CommandContext
from motet.core.security.record_errors import RecordUnreadable, VaultUnavailable
from motet.core.security.vault_client import VaultClient, VaultClientConfig
from motet.core.security.vault_service import CredentialAccessResponse, DistributedVaultService, StoredRow
from motet.core.security.lockbox_templates import TemplateSignIn

TOKEN_KEY = "oauth:tokens:google_workspace:acme:default:u1"


class _Service:
    """A vault service that raises ``error`` or answers ``response``; counts the reads."""

    def __init__(self, *, error: Optional[BaseException] = None,
                 response: Optional[CredentialAccessResponse] = None) -> None:
        self.error = error
        self.response = response
        self.reads = 0

    def retrieve_credential(self, request: Any) -> CredentialAccessResponse:
        self.reads += 1
        if self.error is not None:
            raise self.error
        assert self.response is not None
        return self.response


def _client(service: _Service) -> VaultClient:
    return VaultClient(VaultClientConfig(max_retries=3, retry_delay_seconds=0.0, enable_caching=False),
                       vault_service=service)  # type: ignore[arg-type]


def _context() -> CommandContext:
    return CommandContext(task_id="t", principal_id="u1", tenant_id="acme", project_id="default")


# --- the vault service and its client ---


def test_the_vault_service_raises_when_its_store_cannot_be_read() -> None:
    service = DistributedVaultService.__new__(DistributedVaultService)

    def _down(*_a: Any, **_k: Any) -> None:
        raise ConnectionError("valkey down")

    service._find_row = _down  # type: ignore[method-assign]
    from motet.core.security.vault_service import CredentialAccessRequest

    with pytest.raises(VaultUnavailable) as raised:
        service.retrieve_credential(CredentialAccessRequest(principal_id="u1", tenant_id="acme",
                                                            credential_key="github_api_key"))
    assert raised.value.credential_key == "github_api_key" and "ConnectionError" in raised.value.reason


def test_the_client_retries_then_raises_and_never_answers_none_for_an_outage() -> None:
    service = _Service(error=ConnectionError("valkey down"))
    client = _client(service)
    with pytest.raises(VaultUnavailable) as raised:
        client.get_credential("github_api_key", _context())
    assert service.reads == 3 and "ConnectionError" in raised.value.reason
    for read in (client.get_api_key, client.get_bearer_token):
        with pytest.raises(VaultUnavailable):
            read("github", _context())


def test_a_service_outage_is_retried_by_the_client() -> None:
    service = _Service(error=VaultUnavailable("github_api_key", "acme", "ConnectionError: down"))
    with pytest.raises(VaultUnavailable):
        _client(service).get_credential("github_api_key", _context())
    assert service.reads == 3


@pytest.mark.parametrize("message", ["Credential not found: x", "Access denied: insufficient permissions",
                                     "Credential has expired"])
def test_absent_denied_and_expired_rows_are_none(message: str) -> None:
    service = _Service(response=CredentialAccessResponse(success=False, error_message=message))
    assert _client(service).get_credential("x", _context()) is None


def test_an_unreadable_row_raises_at_once() -> None:
    service = _Service(error=RecordUnreadable("vault", "acme/x", "acme", "InvalidToken"))
    with pytest.raises(RecordUnreadable):
        _client(service).get_credential("x", _context())
    assert service.reads == 1


def test_read_as_runtime_still_answers_the_reason() -> None:
    service = _Service(error=ConnectionError("valkey down"))
    data, failure = _client(service).read_as_runtime("provider:openai", tenant_id="acme")
    assert data is None and "ConnectionError" in failure


def _listing_service(rows: Dict[str, Dict[str, Any]], *, down: bool = False) -> DistributedVaultService:
    service = DistributedVaultService.__new__(DistributedVaultService)

    def _list_ids(_homes: Any) -> List[tuple]:
        if down:
            raise ConnectionError("postgres down")
        return [("acme", cid) for cid in rows]

    service._record = SimpleNamespace(list_ids=_list_ids)  # type: ignore[assignment]
    service._read_row = lambda home, cid, stats=None: StoredRow(rows[cid], "cipher", "binding")  # type: ignore[method-assign]
    service._access_fields = lambda home, cid: {}  # type: ignore[method-assign]
    return service


def test_listing_raises_on_an_outage_and_skips_only_a_row_that_does_not_validate() -> None:
    from structlog.testing import capture_logs

    good = {"credential_id": "github_api_key", "credential_type": "api_key", "scope": "tenant", "principal_id": "u1", "tenant_id": "acme"}
    bad = {**good, "credential_id": "broken", "scope": "not-a-scope"}
    with pytest.raises(VaultUnavailable):
        _listing_service({"github_api_key": good}, down=True).list_credentials("u1", tenant_id="acme", include_all=True)
    with capture_logs() as logs:
        listed = _listing_service({"github_api_key": good, "broken": bad}).list_credentials(
            "u1", tenant_id="acme", include_all=True)
    assert [c.credential_id for c in listed] == ["github_api_key"]
    skipped = [e for e in logs if e["event"] == "vault_list_row_metadata_invalid"]
    assert skipped and skipped[0]["credential_id"] == "broken" and skipped[0]["log_level"] == "warning"


# --- OAuth: an outage never sends the user through a sign-in ---


def _oauth_manager(service: _Service) -> Any:
    from motet.core.security.oauth_manager import OAuthManager

    manager = OAuthManager.__new__(OAuthManager)
    manager.vault_client = _client(service)
    return manager


def test_get_tokens_raises_on_an_outage_and_is_none_for_an_absent_row() -> None:
    down = _oauth_manager(_Service(error=ConnectionError("valkey down")))
    with pytest.raises(VaultUnavailable):
        asyncio.run(down.get_tokens("google_workspace", "u1", "acme", "default"))
    absent = _oauth_manager(_Service(response=CredentialAccessResponse(success=False, error_message="Credential not found")))
    assert asyncio.run(absent.get_tokens("google_workspace", "u1", "acme", "default")) is None


def test_a_remote_sign_in_record_that_cannot_be_read_never_falls_back_to_the_catalog() -> None:
    """A remote server's sign-in (the organization's definition that names its server) reads the server's record;
    a vault that cannot say raises rather than sign in with the platform's client."""
    manager = _oauth_manager(_Service(error=ConnectionError("valkey down")))
    with patch("motet.core.security.oauth_manager._template_sign_in",
               return_value=TemplateSignIn.model_construct(**{"auth_url": "a", "token_url": "t"})), \
            patch("motet.core.security.lockbox_services.service_definition",
                  return_value=SimpleNamespace(mcp_server="remote_server")):
        with pytest.raises(VaultUnavailable):
            manager.oauth_config_for("org_remote_server", "acme")




@contextmanager
def _tool_env(manager: Any) -> Iterator[None]:
    """The agent's lockbox tools over a real ``Lockbox`` whose vault is ``manager``'s."""
    import sys

    from motet.core.security.lockbox import Lockbox
    from tests.fixtures.memory_redis import MemoryRedis

    identity = SimpleNamespace(principal_id="u1", tenant_id="acme", project_id="default")
    lockbox = Lockbox(vault=manager.vault_client, oauth=manager, redis=MemoryRedis())
    asking = {"google_workspace": [{"server_id": "google_workspace", "title": "Google Workspace"}]}
    # The package's ``registry`` attribute is the registry object; the module is patched by its own name.
    with patch.object(sys.modules["motet.core.tools.registry"], "get_runtime_stack", return_value=object()), \
            patch("motet.core.workers.invoker_context.resolve_current_identity", return_value=identity), \
            patch("motet.core.security.vault_mcp_integration.person_entry_servers", return_value=asking), \
            patch("motet.core.security.lockbox.get_lockbox", return_value=lockbox):
        yield


def test_lockbox_ask_raises_during_a_vault_outage_instead_of_asking_for_a_sign_in() -> None:
    from motet.core.tools.builtin.lockbox_ask import run

    with _tool_env(_oauth_manager(_Service(error=ConnectionError("valkey down")))):
        with pytest.raises(VaultUnavailable):
            run({"service_id": "google_workspace"})


def test_lockbox_ask_asks_for_a_sign_in_when_the_row_is_absent() -> None:
    from motet.core.tools.builtin.lockbox_ask import run

    absent = _Service(response=CredentialAccessResponse(success=False, error_message="Credential not found"))
    with _tool_env(_oauth_manager(absent)):
        out = run({"service_id": "google_workspace"})
    assert out["auth_required"] is True and (out["state"], out["kind"]) == ("needs_connection", "sign_in")


def test_lockbox_list_shows_an_unchecked_entry_as_unknown_not_as_not_connected() -> None:
    from motet.core.tools.builtin.lockbox_list import run

    with _tool_env(_oauth_manager(_Service(error=ConnectionError("valkey down")))):
        out = run({})
    service = next(entry for entry in out["entries"] if entry["entry"] == "google_workspace")
    assert service["state"] == "unknown" and "VaultUnavailable" in service["state_error"]
    assert out["unknown_count"] == len(out["entries"]) and out["not_connected_count"] == 0
    assert "Could not be checked" in out["message"] and "Not connected" not in out["message"]


# --- the provider's token check ---


@pytest.mark.parametrize("answer", [ConnectionError("no route"), (503, b"busy"), (200, b"not json"), (200, b"[1]")],
                         ids=["unreachable", "5xx", "not-json", "not-an-object"])
def test_a_token_check_without_a_verdict_raises_and_marks_nothing(answer: Any) -> None:
    from motet.core.security.oauth_manager import OAuthManager, TokenValidationUnavailable

    async def _post_form(*_a: Any, **_k: Any) -> Any:
        if isinstance(answer, BaseException):
            raise answer
        return answer

    manager = OAuthManager.__new__(OAuthManager)
    stored: List[Dict[str, Any]] = []

    async def _get_tokens(*_a: Any, **_k: Any) -> Dict[str, Any]:
        return {"access_token": "tok", "refresh_token": "r"}

    async def _store_tokens(**kwargs: Any) -> bool:
        stored.append(kwargs)
        return True

    manager.get_tokens = _get_tokens  # type: ignore[method-assign]
    manager.store_tokens = _store_tokens  # type: ignore[method-assign]
    with patch("motet.core.security.oauth_manager._template_sign_in",
               return_value=TemplateSignIn.model_construct(**{"tokeninfo_url": "https://x/info"})), \
            patch("motet.core.mcp.remote_oauth.post_form", _post_form):
        with pytest.raises(TokenValidationUnavailable):
            asyncio.run(manager.get_oauth_status("google_workspace", "u1", "acme", "default"))
    assert stored == []
    assert not isinstance(TokenValidationUnavailable("s", "r"), ValueError)


def test_a_token_the_provider_rejects_is_marked_for_reconnect() -> None:
    from motet.core.security.oauth_manager import OAuthManager

    async def _post_form(*_a: Any, **_k: Any) -> Any:
        return 401, b'{"error": "invalid_token"}'

    manager = OAuthManager.__new__(OAuthManager)
    with patch("motet.core.security.oauth_manager._template_sign_in",
               return_value=TemplateSignIn.model_construct(**{"tokeninfo_url": "https://x/info"})), \
            patch("motet.core.mcp.remote_oauth.post_form", _post_form):
        valid, info = asyncio.run(manager._test_token_validity("google_workspace", {"access_token": "tok"}))
    assert valid is False and info is None


# --- the MCP auth pre-check ---


@contextmanager
def _auth_check_env(error: BaseException) -> Iterator[None]:
    class _Manager:
        def read_tokens(self, *_args: Any, **_kwargs: Any) -> Any:
            raise error

    from motet.core.security.lockbox import Lockbox

    lockbox = Lockbox(vault=object(), oauth=_Manager(), redis=object())
    with patch("motet.core.security.vault_mcp_integration.get_service_auth_config",
               return_value={"type": "oauth2", "display_name": "Google Workspace"}), \
            patch("motet.core.security.lockbox.get_lockbox", return_value=lockbox):
        yield


def _motet() -> Any:
    return SimpleNamespace(principal_id="u1", tenant_id="acme", project_id="default", task_id="t",
                           conversation_id="c")


def test_the_mcp_auth_check_raises_during_an_outage() -> None:
    from motet.core.commands.builtin.tool import _check_mcp_service_auth

    with _auth_check_env(VaultUnavailable(TOKEN_KEY, "acme", "ConnectionError: down")):
        with pytest.raises(VaultUnavailable):
            _check_mcp_service_auth("google_workspace", _motet())


def test_the_mcp_auth_check_asks_for_a_sign_in_over_an_unreadable_row() -> None:
    from motet.core.commands.builtin.tool import _check_mcp_service_auth

    with _auth_check_env(RecordUnreadable("vault", TOKEN_KEY, "acme", "InvalidToken")):
        answer = _check_mcp_service_auth("google_workspace", _motet())
    assert answer is not None and answer["auth_required"] is True
    assert (answer["state"], answer["reason"]) == ("needs_reconnect", "unreadable")  # the new sign-in replaces it


# --- other readers ---


def test_the_mcp_environment_raises_instead_of_answering_empty() -> None:
    from motet.core.security.vault_mcp_integration import VaultMCPIntegration

    integration = VaultMCPIntegration.__new__(VaultMCPIntegration)

    def _down(*_a: Any, **_k: Any) -> Any:
        raise VaultUnavailable("github_personal_token", "acme", "ConnectionError: down")

    integration.mcp_credentials = _down  # type: ignore[method-assign]
    with pytest.raises(VaultUnavailable):
        integration.get_mcp_environment_variables("github", _context())


def test_a_kept_key_version_that_cannot_be_fetched_raises_and_is_not_cached() -> None:
    import time

    from motet.core.security.encryption_service import EncryptionError, EncryptionService
    from motet.core.security.tenant_key_versions import KeyRow

    service = EncryptionService.__new__(EncryptionService)
    service._key_cache = {"acme": (KeyRow(key=b"\x02" * 32, version=2), time.monotonic())}
    service._version_cache = {}
    service._cache_seconds = 3600
    service._lease_mode = False
    service._system_principal_id = "system"
    service.vault = _Service(error=VaultUnavailable("encryption:tenant:acme:v1", "acme", "down"))
    with pytest.raises(VaultUnavailable):
        service.version_key("acme", 1)
    assert ("acme", 1) not in service._version_cache

    service.vault = _Service(response=CredentialAccessResponse(success=False, error_message="Credential not found"))
    with pytest.raises(EncryptionError, match="no row keeps it"):
        service.version_key("acme", 1)
    assert ("acme", 1) not in service._version_cache


def test_the_grant_signing_key_is_never_minted_over_an_outage() -> None:
    from motet.core.security.user_grant_keys import _read_row
    from motet.core.security.user_grant_token import UserGrantError

    with pytest.raises(UserGrantError) as raised:
        _read_row(_Service(error=VaultUnavailable("platform:user_grant_signing_key", None, "down")))
    assert raised.value.reason == "key_read_failed"


def test_a_process_without_a_vault_client_never_moves_a_tenant_to_the_platform_key() -> None:
    from motet.core.models.provider_keys import ProviderKeyRefused, resolve_provider_key

    with patch("motet.core.security.vault_client.get_vault_client", side_effect=RuntimeError("no master key")):
        with pytest.raises(ProviderKeyRefused) as raised:
            resolve_provider_key(tenant_id="acme", provider="openai", cfg=SimpleNamespace(openai_api_key="sk-platform"))
    assert raised.value.reason == "unreadable"


def test_an_uncaught_outage_answers_503_unavailable() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from motet.interfaces.api.shared.errors import register_error_handlers

    app = FastAPI()
    register_error_handlers(app)

    @app.get("/read")
    async def _read() -> None:
        raise VaultUnavailable("github_api_key", "acme", "ConnectionError: down")

    response = TestClient(app).get("/read")
    assert response.status_code == 503
    body = response.json()
    assert body["code"] == "unavailable" and body["retryable"] is True
    assert "github_api_key" not in response.text
