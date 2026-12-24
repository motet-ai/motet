"""
Motet - HTTP Vault Client Seat Lease Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    A seat stores and deletes through /api/v1/vault/store and /delete
    beside the resolve URL, for its command's principal with the running
    command's grant, drops cached reads of the
    key, and answers False when the API refuses or is down.

    A Firecracker seat reads the vault through /api/v1/vault/resolve with
    its lease: it names the principal it resolves for, hits are cached process-wide (callers build a client per
    command) and keyed by who asks, and a miss that is not "not found"
    says why; the API's own time is read from ``Server-Timing``; a first
    unwrap fetches only the current KEK. The encryption service reports an
    unreachable API as such
    and reads the previous tenant KEK after a rotation. A refused lease marks
    the worker unhealthy once per lease. The token is read only from
    MOTET_VAULT_AUTH_TOKEN. A resolve on a connection the API already
    closed is sent once more.

Dependencies:
    - motet.core.security.seat_vault_client: the resolve client and its
      process-wide cache (reset_http_vault_cache)
    - motet.core.security.encryption_service.EncryptionService: tenant KEK
      reads in lease mode
    - portal_request, monkeypatched at motet.core.tools.portal_http, records
      each POST and answers canned JSON at a chosen status

Usage:
    pytest tests/unit/core/security/test_seat_vault_client.py -q

Notes:
    - An autouse fixture clears the cache before and after each test.
    - MOTET_VAULT_RESOLVE_URL and MOTET_VAULT_AUTH_TOKEN put the encryption
      service in lease mode.
    - _api returns the recorded posts as {json, auth} so a test can assert
      the credential_key and principal sent.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any, Dict, List

import httpx
import pytest

from motet.core.security import seat_vault_client as hv
from motet.core.security.record_errors import VaultUnavailable

URL = "http://10.0.0.1:8000/api/v1/vault/resolve"


@pytest.fixture(autouse=True)
def _clean_cache():
    hv.reset_http_vault_cache()
    yield
    hv.reset_http_vault_cache()


def _api(monkeypatch, answer: Dict[str, Any], status_code: int = 200) -> List[Dict[str, Any]]:
    posts: List[Dict[str, Any]] = []

    def _request(method, url, **kw):
        posts.append({"json": kw.get("json"), "auth": kw["headers"]["Authorization"], "headers": dict(kw["headers"])})
        return SimpleNamespace(status_code=status_code, text=json.dumps(answer), headers={})

    monkeypatch.setattr("motet.core.tools.portal_http.portal_request", _request)
    return posts


def test_a_lease_names_the_principal_it_resolves_for(monkeypatch) -> None:
    posts = _api(monkeypatch, {"ok": True, "found": True, "credential_data": {"access_token": "t"}})
    context = SimpleNamespace(project_id="default", principal_id="user-1")
    seat = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    assert seat.get_credential("google_oauth_token", context) == {"access_token": "t"}
    assert posts[-1]["json"] == {"credential_key": "google_oauth_token", "project_id": "default", "principal_id": "user-1"}


def test_a_read_for_one_server_names_it_and_is_cached_for_that_server_only(monkeypatch) -> None:
    """The organization's lockbox names the server its read is for; the vault judges that server's use, so a hit
    for one server never answers a read for another."""
    posts = _api(monkeypatch, {"ok": True, "found": True, "credential_data": {"value": "v"}})
    seat = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    for server in ("mcp:github", "mcp:github", "mcp:gh-triage"):
        context = SimpleNamespace(project_id="default", principal_id="triage/bot",
                                  metadata={hv.LOCKBOX_CONSUMER: server})
        seat.get_credential("lockbox:org:github:acme:_all", context)
    assert [p["json"].get("consumer") for p in posts] == ["mcp:github", "mcp:gh-triage"]
    seat.get_credential("lockbox:org:github:acme:_all", SimpleNamespace(project_id="default", principal_id="x"))
    assert "consumer" not in posts[-1]["json"]


def test_hits_are_shared_by_every_client_in_the_process_and_keyed_by_who_asks(monkeypatch) -> None:
    posts = _api(monkeypatch, {"ok": True, "found": True, "credential_data": {"key": "k"}})
    hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")._resolve("encryption:tenant:acme")
    hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")._resolve("encryption:tenant:acme")  # a second client
    assert len(posts) == 1
    hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")._resolve("github_personal_token", principal_id="user-2")
    hv.HttpVaultClient(resolve_url=URL, auth_token="sl_other-lease")._resolve("encryption:tenant:acme")
    assert len(posts) == 3  # another principal, another lease: not the same entry
    assert "sl_lease" not in repr(hv._CACHE)  # keyed by the token's hash
    assert hv.reset_http_vault_cache() == 3
    hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")._resolve("encryption:tenant:acme")
    assert len(posts) == 4


def test_misses_are_not_cached_and_an_outage_raises_naming_why(monkeypatch) -> None:
    posts = _api(monkeypatch, {"ok": True, "found": False})
    client = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    assert client._resolve("nope") is None and client.last_failure == ""
    assert client._resolve("nope") is None and len(posts) == 2

    _api(monkeypatch, {"detail": "Invalid, expired or revoked seat lease"}, status_code=401)
    with pytest.raises(VaultUnavailable) as dead_lease:
        client._resolve("encryption:tenant:acme")
    assert "401" in dead_lease.value.reason and "lease" in client.last_failure

    def _down(*a, **k):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr("motet.core.tools.portal_http.portal_request", _down)
    with pytest.raises(VaultUnavailable) as down:
        client._resolve("encryption:tenant:acme")
    assert "ConnectError" in down.value.reason and URL in client.last_failure


@pytest.mark.parametrize("answer, status_code", [
    ({"detail": "unavailable", "code": "unavailable"}, 503),
    ({"ok": False, "found": False, "error_code": "internal_error"}, 200),
], ids=["api-503", "not-ok"])
def test_get_credential_raises_when_the_api_could_not_read_the_vault(monkeypatch, answer, status_code) -> None:
    _api(monkeypatch, answer, status_code=status_code)
    client = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    with pytest.raises(VaultUnavailable):
        client.get_credential("github_api_key", SimpleNamespace(principal_id="", project_id=None))
    with pytest.raises(VaultUnavailable):
        client.get_api_key("github", SimpleNamespace(principal_id="", project_id=None))


@pytest.mark.parametrize("data, expected", [({"api_key": "sk-1"}, "sk-1"), ({"key": "sk-1"}, None)],
                         ids=["api_key", "other-field"])
def test_get_api_key_reads_the_api_key_field_only(monkeypatch, data, expected) -> None:
    _api(monkeypatch, {"ok": True, "found": True, "credential_data": data})
    hv.reset_http_vault_cache()
    client = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    assert client.get_api_key("weather", SimpleNamespace(principal_id="", project_id=None)) == expected


def test_a_refused_resolve_is_none_not_an_outage(monkeypatch) -> None:
    _api(monkeypatch, {"detail": "A bundle seat cannot resolve a provider key"}, status_code=403)
    client = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    assert client.get_credential("openai_api_key", SimpleNamespace(principal_id="", project_id=None)) is None
    assert "403" in client.last_failure


def test_a_read_on_a_persons_behalf_refused_for_its_grant_raises_never_reads_as_absent(monkeypatch) -> None:
    """A missing or expired grant is a read that could not be made: never "the person has no entry", which would
    send the person to connect an account they have."""
    from motet.core.security.record_errors import UserGrantRefused

    _api(monkeypatch, {"detail": "user grant refused: missing"}, status_code=403)
    client = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    with pytest.raises(UserGrantRefused):
        client.get_credential("oauth:tokens:google_workspace:acme:default:ada",
                              SimpleNamespace(project_id="default", principal_id="ada"))
    assert isinstance(UserGrantRefused("k", None, "r"), VaultUnavailable)
    # Another refusal on a person's behalf still answers None.
    _api(monkeypatch, {"detail": "This entry is not shared with that principal"}, status_code=403)
    assert client.get_credential("lockbox:org:github:acme:_all",
                                 SimpleNamespace(project_id="default", principal_id="ada")) is None


def test_a_resolve_on_a_connection_the_api_closed_is_sent_once_more(monkeypatch) -> None:
    calls: List[str] = []

    def _stale_then_ok(method, url, **kw):
        calls.append(url)
        if len(calls) == 1:
            raise httpx.ReadError("connection reset")
        return SimpleNamespace(status_code=200, text=json.dumps({"ok": True, "found": True, "credential_data": {"k": 1}}), headers={})

    monkeypatch.setattr("motet.core.tools.portal_http.portal_request", _stale_then_ok)
    client = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    assert client._resolve("encryption:tenant:acme") == {"k": 1} and len(calls) == 2

    def _always_stale(method, url, **kw):
        calls.append(url)
        raise httpx.ReadError("connection reset")

    hv.reset_http_vault_cache()
    calls.clear()
    monkeypatch.setattr("motet.core.tools.portal_http.portal_request", _always_stale)
    with pytest.raises(VaultUnavailable):
        client._resolve("encryption:tenant:acme")
    assert len(calls) == 2 and "ReadError" in client.last_failure


def test_the_encryption_service_reports_an_unreachable_api_as_such(monkeypatch) -> None:
    """On a seat's wake path the API is a dependency; its failure must not read as a provisioning bug."""
    from motet.core.security.encryption_service import EncryptionError, EncryptionService

    monkeypatch.setenv("MOTET_VAULT_RESOLVE_URL", URL)
    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", "sl_lease")

    def _down(*a, **k):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr("motet.core.tools.portal_http.portal_request", _down)
    service = EncryptionService()
    with pytest.raises(EncryptionError, match="vault resolve failed: ConnectError"):
        service.get_tenant_key("acme")


def test_lease_mode_reads_a_kept_key_version_after_a_rotation(monkeypatch) -> None:
    """A lease-mode seat still reads what an older key version wrapped: it asks for that version's row."""
    import base64

    from motet.core.security.encryption_service import EncryptionService
    from motet.core.security.tenant_key_versions import KeyRow, fingerprint

    monkeypatch.setenv("MOTET_VAULT_RESOLVE_URL", URL)
    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", "sl_lease")
    old_key, new_key = bytes(range(32)), bytes(range(32, 64))
    rows = {"encryption:tenant:acme": KeyRow(key=new_key, version=2, versions={1: fingerprint(old_key)}).to_data(),
            "encryption:tenant:acme:v1": {"key": base64.b64encode(old_key).decode(), "version": 1}}
    posts: List[Dict[str, Any]] = []

    def _request(method, url, **kw):
        posts.append({"json": kw.get("json")})
        data = rows[kw["json"]["credential_key"]]
        return SimpleNamespace(status_code=200, text=json.dumps({"ok": True, "found": True, "credential_data": data}),
                               headers={})

    monkeypatch.setattr("motet.core.tools.portal_http.portal_request", _request)
    service = EncryptionService()
    assert service.version_key("acme", 1) == old_key
    assert service.version_key("acme", 1) == old_key  # cached
    assert [p["json"]["credential_key"] for p in posts] == ["encryption:tenant:acme", "encryption:tenant:acme:v1"]


def test_a_seat_that_missed_a_rotation_opens_a_record_wrapped_under_the_new_key(monkeypatch) -> None:
    """A wrap that names a key the seat's cached row does not know makes it ask the vault again, past its own
    cache of resolve answers: the record opens, it is not reported as unreadable."""
    from motet.core.security.encryption_service import EncryptionService
    from motet.core.security.tenant_key_versions import KeyRow, encode_key, fingerprint

    monkeypatch.setenv("MOTET_VAULT_RESOLVE_URL", URL)
    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", "sl_lease")
    old_key, new_key = bytes(range(32)), bytes(range(32, 64))
    rows = {"encryption:tenant:acme": {"key": encode_key(old_key)}}
    asked: List[str] = []

    def _request(method, url, **kw):
        asked.append(kw["json"]["credential_key"])
        data = rows[kw["json"]["credential_key"]]
        return SimpleNamespace(status_code=200, text=json.dumps({"ok": True, "found": True, "credential_data": data}),
                               headers={})

    monkeypatch.setattr("motet.core.tools.portal_http.portal_request", _request)
    seat = EncryptionService()
    assert seat.get_tenant_key("acme") == old_key  # the seat's row, and its resolve answer, are cached

    # The platform rotates; the seat hears nothing.
    rows["encryption:tenant:acme"] = KeyRow(key=new_key, version=2, versions={1: fingerprint(old_key)}).to_data()
    rows["encryption:tenant:acme:v1"] = {"key": encode_key(old_key), "version": 1}
    monkeypatch.delenv("MOTET_VAULT_RESOLVE_URL")
    platform = EncryptionService(vault_service=SimpleNamespace())
    platform._key_cache["acme"] = (KeyRow.from_data(rows["encryption:tenant:acme"]), time.monotonic())
    wrapped = platform.wrap_key(bytes(32), "acme")

    assert seat.unwrap_key(wrapped) == bytes(32)
    assert asked == ["encryption:tenant:acme", "encryption:tenant:acme"]


def test_a_first_unwrap_fetches_only_the_current_kek(monkeypatch) -> None:
    """A kept version is asked for only when the wrap names it."""
    import base64

    from motet.core.security.encryption_service import EncryptionService

    monkeypatch.setenv("MOTET_VAULT_RESOLVE_URL", URL)
    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", "sl_lease")
    key = bytes(range(32))
    posts = _api(monkeypatch, {"ok": True, "found": True, "credential_data": {"key": base64.b64encode(key).decode()}})
    service = EncryptionService()
    dek = bytes(32)
    assert service.unwrap_key(service.wrap_key(dek, "acme")) == dek
    assert [post["json"]["credential_key"] for post in posts] == ["encryption:tenant:acme"]


def test_the_api_time_is_read_from_server_timing() -> None:
    assert hv._server_total_ms("auth;dur=0.4, find;dur=2.0, total;dur=12.5") == 12.5
    assert hv._server_total_ms(None) is None and hv._server_total_ms("total;desc=x") is None


def test_a_refused_lease_takes_the_worker_out_of_routing_once_per_lease(monkeypatch) -> None:
    """A seat that cannot fetch its tenant key must not keep looking ready."""
    _api(monkeypatch, {"ok": False}, status_code=401)
    marked: List[tuple] = []
    readiness = SimpleNamespace(update_worker_state=lambda worker_id, state: marked.append((worker_id, state.value)))
    monkeypatch.setattr("motet.core.distributed.worker_readiness.get_readiness_service", lambda: readiness)
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "core_seat1")
    monkeypatch.setattr(hv, "_lease_rejected_reported", set())
    context = SimpleNamespace(project_id="default", principal_id="user-1")

    seat = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_dead")
    with pytest.raises(VaultUnavailable):
        seat.get_credential("tenant_kek", context)
    assert "401" in seat.last_failure
    with pytest.raises(VaultUnavailable):
        seat.get_credential("tenant_kek", context)
    assert marked == [("core_seat1", "unhealthy")]  # once for this lease
    with pytest.raises(VaultUnavailable):
        hv.HttpVaultClient(resolve_url=URL, auth_token="sl_next").get_credential("tenant_kek", context)
    assert marked[-1] == ("core_seat1", "unhealthy") and len(marked) == 2  # a new lease reports again


def test_the_token_comes_only_from_motet_vault_auth_token(monkeypatch) -> None:
    """Without MOTET_VAULT_AUTH_TOKEN the client refuses to start."""
    monkeypatch.delenv("MOTET_VAULT_AUTH_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="MOTET_VAULT_AUTH_TOKEN"):
        hv.HttpVaultClient(resolve_url=URL)
    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", "sl_lease")
    assert hv.HttpVaultClient(resolve_url=URL).auth_token == "sl_lease"



def test_a_seat_presents_the_running_commands_grant_only_on_a_users_behalf(monkeypatch) -> None:
    from motet.core.security.user_grant_token import USER_GRANT_HEADER, UserGrantToken
    from motet.core.workers import invoker_context as ic

    posts = _api(monkeypatch, {"ok": True, "found": True, "credential_data": {"access_token": "t"}})
    seat = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    grant = UserGrantToken("e30.eyJzdWIiOiJ1c2VyLTEifQ.sig")
    token = ic.set_current_user_grant(grant)
    try:
        seat.get_credential("google_oauth_token", SimpleNamespace(project_id="default", principal_id="user-1"))
        assert posts[-1]["headers"][USER_GRANT_HEADER] == grant.reveal()
        seat._resolve("encryption:tenant:acme")  # as itself: no grant sent
        assert USER_GRANT_HEADER not in posts[-1]["headers"]
    finally:
        ic.reset_current_user_grant(token)


def _writes(monkeypatch, status_code: int = 200, answer: Dict[str, Any] = None) -> List[Dict[str, Any]]:
    posts: List[Dict[str, Any]] = []

    def _request(method, url, **kw):
        posts.append({"url": url, "json": kw.get("json"), "headers": dict(kw["headers"])})
        return SimpleNamespace(status_code=status_code, text=json.dumps(answer if answer is not None else {"ok": True}), headers={})

    monkeypatch.setattr("motet.core.tools.portal_http.portal_request", _request)
    return posts


def test_a_seat_stores_and_deletes_beside_the_resolve_url_for_its_commands_principal(monkeypatch) -> None:
    from motet.core.security.user_grant_token import USER_GRANT_HEADER, UserGrantToken
    from motet.core.workers import invoker_context as ic

    posts = _writes(monkeypatch)
    seat = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    context = SimpleNamespace(project_id="default", principal_id="user-1")
    grant = UserGrantToken("e30.eyJzdWIiOiJ1c2VyLTEifQ.sig")
    token = ic.set_current_user_grant(grant)
    try:
        assert seat.store_credential("audit-test-key", {"api_key": "v"}, context) is True
        assert seat.delete_credential("audit-test-key", context) is True
    finally:
        ic.reset_current_user_grant(token)
    store, delete = posts
    assert store["url"] == "http://10.0.0.1:8000/api/v1/vault/store"
    assert store["json"] == {
        "credential_key": "audit-test-key", "credential_data": {"api_key": "v"}, "credential_type": "custom",
        "scope": "principal", "principal_id": "user-1",
    }
    assert store["headers"]["Authorization"] == "Bearer sl_lease"
    assert store["headers"][USER_GRANT_HEADER] == grant.reveal()
    assert delete["url"] == "http://10.0.0.1:8000/api/v1/vault/delete"
    assert delete["json"] == {"credential_key": "audit-test-key", "principal_id": "user-1"}


def test_a_write_drops_the_cached_read_of_its_key(monkeypatch) -> None:
    reads = _api(monkeypatch, {"ok": True, "found": True, "credential_data": {"api_key": "old"}})
    seat = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    seat._resolve("audit-test-key")
    seat._resolve("other-key")
    assert len(reads) == 2 and len(hv._CACHE) == 2
    _writes(monkeypatch)
    seat.store_credential("audit-test-key", {"api_key": "new"}, SimpleNamespace(principal_id=None))
    assert len(hv._CACHE) == 1  # other-key stays cached
    assert seat.clear_cached_credential("", "other-key") == 1 and not hv._CACHE


def test_a_refused_or_failed_write_answers_false(monkeypatch) -> None:
    seat = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    context = SimpleNamespace(principal_id="user-1")
    _writes(monkeypatch, status_code=403, answer={"detail": "A seat cannot write a platform credential"})
    assert seat.store_credential("openai_api_key", {"api_key": "x"}, context) is False
    _writes(monkeypatch, answer={"ok": False, "error_message": "Nothing deleted"})
    assert seat.delete_credential("missing", context) is False

    def _down(*a, **k):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr("motet.core.tools.portal_http.portal_request", _down)
    assert seat.store_credential("k", {"v": 1}, context) is False


def test_a_seat_asks_the_api_to_check_a_lockbox_entry_and_gets_no_token(monkeypatch) -> None:
    answer = {"ok": True, "outcome": "ok", "expires_at": "2999-01-01T00:00:00", "checked_at": "2026-11-12T18:00:00",
              "error_message": None}
    posts = _api(monkeypatch, answer)
    urls: List[str] = []
    seat = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    monkeypatch.setattr(seat, "_write_url", lambda op: urls.append(op) or f"http://10.0.0.1:8000/api/v1/vault/{op}")
    context = SimpleNamespace(project_id="research", principal_id="ada", tenant_id="acme")
    hv._cache_put(hv._cache_key(URL, "sl_lease", "lockbox:entry:github:acme:research:ada", "research", "ada"), {"value": "old"})
    hv._cache_put(hv._cache_key(URL, "sl_lease", "lockbox:entry:github:acme:_all:ada", "research", "ada"), {"value": "old"})

    assert seat.check_entry("github", context) == {
        "outcome": "ok", "expires_at": "2999-01-01T00:00:00", "checked_at": "2026-11-12T18:00:00",
        "error_message": None}
    assert urls == ["entry-check"]
    assert posts[-1]["json"] == {"entry": "github", "principal_id": "ada", "project_id": "research"}
    assert hv._CACHE == {}  # the entry's cached rows are dropped: the check may have changed them

    _api(monkeypatch, {"detail": "user grant refused: missing"}, status_code=403)
    refused = seat.check_entry("github", context)
    assert refused["outcome"] == "inconclusive" and "403" in refused["error_message"]
    _api(monkeypatch, {"ok": True})  # an answer with no outcome decides nothing
    assert seat.check_entry("github", context)["outcome"] == "inconclusive"
    assert seat.check_entry("github", SimpleNamespace(project_id="research", principal_id="", tenant_id="acme"))[
        "outcome"] == "inconclusive"



def test_a_seat_asks_the_api_to_describe_an_entry_and_gets_no_value(monkeypatch) -> None:
    described = {"entry": "github", "title": "GitHub", "state": "connected", "kind": "token", "scope": "organization",
                 "project_id": None, "account": "ada-lovelace", "last4": "4f2a", "expires_at": None,
                 "checked_at": None, "reconnect_reason": "", "uses": []}
    posts = _api(monkeypatch, described)
    urls: List[str] = []
    seat = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    monkeypatch.setattr(seat, "_write_url", lambda op: urls.append(op) or f"http://10.0.0.1:8000/api/v1/vault/{op}")
    context = SimpleNamespace(project_id="research", principal_id="ada", tenant_id="acme")
    assert seat.describe_entry("github", context) == described
    assert urls == ["entry-describe"]
    assert posts[-1]["json"] == {"entry": "github", "principal_id": "ada", "project_id": "research"}
    assert seat.describe_entry("github", context) == described and len(posts) == 2  # asked each time, never kept
    assert hv._CACHE == {}

    for answer, status in (({"detail": "user grant refused: missing"}, 403), ({"entry": "github"}, 200)):
        _api(monkeypatch, answer, status_code=status)
        with pytest.raises(VaultUnavailable):  # an entry that could not be described is never "no entry"
            seat.describe_entry("github", context)
    monkeypatch.setattr("motet.core.tools.portal_http.portal_request",
                        lambda *a, **k: SimpleNamespace(status_code=502, text="<html>bad gateway</html>", headers={}))
    with pytest.raises(VaultUnavailable):
        seat.describe_entry("github", context)


def test_a_seat_keeps_where_a_sign_in_reaches_briefly_and_a_failure_too(monkeypatch) -> None:
    reach = {"known": True, "title": "GitHub", "install_url": "https://github.com/x",
             "installations": [{"account": "acme-corp", "repositories": "selected"}]}
    posts = _api(monkeypatch, reach)
    urls: List[str] = []
    seat = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    monkeypatch.setattr(seat, "_write_url", lambda op: urls.append(op) or f"http://10.0.0.1:8000/api/v1/vault/{op}")
    context = SimpleNamespace(project_id="research", principal_id="ada", tenant_id="acme")
    assert seat.entry_reach("github", context) == reach and urls == ["entry-reach"]
    assert posts[-1]["json"] == {"entry": "github", "principal_id": "ada", "project_id": "research"}
    assert seat.entry_reach("github", context) == reach and len(posts) == 1  # kept
    grace = SimpleNamespace(project_id="research", principal_id="grace", tenant_id="acme")
    assert seat.entry_reach("github", grace) == reach and len(posts) == 2  # per person
    assert hv.ENTRY_REACH_TTL_SECONDS <= 30  # a person who installs the app is not told for long that it is not

    # A new sign-in (a change to either row) drops what was kept.
    assert seat.evict_credential("lockbox:entry:github:acme:_all:ada") >= 1
    assert seat.entry_reach("github", context) == reach and len(posts) == 3

    for answer, status in (({"detail": "user grant refused: missing"}, 403), ({"ok": True}, 200)):
        hv.reset_http_vault_cache()
        posts = _api(monkeypatch, answer, status_code=status)
        with pytest.raises(VaultUnavailable):
            seat.entry_reach("github", context)
        assert seat.entry_reach("github", context) == {"known": False} and len(posts) == 1  # not asked at every call


def test_a_seat_asks_the_api_to_remove_the_entry_in_use(monkeypatch) -> None:
    from motet.core.security.lockbox import LockboxError

    posts = _api(monkeypatch, {"removed": True, "scope": "organization"})
    urls: List[str] = []
    seat = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    monkeypatch.setattr(seat, "_write_url", lambda op: urls.append(op) or f"http://10.0.0.1:8000/api/v1/vault/{op}")
    context = SimpleNamespace(project_id="research", principal_id="ada", tenant_id="acme")
    for key in ("lockbox:entry:github:acme:research:ada", "lockbox:entry:github:acme:_all:ada"):
        hv._cache_put(hv._cache_key(URL, "sl_lease", key, "state:research:mcp:github", "ada"), {"state": "connected"})

    assert seat.remove_entry("github", context) == "organization"
    assert urls == ["entry-remove"]
    assert posts[-1]["json"] == {"entry": "github", "principal_id": "ada", "project_id": "research"}
    assert hv._CACHE == {}  # what this seat kept about the entry is dropped

    _api(monkeypatch, {"removed": False, "scope": ""})
    assert seat.remove_entry("github", context) is None  # the person had none there
    _api(monkeypatch, {"detail": "The linear sign-in was not removed: the provider refused"}, status_code=400)
    with pytest.raises(LockboxError, match="was not removed"):
        seat.remove_entry("linear", context)
    _api(monkeypatch, {"detail": "Only a worker seat describes or removes a person's entry"}, status_code=403)
    with pytest.raises(VaultUnavailable):
        seat.remove_entry("github", context)


def test_a_seat_is_told_the_scopes_a_skills_bundle_lacks_and_asks_again_next_time(monkeypatch) -> None:
    lacking = {"state": "needs_scopes", "kind": "sign_in", "scope": "organization", "segment": "_all",
               "reason": "scopes_missing", "revision": "r1", "access": "",
               "missing_scopes": ["https://www.googleapis.com/auth/drive"]}
    posts = _api(monkeypatch, lacking)
    seat = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    context = SimpleNamespace(project_id="research", principal_id="ada", tenant_id="acme")
    assert seat.entry_state("google_workspace", "bundle:g", context) == lacking
    assert seat.entry_state("google_workspace", "bundle:g", context) == lacking and len(posts) == 2  # never kept


def test_a_seat_is_told_the_level_a_workspaces_or_a_skills_use_is_at(monkeypatch) -> None:
    """The agent words a level from this answer, so the level the API answered is the one the seat reads: a chat
    the person allowed to write is not told "read only", nor a skill they held to read "read and write"."""
    for consumer, level in (("conversation:c1", "write"), ("bundle:reviews", "read")):
        hv._CACHE.clear()
        answer = {"state": "connected", "kind": "token", "scope": "organization", "segment": "_all", "reason": "",
                  "revision": "r1", "access": level, "missing_scopes": []}
        _api(monkeypatch, answer)
        seat = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
        context = SimpleNamespace(project_id="research", principal_id="ada", tenant_id="acme")
        assert seat.entry_state("github", consumer, context)["access"] == level
    # An answer with no level (an MCP server's) reads as none, never as a level.
    hv._CACHE.clear()
    _api(monkeypatch, {"state": "connected", "kind": "token"})
    seat = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    context = SimpleNamespace(project_id="research", principal_id="ada", tenant_id="acme")
    assert seat.entry_state("github", "mcp:github", context)["access"] == ""


def test_a_seat_keeps_a_connected_state_briefly_and_asks_again_for_any_other(monkeypatch) -> None:
    connected = {"state": "connected", "kind": "token", "scope": "organization", "segment": "_all", "reason": "",
                 "revision": "9f2c41d0a7b34e6c8d15f0a2b6c7e811", "access": "", "missing_scopes": []}
    posts = _api(monkeypatch, connected)
    seat = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    context = SimpleNamespace(project_id="research", principal_id="ada", tenant_id="acme")
    assert seat.entry_state("github", "mcp:github", context) == connected
    assert posts[-1]["json"] == {"entry": "github", "consumer": "mcp:github", "principal_id": "ada",
                                 "project_id": "research"}
    assert seat.entry_state("github", "mcp:github", context) == connected and len(posts) == 1  # kept
    assert seat.entry_state("github", "mcp:other", context) == connected and len(posts) == 2  # per consumer
    assert hv.ENTRY_STATE_TTL_SECONDS <= 60 and "value" not in repr(hv._CACHE)

    # A change to either of the entry's rows drops what was kept.
    assert seat.evict_credential("lockbox:entry:github:acme:_all:ada") >= 1
    assert seat.entry_state("github", "mcp:github", context) == connected and len(posts) == 3

    hv.reset_http_vault_cache()
    waiting = {"state": "needs_consent", "kind": "token", "scope": "organization", "segment": "_all", "reason": ""}
    posts = _api(monkeypatch, waiting)
    assert seat.entry_state("github", "mcp:github", context)["state"] == "needs_consent"
    assert seat.entry_state("github", "mcp:github", context)["state"] == "needs_consent" and len(posts) == 2

    for answer, status in (({"detail": "user grant refused: missing"}, 403), ({"ok": True}, 200)):
        _api(monkeypatch, answer, status_code=status)
        with pytest.raises(VaultUnavailable):  # a state that is not known is never guessed
            seat.entry_state("github", "mcp:github", context)


def test_a_bundle_seat_asks_the_api_to_use_an_entry_and_keeps_nothing(monkeypatch) -> None:
    from motet.core.seat import tenant_log

    masked: List[str] = []
    monkeypatch.setattr(tenant_log, "register_secret", masked.append)
    token = "ghp_secretsecretsecret4f2a"
    connected = {"state": "connected", "value": token, "kind": "token", "account": "octocat",
                 "expires_at": "2999-01-01T00:00:00", "reason": "", "missing_scopes": [], "title": "GitHub",
                 "bundle_id": "crm-tools", "publisher": "acme", "hosts": ["api.github.com"]}
    posts = _api(monkeypatch, connected)
    seat = hv.HttpVaultClient(resolve_url=URL, auth_token="sl_lease")
    context = SimpleNamespace(project_id="research", principal_id="ada", tenant_id="acme", command_id="cmd-1",
                              task_id="task-1", conversation_id="conv-1")
    assert seat.entry_use("github", context) == connected
    # It names the entry, the person and the command: never a consumer or a bundle, which the API takes from the lease.
    assert posts[-1]["json"] == {"entry": "github", "principal_id": "ada", "project_id": "research",
                                 "command_id": "cmd-1", "task_id": "task-1", "conversation_id": "conv-1"}
    assert posts[-1]["auth"] == "Bearer sl_lease"
    # Every read asks, so a use the person switched off stops the next one; the value is masked on the seat's log.
    assert seat.entry_use("github", context) == connected and len(posts) == 2
    assert masked == [token, token] and token not in repr(hv._CACHE)

    waiting = {"state": "needs_consent", "value": token, "kind": "token", "title": "GitHub", "bundle_id": "crm-tools",
               "publisher": "acme", "hosts": ["api.github.com"]}
    _api(monkeypatch, waiting)
    answer = seat.entry_use("github", context)
    assert answer["state"] == "needs_consent" and answer["value"] is None  # a value with another state is dropped

    # A sign-in that lacks a scope the manifest names: the scopes reach the card, and no value.
    _api(monkeypatch, {"state": "needs_scopes", "value": None, "kind": "sign_in", "reason": "scopes_missing",
                       "missing_scopes": ["gmail.send"], "title": "Google Workspace", "bundle_id": "mail-tools"})
    answer = seat.entry_use("google_workspace", context)
    assert (answer["state"], answer["value"], answer["missing_scopes"]) == ("needs_scopes", None, ["gmail.send"])

    _api(monkeypatch, {"detail": "the installed version of crm-tools does not name the entry github"}, status_code=403)
    with pytest.raises(PermissionError, match="does not name the entry github"):
        seat.entry_use("github", context)
    for answer, status in (({"detail": "nothing was given"}, 503), ({"ok": True}, 200),
                           ({"state": "connected", "value": None}, 200)):
        _api(monkeypatch, answer, status_code=status)
        with pytest.raises(VaultUnavailable):  # never answered as a state, never as an entry with no value
            seat.entry_use("github", context)

