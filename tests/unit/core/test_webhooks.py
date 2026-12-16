"""
Motet - Webhook tests: signatures, sources, receiving, the API, matching

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    ``motet_sdk.webhooks`` verifies GitHub, Stripe and generic signatures
    (a wrong or stale one is refused) and normalizes event types; a source
    is registered with a generated or supplied secret kept in the vault
    under ``webhook:{source}``, which ``motet.vault`` refuses; ``receive``
    appends a verified delivery to the tenant's stream as
    ``webhook.{source}.{type}`` with ``publisher: webhook``, the source's
    project (an active project of the tenant, ``default`` unless named)
    and an event id stable across the sender's retries, drops a duplicate, refuses a
    disabled source, an oversized body and a source past its rate, and
    takes a service account's unsigned post; the API's ingest and
    management routes answer as documented; a handler that observes a
    webhook kind receives it in either observe scope as
    ``WebhookReceived``.

Dependencies:
    - motet_sdk.webhooks / event_matching / event_catalog / vault_ids
    - motet.core.event_handlers.webhooks: sources and receiving
    - motet.interfaces.api.v1.events / webhooks: the routes
    - tests.fixtures.memory_redis: MemoryRedis

Usage:
    pytest tests/unit/core/test_webhooks.py -q
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any, Dict

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motet_sdk import webhooks as sdk
from motet_sdk.webhooks import WebhookRefused

from motet.core.event_handlers import keys, webhooks
from motet.core.types import Principal
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

SECRET = "whsec_test_secret_0123456789"
BODY = json.dumps({"action": "opened", "number": 7}).encode()


def _github(body: bytes = BODY, secret: str = SECRET, delivery: str = "d-1") -> Dict[str, str]:
    return {"X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
            "X-GitHub-Event": "pull_request", "X-GitHub-Delivery": delivery}


def _stripe(body: bytes, t: int, secret: str = SECRET) -> Dict[str, str]:
    sig = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return {"Stripe-Signature": f"t={t},v1={sig}"}


# --- signatures ---


def test_each_kind_verifies_its_senders_signature() -> None:
    assert sdk.verify("github", SECRET, _github(), BODY) == sdk.Verified("pull_request", "d-1")
    stripe_body = json.dumps({"id": "evt_1", "type": "invoice.payment_failed"}).encode()
    assert sdk.verify("stripe", SECRET, _stripe(stripe_body, 1000), stripe_body, now=1100) == sdk.Verified(
        "invoice_payment_failed", "evt_1")
    headers = sdk.sign_generic(SECRET, BODY, event_type="Order.Created", delivery_id="o-9", timestamp=1000)
    assert sdk.verify("generic", SECRET, headers, BODY, now=1001) == sdk.Verified("order_created", "o-9")


@pytest.mark.parametrize("case", ["wrong secret", "tampered body", "no signature", "stale stripe", "stale generic"])
def test_a_bad_or_old_signature_is_refused(case: str) -> None:
    with pytest.raises(WebhookRefused) as refused:
        if case == "wrong secret":
            sdk.verify("github", SECRET, _github(secret="other-secret-0123456"), BODY)
        elif case == "tampered body":
            sdk.verify("github", SECRET, _github(), BODY + b" ")
        elif case == "no signature":
            sdk.verify("generic", SECRET, {}, BODY)
        elif case == "stale stripe":
            body = json.dumps({"id": "evt_1", "type": "x"}).encode()
            sdk.verify("stripe", SECRET, _stripe(body, 1000), body, now=1000 + sdk.TOLERANCE_SECONDS + 1)
        else:
            sdk.verify("generic", SECRET, sdk.sign_generic(SECRET, BODY, timestamp=1000), BODY, now=2000)
    assert refused.value.status == 401


def test_types_and_names() -> None:
    assert sdk.normalize_type("invoice.paid") == "invoice_paid" and sdk.normalize_type("") == "received"
    assert sdk.webhook_kind("shop-orders", "Order Created!") == "webhook.shop-orders.order_created"
    assert sdk.source_name_problem("github") is None and sdk.source_name_problem("Git Hub")


def test_bundle_code_cannot_read_a_webhook_secret() -> None:
    from motet_sdk.vault_ids import vault_platform_refusal, webhook_secret_id

    assert webhook_secret_id("GitHub") == "webhook:github"
    assert "webhook signing secrets" in vault_platform_refusal("get_credential", "webhook:github")
    assert vault_platform_refusal("get_credential", "github") is None


# --- sources and receiving ---


@pytest.fixture()
def redis(monkeypatch: pytest.MonkeyPatch) -> MemoryRedis:
    store = MemoryRedis()
    vault: Dict[str, str] = {}
    monkeypatch.setattr(webhooks, "_store_secret", lambda t, n, s: vault.__setitem__(f"{t}:{n}", s))
    monkeypatch.setattr(webhooks, "_read_secret", lambda t, n: vault.get(f"{t}:{n}", ""))
    monkeypatch.setattr(webhooks, "_delete_secret", lambda t, n: vault.pop(f"{t}:{n}", None))
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: store)
    store.vault = vault  # type: ignore[attr-defined]
    return store


def _stream(redis: MemoryRedis) -> list:
    return [json.loads(f["event"]) for _, f in redis.xrange(keys.stream_key("acme"))]


def test_a_source_receives_signed_deliveries_once(redis: MemoryRedis) -> None:
    record, generated = webhooks.create_source(redis, "acme", "github", kind="github", by="admin")
    assert generated is None or generated.startswith("whsec_")
    with pytest.raises(webhooks.WebhookSourceError):
        webhooks.create_source(redis, "acme", "github", kind="github")
    webhooks.rotate_secret(redis, "acme", "github", secret=SECRET)
    assert redis.vault["acme:github"] == SECRET

    first = webhooks.receive(redis, "acme", "github", _github(), BODY, now=1000)
    again = webhooks.receive(redis, "acme", "github", _github(), BODY, now=1001)
    assert first["accepted"] and first["kind"] == "webhook.github.pull_request"
    assert again == {"accepted": False, "duplicate": True, "delivery_id": "d-1"}
    (event,) = _stream(redis)
    assert event["event_id"] == first["event_id"] and event["provenance"]["publisher"] == "webhook"
    assert record["project_id"] == "default" and event["provenance"]["project_id"] == "default"
    assert event["data"]["payload"] == {"action": "opened", "number": 7} and event["data"]["tenant_id"] == "acme"
    from motet_sdk.event_catalog import WebhookReceived, is_triggerable

    assert is_triggerable(event) and WebhookReceived.model_validate(event).data.type == "pull_request"
    stats = webhooks.list_sources(redis, "acme")[0]["stats"]
    assert stats["accepted"] == "1" and stats["duplicates"] == "1"


def test_what_a_source_refuses(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    webhooks.create_source(redis, "acme", "github", kind="github", secret=SECRET)
    with pytest.raises(WebhookRefused) as bad:
        webhooks.receive(redis, "acme", "github", _github(secret="another-secret-12345"), BODY)
    assert bad.value.status == 401
    monkeypatch.setenv("MOTET_WEBHOOK_MAX_BYTES", "1024")
    big = b"x" * 2000
    with pytest.raises(WebhookRefused) as large:
        webhooks.receive(redis, "acme", "github", _github(big), big)
    assert large.value.status == 413
    monkeypatch.setenv("MOTET_WEBHOOK_PER_MINUTE", "1")
    webhooks.receive(redis, "acme", "github", _github(delivery="d-2"), BODY, now=600.0)
    with pytest.raises(WebhookRefused) as rate:
        webhooks.receive(redis, "acme", "github", _github(delivery="d-3"), BODY, now=601.0)
    assert rate.value.status == 429
    webhooks.set_enabled(redis, "acme", "github", False)
    with pytest.raises(WebhookRefused) as off:
        webhooks.receive(redis, "acme", "github", _github(delivery="d-4"), BODY, now=9000.0)
    assert off.value.status == 404
    assert webhooks.delete_source(redis, "acme", "github") and "acme:github" not in redis.vault
    assert webhooks.list_sources(redis, "acme") == []


def test_a_service_accounts_post_needs_no_signature(redis: MemoryRedis) -> None:
    webhooks.create_source(redis, "acme", "orders", kind="generic", secret=SECRET)
    out = webhooks.receive(redis, "acme", "orders", {"X-Motet-Event": "order.created"}, b'{"id": 1}',
                           authenticated_by="sa-orders")
    assert out["kind"] == "webhook.orders.order_created"
    assert _stream(redis)[0]["provenance"]["principal_id"] == "sa-orders"


# --- the API ---


def _client(router: Any, principal: Any = None) -> TestClient:
    from motet.interfaces.api.shared.auth import get_authenticated_principal

    app = FastAPI()
    app.include_router(router)
    if principal is not None:
        app.dependency_overrides[get_authenticated_principal] = lambda: principal
    return TestClient(app)


def test_the_ingest_route(redis: MemoryRedis) -> None:
    from motet.interfaces.api.v1.events import router

    webhooks.create_source(redis, "acme", "github", kind="github", secret=SECRET)
    client = _client(router)
    ok = client.post("/api/v1/events/github?tenant_id=acme", content=BODY, headers=_github())
    assert ok.status_code == 200 and ok.json()["kind"] == "webhook.github.pull_request"
    assert client.post("/api/v1/events/github?tenant_id=acme", content=BODY,
                       headers=_github(secret="another-secret-12345", delivery="d-x")).status_code == 401
    assert client.post("/api/v1/events/github", content=BODY, headers=_github(delivery="d-y")).status_code == 400
    assert client.post("/api/v1/events/nope?tenant_id=acme", content=BODY, headers=_github()).status_code == 404


def test_a_sources_deliveries_carry_its_project(redis: MemoryRedis) -> None:
    """The handlers that receive a delivery run in the project the source was registered in."""
    record, _ = webhooks.create_source(redis, "acme", "github", kind="github", secret=SECRET, project_id="Sales")
    assert record["project_id"] == "sales"
    webhooks.receive(redis, "acme", "github", _github(), BODY, now=1000)
    (event,) = _stream(redis)
    assert event["provenance"]["project_id"] == "sales"
    with pytest.raises(webhooks.WebhookSourceError):
        webhooks.create_source(redis, "acme", "bad", kind="github", project_id="not a project")
    # A record written without a project reads as the default one.
    assert webhooks.source_project({"name": "old"}) == "default"


def test_the_management_routes(redis: MemoryRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.interfaces.api.v1.webhooks import router

    projects = {("acme", "default"): "active", ("acme", "sales"): "active", ("acme", "old"): "disabled"}
    monkeypatch.setattr("motet.interfaces.api.shared.projects.project_status", lambda t, p: projects.get((t, p)))
    admin = _client(router, Principal(id="acme-admin", roles=["user", "tenant-admin"], tenant_id="acme"))
    created = admin.post("/api/v1/webhooks", json={"name": "github", "kind": "github", "description": "repos"}).json()
    assert created["secret"].startswith("whsec_") and created["url"].endswith("/api/v1/events/github?tenant_id=acme")
    assert created["event_kinds"] == "webhook.github.<type>" and created["project_id"] == "default"
    # A source belongs to one active project of the tenant; its deliveries' handlers run there.
    orders = admin.post("/api/v1/webhooks", json={"name": "orders", "kind": "generic", "project_id": "sales"}).json()
    assert orders["project_id"] == "sales" and webhooks.get_source(redis, "acme", "orders")["project_id"] == "sales"
    for project in ("old", "nowhere"):
        refused = admin.post("/api/v1/webhooks", json={"name": f"x-{project}", "kind": "generic", "project_id": project})
        assert refused.status_code == 404 and webhooks.get_source(redis, "acme", f"x-{project}") is None
    admin.delete("/api/v1/webhooks/orders")
    listed = admin.get("/api/v1/webhooks").json()
    assert [s["name"] for s in listed["sources"]] == ["github"] and "secret" not in listed["sources"][0]
    rotated = admin.post("/api/v1/webhooks/github/rotate", json={"secret": SECRET}).json()
    assert rotated["secret"] is None and redis.vault["acme:github"] == SECRET
    assert admin.patch("/api/v1/webhooks/github", json={"enabled": False}).json()["enabled"] is False
    assert admin.post("/api/v1/webhooks", json={"name": "Bad Name", "kind": "github"}).status_code == 400
    assert admin.delete("/api/v1/webhooks/github").json() == {"deleted": "github"}
    user = _client(router, Principal(id="acme-user", roles=["user"], tenant_id="acme"))
    assert user.get("/api/v1/webhooks").status_code == 403


# --- matching ---


def test_a_handler_that_observes_a_webhook_kind_receives_it_in_either_scope() -> None:
    from motet_sdk.event_matching import handler_problems, handler_matches
    from motet_sdk.permissions import parse_permissions

    event = {"kind": "webhook.github.pull_request", "provenance": {"publisher": "webhook"},
             "data": {"source": "github", "type": "pull_request", "payload": {"action": "opened"}}}
    for scope in ("own", "tenant"):
        assert handler_matches(["webhook.github.*"], {"payload.action": "opened"}, event, namespace="reviewer",
                                    scope=scope)
    forged = {**event, "provenance": {"publisher": "reviewer"}}
    assert not handler_matches(["webhook.github.*"], {}, forged, namespace="reviewer", scope="tenant")
    declared, _ = parse_permissions({"permissions": {"events": {"observe": ["webhook.github.*"]}}})
    handler = {"name": "reviewer.on_pr", "kinds": ["webhook.github.pull_request"], "event_model": "WebhookReceived"}
    assert handler_problems("reviewer", handler, permissions=declared) == []


def test_the_secret_lives_in_the_tenants_vault_under_its_reserved_id(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    calls: Dict[str, Any] = {}

    def store_credential(**kw: Any) -> bool:
        calls["store"] = kw
        return True

    client = SimpleNamespace(
        vault_service=SimpleNamespace(store_credential=store_credential,
                                      delete_credential=lambda cid, pid, tenant_id=None: calls.setdefault("delete", (cid, tenant_id))),
        read_as_runtime=lambda cid, tenant_id=None: ({"secret": "s3cret-0123456789abc"}, "") if cid == "webhook:github" else (None, ""),
        _evict_credential_entries=lambda key, principal_ids=None: calls.setdefault("evicted", key),
    )
    monkeypatch.setattr(webhooks, "_vault", lambda: client)
    webhooks._store_secret("acme", "github", "s3cret-0123456789abc")
    stored = calls["store"]
    assert stored["credential_id"] == "webhook:github" and stored["tenant_id"] == "acme"
    assert stored["scope"].value == "tenant" and stored["credential_data"] == {"secret": "s3cret-0123456789abc"}
    assert calls["evicted"] == "webhook:github"
    assert webhooks._read_secret("acme", "github") == "s3cret-0123456789abc"
    webhooks._delete_secret("acme", "github")
    assert calls["delete"] == ("webhook:github", "acme")
