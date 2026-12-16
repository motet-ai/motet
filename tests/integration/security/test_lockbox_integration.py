"""
Integration test for the Lockbox: each person's own GitHub entry, against a fake check server.

The acceptance story (G11 and the MCP half of G15) on the real vault
(Postgres record, Valkey copy), the real use records, reconnect index and
audit stream, with GitHub's ``/user`` played by a small HTTP server in this
process:

- a person with no entry is answered ``needs_connection``; they save a
  token, the check names their account, and after one Allow the entry is
  used as them;
- a second person in the same project never gets the first person's
  identity;
- when the provider revokes the token, the check marks the entry and a use
  answers ``needs_reconnect``; a new token clears it.

No request leaves the machine: the lockbox's check transport sends every
request to the fake server, whatever address the template names.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterator, List

import httpx
import pytest

from motet.core.security import connection_health as health
from motet.core.security import lockbox as lb
from motet.core.security.vault_client import VaultClient
from motet.core.security.vault_service import (
    CredentialScope,
    CredentialType,
    DistributedVaultService,
)

TENANT = "test_tenant"
PROJECT = "default"
MCP_GITHUB = "mcp:github"


class _FakeGitHub:
    """GitHub's ``GET /user``: a token it knows answers its login, any other 401."""

    def __init__(self) -> None:
        self.logins: Dict[str, str] = {}
        self.seen: List[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 (the handler's name is the protocol's)
                token = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
                outer.seen.append(self.path)
                login = outer.logins.get(token)
                body = json.dumps({"login": login} if login else {"message": "Bad credentials"}).encode()
                self.send_response(200 if login else 401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                if login:
                    self.send_header("GitHub-Authentication-Token-Expiration", "2999-01-01 00:00:00 UTC")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: Any) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class _ToFake(httpx.AsyncBaseTransport):
    """Sends every check request to the fake server, keeping its path and headers."""

    def __init__(self, base_url: str) -> None:
        self._base = httpx.URL(base_url)
        self._inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request.url = request.url.copy_with(scheme=self._base.scheme, host=self._base.host, port=self._base.port)
        request.headers["host"] = f"{self._base.host}:{self._base.port}"
        return await self._inner.handle_async_request(request)


@pytest.fixture(scope="module")
def vault_service() -> DistributedVaultService:
    os.environ.setdefault("MOTET_VAULT_MASTER_KEY", "test-integration-master-key")
    os.environ.setdefault("MOTET_REDIS_URL", "redis://localhost:6379/1")
    service = DistributedVaultService()
    try:
        ok = service.store_credential(
            credential_id="_lockbox_smoke_test", credential_data={"smoke": True},
            credential_type=CredentialType.CUSTOM, scope=CredentialScope.PRINCIPAL,
            principal_id="_smoke", tenant_id=TENANT)
        service.delete_credential("_lockbox_smoke_test", "_smoke", tenant_id=TENANT)
        if not ok:
            pytest.skip("Vault store_credential returned False: vault not operational")
    except Exception as exc:
        pytest.skip(f"Vault not operational: {exc}")
    return service


@pytest.fixture
def github() -> Iterator[_FakeGitHub]:
    fake = _FakeGitHub()
    yield fake
    fake.close()


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.mark.integration
@pytest.mark.requires_redis
@pytest.mark.requires_vault
def test_each_person_uses_their_own_github_entry_and_a_revoked_token_needs_reconnect(
        vault_service: DistributedVaultService, github: _FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.security.vault_cache_observer.hears_vault_changes", lambda tenant_id: False)
    run = uuid.uuid4().hex[:8]
    ada, bob = f"ada-{run}", f"bob-{run}"
    ada_token, bob_token, ada_second = f"ghp_ada_{run}_token4f2a", f"ghp_bob_{run}_token9c1d", f"ghp_ada_{run}_second7e3b"
    github.logins.update({ada_token: "ada-lovelace", bob_token: "bob-builder", ada_second: "ada-lovelace"})
    lockbox = lb.Lockbox(vault=VaultClient(vault_service=vault_service), transport=_ToFake(github.base_url))

    def use(principal: str) -> lb.EntryUse:
        return _run(lockbox.use("github", TENANT, PROJECT, principal, MCP_GITHUB))

    try:
        # G11: no entry, then her own token from the card, then her own login.
        assert use(ada).state == lb.STATE_NEEDS_CONNECTION
        saved = _run(lockbox.save_token("github", TENANT, ada, ada_token))
        assert (saved.account, saved.last4, saved.scope) == ("ada-lovelace", "4f2a", lb.SCOPE_ORGANIZATION)
        assert github.seen == ["/user"]  # the template's path, sent to the fake
        assert use(ada).state == lb.STATE_NEEDS_CONSENT
        lockbox.set_use("github", TENANT, PROJECT, ada, MCP_GITHUB)
        mine = use(ada)
        assert mine.ok and mine.value == ada_token and mine.account == "ada-lovelace"
        described = _run(lockbox.describe("github", TENANT, PROJECT, ada)).to_dict()
        assert ada_token not in json.dumps(described) and described["account"] == "ada-lovelace"

        # A second person in the same project gets the card, never her identity.
        assert use(bob).state == lb.STATE_NEEDS_CONNECTION
        _run(lockbox.save_token("github", TENANT, bob, bob_token))
        lockbox.set_use("github", TENANT, PROJECT, bob, MCP_GITHUB)
        his = use(bob)
        assert his.value == bob_token and his.account == "bob-builder" and his.value != mine.value

        # A token with a typo is refused before it is stored.
        with pytest.raises(lb.TokenRefused):
            _run(lockbox.save_token("github", TENANT, bob, "ghp_not_a_token_github_knows"))
        assert use(bob).value == bob_token

        # G15 (the MCP half): revoked at the provider, then a new token.
        del github.logins[ada_token]
        assert _run(lockbox.check("github", TENANT, PROJECT, ada)).outcome == lb.CHECK_REFUSED
        dead = use(ada)
        assert (dead.state, dead.reason, dead.value) == (lb.STATE_NEEDS_RECONNECT, "check_failed", None)
        marked = [e for e in health.needs_reconnect(TENANT) if e["principal_id"] == ada]
        assert [(e["server_id"], e["project_id"], e["reason"]) for e in marked] == [
            ("github", lb.ALL_PROJECTS, "check_failed")]
        assert use(bob).value == bob_token  # his is untouched
        _run(lockbox.save_token("github", TENANT, ada, ada_second))
        assert use(ada).value == ada_second  # what she allowed stays allowed
        assert not [e for e in health.needs_reconnect(TENANT) if e["principal_id"] == ada]
    finally:
        for principal in (ada, bob):
            try:
                _run(lockbox.remove("github", TENANT, principal))
            except Exception:
                pass
            health.clear(TENANT, "github", lb.ALL_PROJECTS, principal)
