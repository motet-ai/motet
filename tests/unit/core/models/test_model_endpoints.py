"""
Motet - Model Endpoint Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    Model endpoints: the rules an endpoint follows, where a connection may
    go, who may use which endpoint, and a call to a server on this machine
    that answers OpenAI's protocols.

Dependencies:
    - pytest
    - motet.core.models.endpoints / endpoint_addresses / endpoint_client / endpoint_store

Usage:
    pytest tests/unit/core/models/test_model_endpoints.py -q

Notes:
    - The server is a thread on 127.0.0.1 with a free port; calls reach it
      through the same checked client a real endpoint does.
    - Saving an organization's endpoint takes a lock in the unit tests' Valkey.
"""

from __future__ import annotations

import asyncio
import base64
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from motet.core.models import endpoint_store, provider_policy
from motet.core.models.adapters import adapter_registry
from motet.core.models.adapters.async_sdk import build_async_openai, reset_sdk_client_cache
from motet.core.models.adapters.provider_errors import provider_error_from
from motet.core.models.endpoint_addresses import (
    checked_addresses,
    endpoint_address_refusal,
    parse_private_range,
    parse_private_ranges,
    stack_range_refusal,
)
from motet.core.models.endpoints import NO_KEY_PLACEHOLDER, ModelEndpoint
from motet.core.models.provider_keys import KeySource, ProviderKeyRefused, resolve_provider_key
from motet.core.models.provider_policy import PolicyDocument, ProviderTerms, effective
from motet.core.models.registry import get_model_spec, list_models_with_keys
from motet.core.resilience import reset_all_breakers
from motet.core.types import LLMRequest, Message, Principal, StopReason, ThinkingEvent, ToolCallRequest

try:
    import httpcore2
    import httpx2
    import openai
    from httpcore2._backends.auto import AutoBackend

    from motet.core.models.endpoint_client import EndpointAddressRefused, guarded_http_client
except ImportError:
    openai = None

needs_model_sdk = pytest.mark.skipif(
    openai is None, reason="the model SDKs are installed in worker images, not the test image")


def _document(name: str = "acme-gpu", base_url: str = "https://llm.example.com/v1", **extra: Any) -> Dict[str, Any]:
    return {"name": name, "base_url": base_url,
            "models": [{"name": "qwen3:8b", "context_window_tokens": 32768, "thinking": True,
                        "price": {"input_per_mtok": 2.0, "output_per_mtok": 6.0}}], **extra}


class _Vault:
    def __init__(self, rows: Optional[Dict[tuple, Dict[str, Any]]] = None) -> None:
        self.rows = dict(rows or {})
        self.read: List[str] = []

    def read_as_runtime(self, credential_id: str, *, tenant_id: Optional[str], project_id: Optional[str] = None):
        self.read.append(credential_id)
        return self.rows.get((tenant_id, credential_id)), ""

    def store_credential(self, *, credential_id: str, credential_data: Dict[str, Any], tenant_id: str, **_: Any) -> bool:
        self.rows[(tenant_id, credential_id)] = credential_data
        return True

    def delete_credential(self, *, credential_id: str, tenant_id: str, **_: Any) -> bool:
        return self.rows.pop((tenant_id, credential_id), None) is not None


def _org_vault(tenant: str, *documents: Dict[str, Any]) -> _Vault:
    return _Vault({(tenant, endpoint_store.ORGANIZATION_ROW): {"endpoints": list(documents)}})


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch, tmp_path: Any):
    monkeypatch.chdir(tmp_path)  # no operator file unless a test writes one
    for name in ("MOTET_MODEL_ENDPOINTS_FILE", "MOTET_MODEL_ENDPOINT_PRIVATE_RANGES",
                 "MOTET_VAULT_RESOLVE_URL", "MOTET_VAULT_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(provider_policy, "effective_policy", lambda tenant_id: effective(None, None))
    endpoint_store.forget_cached_endpoints()
    reset_sdk_client_cache()
    reset_all_breakers()
    yield
    endpoint_store.forget_cached_endpoints()
    reset_sdk_client_cache()


def _on_a_seat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_VAULT_RESOLVE_URL", "http://vault.invalid/resolve")
    monkeypatch.setenv("MOTET_VAULT_AUTH_TOKEN", "sl_test")


def _operator(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, *documents: Dict[str, Any], ranges: str = "") -> None:
    path = tmp_path / "endpoints.yaml"
    path.write_text(json.dumps({"endpoints": list(documents)}))
    monkeypatch.setenv("MOTET_MODEL_ENDPOINTS_FILE", str(path))
    if ranges:
        monkeypatch.setenv("MOTET_MODEL_ENDPOINT_PRIVATE_RANGES", ranges)
    endpoint_store.forget_cached_endpoints()


def _resolver(*addresses: str):
    def _resolve(host: str, port: int, **_: Any) -> List[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in addresses]

    return _resolve


# ---------------------------------------------------------------------------
# The endpoint itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["openai", "mock", "anthropic", "Acme", "a", "has_underscore", "-x"])
def test_a_name_is_well_formed_and_not_a_built_in_providers(name: str) -> None:
    with pytest.raises(ValueError):
        ModelEndpoint.model_validate(_document(name))


@pytest.mark.parametrize("sign_in", [
    {"api_key": "k", "username": "u", "password": "p"},
    {"api_key": "k", "headers": {"Authorization": "Token x"}},
    {"username": "u"},
    {"headers": {"Host": "elsewhere"}},
    {"headers": {"x-key": "a\r\nx-other: b"}},
])
def test_a_sign_in_is_one_way_and_keeps_the_request_whole(sign_in: Dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        ModelEndpoint.model_validate(_document(sign_in=sign_in))


def test_a_username_and_password_are_sent_as_basic_and_never_printed() -> None:
    endpoint = ModelEndpoint.model_validate(_document(sign_in={"username": "motet", "password": "s3cret-pass"}))
    credentials = endpoint.adapter_credentials()
    assert credentials["default_headers"]["Authorization"] == "Basic " + base64.b64encode(b"motet:s3cret-pass").decode()
    assert credentials["api_key"] == NO_KEY_PLACEHOLDER
    assert "s3cret-pass" not in repr(endpoint) and "s3cret-pass" not in str(endpoint.sign_in)


def test_a_model_becomes_a_catalog_entry() -> None:
    spec = ModelEndpoint.model_validate(_document()).spec_for("qwen3:8b")
    assert spec.provider == "acme-gpu" and spec.default_adapter == "chat_completions"
    assert spec.context_window_tokens == 32768
    assert {"stream", "tool_use", "reasoning"} <= set(spec.capabilities) and "vision" not in spec.capabilities
    assert float(spec.pricing.input_per_1k) == 0.002


# ---------------------------------------------------------------------------
# Where a connection may go
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["10.0.0.0/24", "10.0.0.1/24:80", "example.com:80", "fd00::/8:80", "10.0.0.0/8:0"])
def test_a_range_names_a_network_and_a_port(text: str) -> None:
    with pytest.raises(ValueError):
        parse_private_range(text)


def test_an_address_is_public_or_in_a_listed_range_on_its_port() -> None:
    ranges = parse_private_ranges("10.0.0.0/24:8000, [fd00::/8]:8000")
    public, private = _resolver("93.184.216.34"), _resolver("10.0.0.5")
    assert endpoint_address_refusal("https://a.example/v1", resolver=public) is None
    assert "private" in endpoint_address_refusal("https://a.example/v1", resolver=private)
    assert endpoint_address_refusal("http://a.example:8000/v1", ranges, resolver=private) is None
    assert "private" in endpoint_address_refusal("http://a.example:9000/v1", ranges, resolver=private)
    assert "https" in endpoint_address_refusal("http://a.example:8000/v1", ranges, resolver=public)
    # One refused address refuses the whole answer.
    assert endpoint_address_refusal("https://a.example/v1", resolver=_resolver("93.184.216.34", "127.0.0.1"))
    # A name with a listed address is dialled there alone, as Docker Desktop's IPv4-and-IPv6 answer needs.
    both = _resolver("10.0.0.5", "fd12::1")
    assert checked_addresses("a.example", 8000, parse_private_ranges("10.0.0.0/24:8000"), both("a", 8000)) == (None, ["10.0.0.5"])
    assert endpoint_address_refusal("http://a.example:8000/v1", parse_private_ranges("10.0.0.0/24:8000"), resolver=both) is None


@needs_model_sdk
def test_a_refused_connection_says_so_without_naming_the_address() -> None:
    """The SDK reports "Connection error."; the refusal is in its cause chain."""
    refused = EndpointAddressRefused("'a.example' port 8000 resolves to 10.0.0.5, a private address")
    try:
        try:
            raise refused
        except EndpointAddressRefused as cause:
            raise openai.APIConnectionError(request=httpx.Request("POST", "http://a.example/v1")) from cause
    except openai.APIConnectionError as exc:
        error = provider_error_from(exc, "acme-gpu")
    assert error is not None and "may connect to" in error.provider_message and "10.0.0.5" not in str(error)


class _Server:
    """A server on 127.0.0.1 that records each request and answers with ``reply(path, body)``."""

    def __init__(self, reply: Any) -> None:
        self.requests: List[Dict[str, Any]] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["content-length"])) or b"{}")
                outer.requests.append({"path": self.path, "body": body,
                                       "headers": {k.lower(): v for k, v in self.headers.items()}})
                status, headers, content = reply(self.path, body)
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("content-length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/v1"

    def __enter__(self) -> "_Server":
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_: Any) -> None:
        self.server.shutdown()
        self.server.server_close()


def _json(payload: Dict[str, Any]) -> tuple:
    return 200, {"content-type": "application/json"}, json.dumps(payload).encode()


def _sse(*chunks: Dict[str, Any]) -> tuple:
    text = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
    return 200, {"content-type": "text/event-stream"}, text.encode()


def _completion(path: str, body: Dict[str, Any]) -> tuple:
    head = {"id": "c1", "object": "chat.completion", "created": 1, "model": body["model"]}
    if body.get("stream"):
        head["object"] = "chat.completion.chunk"
        return _sse(
            {**head, "choices": [{"index": 0, "delta": {"reasoning": "thinking it over"}}]},
            {**head, "choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": "stop"}]},
        )
    message = {"role": "assistant", "content": "", "reasoning_content": "thinking it over",
               "tool_calls": [{"id": "call_1", "type": "function",
                               "function": {"name": "core__clock", "arguments": "{}"}}]}
    return _json({**head, "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}],
                  "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}})


def _adapter_for(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, server: _Server, **document: Any):
    _operator(monkeypatch, tmp_path, _document(base_url=server.url, **document),
              ranges=f"127.0.0.1/32:{server.port}")
    key = resolve_provider_key(tenant_id="acme", provider="acme-gpu", vault_client=_Vault())
    protocol = get_model_spec("acme-gpu", "qwen3:8b", tenant_id="acme").default_adapter
    return adapter_registry.build("acme-gpu", protocol, credentials=key.adapter_credentials())


def _request(**settings: Any) -> LLMRequest:
    return LLMRequest(messages=[Message(role="user", content="hi")],
                      model_settings={"model_name": "qwen3:8b", "max_tokens": 50, **settings})


@needs_model_sdk
def test_a_call_signs_in_and_reads_thinking_and_tool_calls(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    with _Server(_completion) as server:
        adapter = _adapter_for(monkeypatch, tmp_path, server,
                               sign_in={"username": "motet", "password": "s3cret-pass",
                                        "headers": {"x-gateway-key": "gw-123456"}})
        response = adapter.complete(_request(enable_thinking=True, reasoning_effort="max"))
        events = list(adapter.stream(_request()))

    first, second = server.requests
    assert first["path"] == "/v1/chat/completions"
    assert first["headers"]["authorization"].startswith("Basic ")
    assert first["headers"]["x-gateway-key"] == "gw-123456"
    assert first["body"]["max_tokens"] == 50 and first["body"]["reasoning_effort"] == "high"
    assert "temperature" not in first["body"] and "reasoning_effort" not in second["body"]
    assert response.reasoning_content == "thinking it over"
    assert response.stop_reason == StopReason.TOOL_CALLS
    assert [c.tool_name for c in response.output_items if hasattr(c, "tool_name")] == ["core.clock"]
    assert any(isinstance(e, ThinkingEvent) and e.text == "thinking it over" for e in events)


@needs_model_sdk
def test_an_api_key_is_sent_as_a_bearer_token_and_no_environment_key_is(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-the-environment")
    with _Server(_completion) as server:
        _adapter_for(monkeypatch, tmp_path, server).complete(_request())
    assert server.requests[0]["headers"]["authorization"] == f"Bearer {NO_KEY_PLACEHOLDER}"


@needs_model_sdk
def test_a_responses_endpoint_is_asked_to_store_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    def _reply(path: str, body: Dict[str, Any]) -> tuple:
        return _json({
            "id": "r1", "object": "response", "created_at": 1, "model": body["model"], "status": "completed",
            "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
            "output": [
                {"type": "reasoning", "id": "rs1", "summary": [],
                 "content": [{"type": "reasoning_text", "text": "thinking it over"}]},
                {"type": "message", "id": "m1", "role": "assistant", "status": "completed",
                 "content": [{"type": "output_text", "text": "hello", "annotations": []}]},
            ],
            "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5,
                      "input_tokens_details": {"cached_tokens": 0},
                      "output_tokens_details": {"reasoning_tokens": 0}},
        })

    with _Server(_reply) as server:
        response = _adapter_for(monkeypatch, tmp_path, server, protocol="responses").complete(
            _request(enable_thinking=True))
    body = server.requests[0]["body"]
    assert server.requests[0]["path"] == "/v1/responses"
    assert body["store"] is False and "include" not in body and body["reasoning"]["effort"] == "medium"
    assert response.output_text == "hello" and response.reasoning_content == "thinking it over"


@needs_model_sdk
def test_a_responses_history_is_sent_as_a_strict_server_reads_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    """llama.cpp refuses an untyped message, and a reasoning item with no content array."""
    def _reply(path: str, body: Dict[str, Any]) -> tuple:
        return _json({"id": "r1", "object": "response", "created_at": 1, "model": body["model"],
                      "status": "completed", "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
                      "output": [{"type": "message", "id": "m1", "role": "assistant", "status": "completed",
                                  "content": [{"type": "output_text", "text": "ok", "annotations": []}]}]})

    history = LLMRequest(
        messages=[
            Message(role="system", content="Be brief."),
            Message(role="user", content="Weather?"),
            Message(role="assistant", content="", reasoning_content="I should look it up",
                    tool_calls_canonical=[ToolCallRequest(call_id="call_1", tool_name="core__clock", arguments_json="{}")]),
            Message(role="tool", content="18C", tool_call_id="call_1"),
            Message(role="assistant", content="It is 18C."),
            Message(role="user", content="Thanks"),
        ],
        model_settings={"model_name": "qwen3:8b", "max_tokens": 50},
    )
    with _Server(_reply) as server:
        _adapter_for(monkeypatch, tmp_path, server, protocol="responses").complete(history)
    items = server.requests[0]["body"]["input"]
    assert all(item.get("type") for item in items), items
    assert [item["type"] for item in items] == [
        "message", "message", "function_call", "function_call_output", "message", "message",
    ][-len(items):]
    assert "reasoning" not in {item["type"] for item in items}


@needs_model_sdk
def test_an_endpoint_that_never_answers_is_given_up_on_at_the_connect() -> None:
    with _Server(_completion) as server:
        client = build_async_openai(api_key="k", base_url=server.url, endpoint_ranges=[f"127.0.0.1/32:{server.port}"])
    assert client.timeout.connect == 10.0 and client.timeout.read == 120.0


@needs_model_sdk
def test_a_redirect_is_not_followed(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    with _Server(_completion) as elsewhere:
        def _reply(path: str, body: Dict[str, Any]) -> tuple:
            return 307, {"location": f"{elsewhere.url}/chat/completions"}, b""

        with _Server(_reply) as server:
            adapter = _adapter_for(monkeypatch, tmp_path, server)
            with pytest.raises(Exception):
                adapter.complete(_request())
    assert server.requests and not elsewhere.requests


@needs_model_sdk
def test_a_private_address_outside_the_ranges_is_never_dialled(monkeypatch: pytest.MonkeyPatch) -> None:
    """An organization's endpoint passes no range: even a name checked as public is checked again at the connect."""
    with _Server(_completion) as server:
        adapter = adapter_registry.build("acme-gpu", "chat_completions", credentials={
            "api_key": "k", "base_url": server.url, "endpoint_ranges": []})
        with pytest.raises(Exception):
            adapter.complete(_request())
    assert not server.requests


@needs_model_sdk
@pytest.mark.parametrize("url, dialled", [("http://models.example:8000/v1", False),
                                          ("https://models.example:8000/v1", True)])
def test_plain_http_goes_only_to_a_listed_address(monkeypatch: pytest.MonkeyPatch, url: str, dialled: bool) -> None:
    """A range being listed lets no sign-in cross a public network in the clear."""
    dials: List[str] = []

    async def _dial(_self: Any, host: str, port: int, **_kwargs: Any) -> Any:
        dials.append(host)
        raise httpcore2.ConnectError("not dialled in a test")

    monkeypatch.setattr(AutoBackend, "connect_tcp", _dial)
    client = guarded_http_client(parse_private_ranges("10.0.0.0/24:8000"), timeout=5.0,
                                 resolver=lambda _host, port, **_kw: [(2, 1, 6, "", ("93.184.216.34", port))])

    async def _get() -> None:
        async with client:
            await client.get(url)

    with pytest.raises(httpx2.ConnectError, match="not dialled" if dialled else "must use https"):
        asyncio.run(_get())
    assert dials == (["93.184.216.34"] if dialled else [])


# ---------------------------------------------------------------------------
# The operator's file
# ---------------------------------------------------------------------------


def test_the_operators_file_reads_secrets_from_the_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _operator(monkeypatch, tmp_path, _document(sign_in={"api_key": "${GPU_KEY}"}))
    assert endpoint_store.load_operator_settings({}).endpoints == ()
    settings = endpoint_store.load_operator_settings({"GPU_KEY": "sk-operator"})
    assert settings.endpoints[0].sign_in.api_key == "sk-operator"


@pytest.mark.parametrize("faulty, says", [
    (_document("openai"), "built-in"),
    (_document("kept"), "two model endpoints"),
    (_document("plain", base_url="http://10.0.0.5:8000/v1"), "https"),
    (_document("keyless", sign_in={"api_key": "${NOT_SET}"}), "NOT_SET"),
    ("not an endpoint", "dictionary"),
])
def test_a_faulty_operator_endpoint_is_skipped_and_logged(faulty: Any, says: str) -> None:
    with capture_logs() as logs:
        settings = endpoint_store.parse_operator_settings(
            {"endpoints": [_document("kept"), faulty, _document("after")]}, "", {})
    assert [e.name for e in settings.endpoints] == ["kept", "after"]
    [skipped] = [line for line in logs if line["event"] == "operator_model_endpoint_skipped"]
    assert skipped["log_level"] == "error" and says in skipped["reason"]


def test_an_unreadable_operator_file_gives_no_endpoints_and_keeps_its_text_out_of_the_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    _operator(monkeypatch, tmp_path, _document())
    endpoint_store.operator_settings_path().write_text("endpoints:\n  - api_key: sk-in-the-file: oops\n")
    with capture_logs() as logs:
        assert endpoint_store.check_operator_settings({}).endpoints == ()
    assert any(line["event"] == "operator_model_endpoints_file_unreadable" for line in logs)
    assert "sk-in-the-file" not in str(logs)


def test_a_range_that_cannot_be_read_still_stops_the_start() -> None:
    with pytest.raises(endpoint_store.EndpointSettingsError, match="PRIVATE_RANGES"):
        endpoint_store.parse_operator_settings({"endpoints": []}, "10.0.0.0/24")


@pytest.mark.parametrize("row, answer", [("organization", {"endpoints": []}), ("organization", None),
                                         ("operator", {"endpoints": [], "private_ranges": []})])
def test_a_seat_keeps_endpoint_rows_briefly_and_keeps_none_too(
    monkeypatch: pytest.MonkeyPatch, row: str, answer: Any,
) -> None:
    from motet.core.security import seat_vault_client

    key = {"organization": endpoint_store.ORGANIZATION_ROW, "operator": endpoint_store.OPERATOR_ROW}[row]
    now = [1000.0]
    reads: List[str] = []
    monkeypatch.setattr(seat_vault_client.time, "time", lambda: now[0])
    monkeypatch.setattr(seat_vault_client, "_CACHE", {})
    client = seat_vault_client.HttpVaultClient(resolve_url="http://api/resolve", auth_token="sl_seat")
    monkeypatch.setattr(client, "_resolve_checked", lambda _request, asked, _project: reads.append(asked) or (answer, ""))

    client.read_as_runtime(key, tenant_id="acme")
    now[0] += seat_vault_client.ENDPOINT_ROW_TTL_SECONDS - 1
    client.read_as_runtime(key, tenant_id="acme")
    assert len(reads) == 1
    now[0] += 2
    client.read_as_runtime(key, tenant_id="acme")
    assert len(reads) == 2


# ---------------------------------------------------------------------------
# Who may use which
# ---------------------------------------------------------------------------


def test_each_organization_sees_its_own_and_the_operators_name_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    _on_a_seat(monkeypatch)
    vault = _org_vault("acme", _document("acme-gpu"), _document("shared", "https://mine.example.com/v1"))
    vault.rows[("acme", endpoint_store.OPERATOR_ROW)] = {
        "endpoints": [_document("shared", "https://ops.example.com/v1")], "private_ranges": []}
    vault.rows[("other", endpoint_store.OPERATOR_ROW)] = vault.rows[("acme", endpoint_store.OPERATOR_ROW)]

    own = resolve_provider_key(tenant_id="acme", provider="acme-gpu", vault_client=vault)
    assert own.key_source is KeySource.TENANT and own.endpoint_ranges == ()
    taken = resolve_provider_key(tenant_id="acme", provider="shared", vault_client=vault)
    assert taken.key_source is KeySource.PLATFORM and taken.base_url == "https://ops.example.com/v1"
    endpoint_store.forget_cached_endpoints()
    with pytest.raises(ProviderKeyRefused) as refused:
        resolve_provider_key(tenant_id="other", provider="acme-gpu", vault_client=vault)
    assert refused.value.reason == "unknown_provider"
    # A name that is not a built-in provider's never reads a platform key row.
    assert "acme-gpu_api_key" not in vault.read and "shared_api_key" not in vault.read


def test_an_organizations_endpoint_is_called_only_from_its_seats() -> None:
    with pytest.raises(ProviderKeyRefused) as refused:
        resolve_provider_key(tenant_id="acme", provider="acme-gpu", vault_client=_org_vault("acme", _document()))
    assert refused.value.reason == "endpoint_needs_seat"


def test_the_policy_refuses_either_kind(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _operator(monkeypatch, tmp_path, _document("ops-gpu"))
    vault = _org_vault("acme", _document("acme-gpu"))
    closed = PolicyDocument(default=ProviderTerms(platform_fallback=False), own_endpoints=False)
    monkeypatch.setattr(provider_policy, "effective_policy", lambda tenant_id: effective(closed, None))
    for name in ("ops-gpu", "acme-gpu"):
        with pytest.raises(ProviderKeyRefused) as refused:
            resolve_provider_key(tenant_id="acme", provider=name, vault_client=vault)
        assert refused.value.reason == "endpoint_refused"
    assert endpoint_store.visible_endpoints("acme", vault_client=vault) == []


def test_the_catalog_holds_a_tenants_models_for_that_tenant_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    vault = _org_vault("acme", _document())
    monkeypatch.setattr("motet.core.security.vault_client.get_vault_client", lambda: vault)
    assert get_model_spec("acme-gpu", "qwen3:8b", tenant_id="acme").name == "qwen3:8b"
    assert get_model_spec("acme-gpu", "qwen3:8b", tenant_id="other") is None
    assert get_model_spec("acme-gpu", "qwen3:8b") is None
    assert ("acme-gpu", "qwen3:8b") in [(p, k) for p, k, _ in list_models_with_keys(tenant_id="acme")]
    assert all(p != "acme-gpu" for p, _k, _s in list_models_with_keys(tenant_id="other"))
    assert get_model_spec("openai", "gpt-4o", tenant_id="acme") is not None


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------


def test_saving_holds_an_organization_to_public_addresses_and_free_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    _operator(monkeypatch, tmp_path, _document("ops-gpu"))
    monkeypatch.setattr(endpoint_store, "endpoint_address_refusal",
                        lambda url: "a private address" if "10." in url else None)
    vault = _Vault()

    def _save(document: Dict[str, Any], keep: bool = False) -> None:
        endpoint_store.save_organization_endpoint(
            "acme", ModelEndpoint.model_validate(document), keep_sign_in=keep, vault=vault, actor="admin")

    with pytest.raises(ValueError, match="private"):
        _save(_document(base_url="https://10.0.0.5/v1"))
    with pytest.raises(ValueError, match="already has an endpoint"):
        _save(_document("ops-gpu"))
    _save(_document(sign_in={"api_key": "sk-acme"}))
    _save(_document(), keep=True)
    stored = vault.rows[("acme", endpoint_store.ORGANIZATION_ROW)]["endpoints"]
    assert stored[0]["sign_in"]["api_key"] == "sk-acme"
    # A stored sign-in is never sent to a new address.
    with pytest.raises(ValueError, match="sign-in given again"):
        _save(_document(base_url="https://elsewhere.example.com/v1"), keep=True)

    assert endpoint_store.remove_organization_endpoint("acme", "acme-gpu", vault=vault, actor="admin")
    assert ("acme", endpoint_store.ORGANIZATION_ROW) not in vault.rows
    assert not endpoint_store.remove_organization_endpoint("acme", "acme-gpu", vault=vault, actor="admin")


# ---------------------------------------------------------------------------
# The model command
# ---------------------------------------------------------------------------


def _command(monkeypatch: pytest.MonkeyPatch, data: Dict[str, Any], vault: Optional[_Vault] = None) -> Dict[str, Any]:
    """``core.model_inference`` as a worker of ``acme`` runs it, with budgets and streams left out."""
    from motet.core.commands.builtin import model as model_mod
    from motet.core.commands.command_data_classes import ModelInferenceData
    from motet.core.types import Message

    motet = SimpleNamespace(
        tenant_id="acme", principal_id="u1", project_id="default", task_id="t1", conversation_id="c1",
        command_id="cmd1", metadata={}, stream_key="acme:task:t1:response", _command=None,
        _worker_context={"vault_client": vault or _Vault()},
        stream_event=lambda *a, **k: None, flush_token_buffer=lambda **k: None,
    )
    monkeypatch.setattr(model_mod, "get_motet_context", lambda: motet)
    monkeypatch.setattr(model_mod, "_check_budget_before_inference", lambda *a, **k: None)
    for name in ("_ensure_request_context_identity", "_apply_model_profile_name", "_build_request_context_for_multimodal"):
        monkeypatch.setattr(model_mod, name, lambda **k: k.get("request_context"))
    return model_mod.model_inference.__wrapped__(ModelInferenceData(
        messages=[Message(role="user", content="hi")], model_settings=data))


@needs_model_sdk
def test_the_model_command_calls_an_endpoint_at_its_declared_price(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    with _Server(_completion) as server:
        _operator(monkeypatch, tmp_path, _document(base_url=server.url), ranges=f"127.0.0.1/32:{server.port}")
        result = _command(monkeypatch, {"provider": "acme-gpu", "model_name": "qwen3:8b"})
    assert server.requests[0]["body"]["model"] == "qwen3:8b"
    assert server.requests[0]["body"]["max_tokens"] == 4096
    assert result["model"] == "acme-gpu:qwen3:8b" and result["key_source"] == "platform"
    assert result["cost_usd"] == pytest.approx(11 * 2.0 / 1e6 + 7 * 6.0 / 1e6)


@pytest.mark.parametrize("settings, error, says", [
    ({"provider": "acme-gpu", "model_name": "llama3"}, ValueError, "has no model 'llama3'"),
    ({"provider": "acme-gpu", "model_name": "qwen3:8b", "adapter": "responses"}, ValueError, "No adapter|only"),
    ({"provider": "nowhere", "model_name": "qwen3:8b"}, ProviderKeyRefused, "nowhere"),
])
def test_only_a_declared_model_over_the_endpoints_protocol_is_called(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, settings: Dict[str, Any], error: type, says: str,
) -> None:
    with _Server(_completion) as server:
        _operator(monkeypatch, tmp_path, _document(base_url=server.url), ranges=f"127.0.0.1/32:{server.port}")
        with pytest.raises(error, match=says):
            _command(monkeypatch, settings)
    assert not server.requests


# ---------------------------------------------------------------------------
# What a seat is handed
# ---------------------------------------------------------------------------


def _seat_reads(role: str, key: str) -> Any:
    import motet.interfaces.api.v1.vault as vault_api

    seat = Principal(id=f"seat:core_{role}", tenant_id="acme", roles=["seat"],
                     claims={"auth_type": "seat_lease", "seat_role": role, "seat_id": f"core_{role}", "lease_hash": "h"})
    app = FastAPI()
    app.include_router(vault_api.router)
    app.dependency_overrides[vault_api._get_seat_lease_principal] = lambda: seat
    return TestClient(app).post("/api/v1/vault/resolve", json={"credential_key": key})


def test_a_worker_seat_is_handed_the_operators_endpoints_its_organization_may_use(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    _operator(monkeypatch, tmp_path, _document("open-gpu", sign_in={"api_key": "sk-open-123456"}),
              _document("closed-gpu", sign_in={"api_key": "sk-closed-123456"}), ranges="10.0.0.0/24:8000")
    closed = PolicyDocument(providers={"closed-gpu": ProviderTerms(platform_fallback=False)})
    monkeypatch.setattr(provider_policy, "get_provider_policy_record", lambda: None)
    monkeypatch.setattr(provider_policy, "record_effective", lambda record, tenant_id: effective(closed, None))

    got = _seat_reads("worker", endpoint_store.OPERATOR_ROW).json()["credential_data"]
    assert [e["name"] for e in got["endpoints"]] == ["open-gpu"]
    assert got["endpoints"][0]["sign_in"]["api_key"] == "sk-open-123456"
    assert got["private_ranges"] == ["10.0.0.0/24:8000"]
    assert "sk-closed" not in json.dumps(got)
    for role in ("bundle", "device_broker", "mcp_server"):
        assert _seat_reads(role, endpoint_store.OPERATOR_ROW).status_code == 403, role
    assert _seat_reads("bundle", endpoint_store.ORGANIZATION_ROW).status_code == 403


def test_a_tenants_log_holds_an_endpoints_address_but_not_its_sign_in() -> None:
    from motet.core.security.seat_vault_client import _secrets_in

    row = {"endpoints": [_document(sign_in={"api_key": "sk-acme-123456"})]}
    kept_out = json.dumps(_secrets_in(endpoint_store.ORGANIZATION_ROW, row))
    assert "sk-acme-123456" in kept_out and "llm.example.com" not in kept_out
    assert _secrets_in("provider:openai", {"api_key": "sk-1"}) == {"api_key": "sk-1"}


def test_the_model_list_shows_endpoints_to_their_signed_in_organization_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    import motet.interfaces.api.v1.models as models_api

    _operator(monkeypatch, tmp_path, _document("ops-gpu"))
    vault = _org_vault("acme", _document("acme-gpu"))
    monkeypatch.setattr("motet.core.security.vault_client.get_vault_client", lambda: vault)
    monkeypatch.setattr("motet.core.models.provider_keys.key_status", lambda **_: (None, "no_key"))
    caller: List[Any] = [None]
    monkeypatch.setattr("motet.core.security.auth.extract_principal", lambda *a: caller[0])
    app = FastAPI()
    app.include_router(models_api.router)

    def _listed() -> Dict[str, Dict[str, Any]]:
        return {m["provider"]: m for m in TestClient(app).get("/api/v1/models").json()}

    assert "openai" in _listed() and not {"ops-gpu", "acme-gpu"} & set(_listed())
    caller[0] = Principal(id="u1", tenant_id="acme", roles=[])
    listed = _listed()
    assert listed["ops-gpu"]["available"] and listed["ops-gpu"]["key_source"] == "platform"
    assert listed["acme-gpu"]["available"] and listed["acme-gpu"]["key_source"] == "tenant"
    assert listed["acme-gpu"]["name"] == "qwen3:8b" and not listed["acme-gpu"]["requires_api_key"]
    caller[0] = Principal(id="u2", tenant_id="other", roles=[])
    assert "acme-gpu" not in _listed()


# ---------------------------------------------------------------------------
# What stops a stack from starting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ranges, environ, says", [
    ("10.0.0.0/24:8000", {"MOTET_REDIS_URL": "redis://db.internal:6379/0"}, None),
    ("10.0.5.0/24:8000", {"MOTET_REDIS_URL": "redis://db.internal:6379/0"}, "MOTET_REDIS_URL"),
    ("10.0.5.0/24:8000", {"MOTET_VAULT_DATABASE_URL": "postgresql://u:hidden@db.internal/v"}, "MOTET_VAULT_DATABASE_URL"),
    ("169.254.0.0/16:80", {}, "169.254.0.0/16"),
    ("127.0.0.0/8:11434", {}, "127.0.0.0/8"),
    ("10.0.0.0/8:8000", {"MOTET_LIFECYCLE_FC_BASE_URL": "http://93.184.216.34:9400"}, "10.77.0.0/16"),
])
def test_a_range_may_not_reach_motets_own_servers(ranges: str, environ: Dict[str, str], says: Optional[str]) -> None:
    def _resolve(host: str, port: Any, **_: Any) -> List[Any]:
        address = "10.0.5.9" if host == "db.internal" else host
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]

    refusal = stack_range_refusal(parse_private_ranges(ranges), environ, resolver=_resolve)
    if says is None:
        assert refusal is None
    else:
        assert says in refusal and "hidden" not in refusal


# ---------------------------------------------------------------------------
# The organization's API
# ---------------------------------------------------------------------------


def _api(monkeypatch: pytest.MonkeyPatch, principal: Principal) -> TestClient:
    import motet.interfaces.api.v1.model_endpoints as api
    from motet.interfaces.api.shared.auth import get_authenticated_principal
    from tests.fixtures.memory_vault import memory_vault

    if not hasattr(_api, "service"):
        _api.service, _ = memory_vault(monkeypatch)
    monkeypatch.setattr(api, "_vault", lambda: _api.service)
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[get_authenticated_principal] = lambda: principal
    return TestClient(app)


@pytest.fixture
def api_vault():
    yield
    if hasattr(_api, "service"):
        del _api.service


def test_an_admin_saves_lists_and_removes_an_endpoint_without_reading_its_sign_in_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, api_vault: None,
) -> None:
    _operator(monkeypatch, tmp_path, _document("ops-gpu", "https://ops-internal.example.com/v1"))
    monkeypatch.setattr(endpoint_store, "endpoint_address_refusal", lambda url: None)
    admin = _api(monkeypatch, Principal(id="boss", tenant_id="acme", roles=["tenant-admin"]))
    body = {k: v for k, v in _document().items() if k != "name"}
    saved = admin.put("/api/v1/model-endpoints/acme-gpu",
                      json={**body, "sign_in": {"api_key": "sk-acme-9f3a", "headers": {"x-team": "secret-team"}}})
    assert saved.status_code == 200, saved.text
    (own,) = saved.json()["endpoints"]
    assert own["sign_in"] == {"api_key_last_four": "9f3a", "username": None, "header_names": ["x-team"]}
    assert own["not_used_reason"] is None
    assert [e["name"] for e in saved.json()["platform_endpoints"]] == ["ops-gpu"]
    assert "sk-acme" not in saved.text and "secret-team" not in saved.text and "ops-internal" not in saved.text

    kept = admin.put("/api/v1/model-endpoints/acme-gpu", json=body)
    assert kept.json()["endpoints"][0]["sign_in"]["api_key_last_four"] == "9f3a"
    moved = admin.put("/api/v1/model-endpoints/acme-gpu", json={**body, "base_url": "https://other.example.com/v1"})
    assert moved.status_code == 400 and "sign-in" in moved.json()["detail"]
    taken = admin.put("/api/v1/model-endpoints/ops-gpu", json=body)
    assert taken.status_code == 400 and "already has" in taken.json()["detail"]
    for wrong in ({**body, "sign_in": {"api_key": "sk-secret-1", "username": "u"}},
                  {"base_url": body["base_url"], "sign_in": {"api_key": "sk-secret-1"}}):  # no models
        refused = admin.put("/api/v1/model-endpoints/acme-gpu", json=wrong)
        assert refused.status_code == 422 and "sk-secret" not in refused.text
    built_in = admin.put("/api/v1/model-endpoints/openai", json=body)
    assert built_in.status_code == 400 and "sk-" not in built_in.text

    assert admin.delete("/api/v1/model-endpoints/acme-gpu").json()["endpoints"] == []
    assert admin.delete("/api/v1/model-endpoints/acme-gpu").status_code == 404


def test_only_the_organizations_admin_changes_its_endpoints(monkeypatch: pytest.MonkeyPatch, api_vault: None) -> None:
    member = _api(monkeypatch, Principal(id="u1", tenant_id="acme", roles=[]))
    assert member.get("/api/v1/model-endpoints").status_code == 403
    admin = _api(monkeypatch, Principal(id="boss", tenant_id="acme", roles=["tenant-admin"]))
    assert admin.get("/api/v1/model-endpoints", params={"tenant_id": "other"}).status_code == 403


# ---------------------------------------------------------------------------
# Places that name providers or list models
# ---------------------------------------------------------------------------


def test_the_openai_api_lists_and_resolves_the_callers_endpoints(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    from motet.core.security.facade_policy import FacadePolicy
    from motet.interfaces.api.openai_compat import translation

    _operator(monkeypatch, tmp_path, _document("ops-gpu"))
    everything = FacadePolicy(allowed_models=["*"])
    listed = {provider for provider, _key, _spec in translation.allowed_models(everything, "acme")}
    assert "ops-gpu" in listed
    name = _document()["models"][0]["name"]
    assert translation.resolve_model(f"ops-gpu/{name}", everything, "acme")[0] == "ops-gpu"


@pytest.mark.parametrize("service", ["motet-api", "platform", "worker-1"])
def test_the_local_stack_hands_the_operator_settings_to_each_service(service: str) -> None:
    """The API and platform worker read the file; a seat's template carries the same two settings."""
    compose = yaml.safe_load((Path(__file__).resolve().parents[4] / "docker-compose.distributed.yml").read_text())
    environment = compose["services"][service]["environment"]
    names = set(environment) if isinstance(environment, dict) else {line.split("=", 1)[0] for line in environment}
    assert {"MOTET_MODEL_ENDPOINTS_FILE", "MOTET_MODEL_ENDPOINT_PRIVATE_RANGES"} <= names
