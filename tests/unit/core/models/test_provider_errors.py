"""
Motet - Provider Error Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-04

Description:
    A provider's refusal reaches the caller as plain data. The SDKs'
    exceptions (anthropic, openai, google-genai) hold the HTTP request and
    response; ``provider_error_from`` keeps only the status, the provider's
    error type, message and request id, and a code that tells billing,
    auth, rate limits and a missing model apart. ``core.model_inference``
    fails with that ``ProviderError``, its error envelope serializes, and
    ``motet.do`` hands the caller the provider's message and code. The
    envelope also drops any exception attribute that is not plain data.
    A refused call still names its provider and model on its audit row.

Dependencies:
    - anthropic, openai, google-genai, httpx2: the SDKs' real exception classes
    - motet.core.models.adapters.provider_errors: the mapping under test
    - motet.core.commands.builtin.model: model_inference / model_stream with a fake adapter
    - motet.core.commands.context.composition: the ``motet.do`` unwrap

Usage:
    pytest tests/unit/core/models/test_provider_errors.py -q

Notes:
    - ``_patch_model_command`` stubs routing, profiles and budget so the
      command body reaches the adapter; the fake adapter raises the SDK's
      own exception built around a real ``httpx2.Response``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, Optional

import pytest

anthropic = pytest.importorskip("anthropic")
httpx2 = pytest.importorskip("httpx2")

from motet.core.models.adapters.provider_errors import (  # noqa: E402
    ProviderError,
    ProviderErrorCode,
    model_call_failure,
    provider_error_event,
    provider_error_from,
)

CREDIT_TEXT = (
    "Your credit balance is too low to access the Anthropic API. "
    "Please go to Plans & Billing to upgrade or purchase credits."
)
_REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def _anthropic_error(cls: Any, status: int, error_type: str, message: str,
                     headers: Optional[Dict[str, str]] = None) -> Any:
    body = {"type": "error", "error": {"type": error_type, "message": message}}
    response = httpx2.Response(status, request=_REQUEST, json=body,
                               headers={"request-id": "req_011", **(headers or {})})
    return cls(f"Error code: {status} - {body}", response=response, body=body)


def _billing_error() -> Any:
    return _anthropic_error(anthropic.BadRequestError, 400, "invalid_request_error", CREDIT_TEXT)


# --- the mapping -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "code", "retryable"),
    [
        (_billing_error(), ProviderErrorCode.BILLING, False),
        (_anthropic_error(anthropic.AuthenticationError, 401, "authentication_error", "invalid x-api-key"),
         ProviderErrorCode.AUTH, False),
        (_anthropic_error(anthropic.PermissionDeniedError, 403, "permission_error", "no access"),
         ProviderErrorCode.AUTH, False),
        (_anthropic_error(anthropic.NotFoundError, 404, "not_found_error", "model: claude-nope"),
         ProviderErrorCode.MODEL_NOT_FOUND, False),
        (_anthropic_error(anthropic.BadRequestError, 400, "invalid_request_error", "max_tokens: too big"),
         ProviderErrorCode.BAD_REQUEST, False),
        (_anthropic_error(anthropic.RateLimitError, 429, "rate_limit_error", "slow down"),
         ProviderErrorCode.RATE_LIMITED, True),
        (_anthropic_error(anthropic.InternalServerError, 529, "overloaded_error", "Overloaded"),
         ProviderErrorCode.OVERLOADED, True),
        (anthropic.APIConnectionError(request=_REQUEST), ProviderErrorCode.UNREACHABLE, True),
        (anthropic.APITimeoutError(request=_REQUEST), ProviderErrorCode.TIMEOUT, True),
    ],
)
def test_anthropic_errors_map_to_a_code_and_a_retry_hint(exc: Any, code: ProviderErrorCode, retryable: bool) -> None:
    mapped = provider_error_from(exc, "anthropic")

    assert mapped is not None
    assert mapped.code == code.value
    assert mapped.retryable is retryable
    assert str(mapped).startswith(f"Anthropic call failed ({code.value}")
    # Every attribute is plain data: nothing of the SDK's request or response.
    json.dumps(vars(mapped))


def test_the_billing_refusal_keeps_the_providers_message_status_type_and_request_id() -> None:
    mapped = provider_error_from(_billing_error(), "anthropic")

    assert mapped is not None
    assert mapped.provider_message == CREDIT_TEXT
    assert mapped.status_code == 400
    assert mapped.provider_error_type == "invalid_request_error"
    assert mapped.request_id == "req_011"
    assert str(mapped) == (
        f"Anthropic call failed (provider_billing, HTTP 400 invalid_request_error): {CREDIT_TEXT}"
    )


def test_a_rate_limit_carries_retry_after() -> None:
    exc = _anthropic_error(anthropic.RateLimitError, 429, "rate_limit_error", "slow down", {"retry-after": "12"})
    mapped = provider_error_from(exc, "anthropic")
    assert mapped is not None and mapped.retry_after_seconds == 12


def test_openai_out_of_quota_is_billing_not_a_rate_limit() -> None:
    openai = pytest.importorskip("openai")
    body = {"message": "You exceeded your current quota", "type": "insufficient_quota", "code": "insufficient_quota"}
    response = httpx2.Response(429, request=httpx2.Request("POST", "https://api.openai.com/v1/responses"),
                               json={"error": body})
    mapped = provider_error_from(openai.RateLimitError("Error code: 429", response=response, body=body), "openai")

    assert mapped is not None
    assert mapped.code == ProviderErrorCode.BILLING.value and mapped.retryable is False
    assert mapped.provider_message == "You exceeded your current quota"


def test_gemini_not_found_is_a_missing_model() -> None:
    errors = pytest.importorskip("google.genai.errors")
    exc = errors.ClientError(404, {"error": {"code": 404, "message": "models/gemini-x is not found", "status": "NOT_FOUND"}})
    mapped = provider_error_from(exc, "gemini")

    assert mapped is not None
    assert mapped.code == ProviderErrorCode.MODEL_NOT_FOUND.value
    assert mapped.provider_message == "models/gemini-x is not found"


def _gemini_quota_error(quota_id: str, message: str) -> Any:
    errors = pytest.importorskip("google.genai.errors")
    return errors.ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": message, "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [
            {"quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
             "quotaId": quota_id}]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "21.4s"}]}})


def test_a_gemini_free_tier_rate_is_a_rate_limit_not_billing() -> None:
    exc = _gemini_quota_error(
        "GenerateRequestsPerMinutePerProjectPerModel-FreeTier",
        "You exceeded your current quota, please check your plan and billing details. * Quota exceeded for metric: "
        "generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 15, model: "
        "gemini-3.1-flash-lite, description: Generate content requests per minute limit exceeded on Free Tier.")
    mapped = provider_error_from(exc, "gemini")

    assert mapped is not None
    assert mapped.code == ProviderErrorCode.RATE_LIMITED.value and mapped.retryable is True
    assert mapped.retry_after_seconds == 22


def test_a_gemini_windowed_quota_id_alone_is_a_rate_limit() -> None:
    exc = _gemini_quota_error("GenerateRequestsPerDayPerProjectPerModel-FreeTier",
                              "You exceeded your current quota, please check your plan and billing details.")
    mapped = provider_error_from(exc, "gemini")
    assert mapped is not None and mapped.code == ProviderErrorCode.RATE_LIMITED.value


def test_a_quota_with_no_window_stays_billing() -> None:
    exc = _gemini_quota_error("ProjectSpendCap", "You exceeded your current quota, please check your plan and billing.")
    mapped = provider_error_from(exc, "gemini")
    assert mapped is not None and mapped.code == ProviderErrorCode.BILLING.value and mapped.retryable is False


def test_errors_that_are_not_a_providers_are_left_alone() -> None:
    assert provider_error_from(ValueError("bad input"), "anthropic") is None
    assert provider_error_from(TimeoutError("portal"), "anthropic") is None


def test_a_stream_error_event_carries_the_code_and_round_trips() -> None:
    event = provider_error_event(_billing_error(), "anthropic")

    assert event.code == "provider_billing" and event.retryable is False and event.status_code == 400
    assert event.message == CREDIT_TEXT
    json.dumps(event.model_dump(mode="json"))
    again = ProviderError.from_error_event(event)
    assert again is not None and again.code == "provider_billing" and again.provider == "anthropic"


def test_a_stream_error_event_for_other_errors_has_no_code() -> None:
    event = provider_error_event(RuntimeError("boom"), "anthropic")
    assert event.code is None and event.error_type == "RuntimeError" and event.message == "boom"


# --- the Anthropic adapter --------------------------------------------------------


def test_the_anthropic_adapter_raises_a_provider_error_not_the_sdk_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.models.adapters.providers.anthropic_messages import AnthropicMessagesAdapter
    from motet.core.types import LLMRequest, Message

    def create(**_kwargs: Any) -> Any:
        raise _billing_error()

    prepared = SimpleNamespace(
        model_name="claude-haiku-5-5", enable_thinking=False, apply_structured=False, use_beta_messages=False,
        beta_features=None, params={}, client=SimpleNamespace(messages=SimpleNamespace(create=create)),
    )
    adapter = AnthropicMessagesAdapter(provider="anthropic", adapter_name="messages", credentials={"api_key": "k"})
    monkeypatch.setattr(adapter, "_prepare_call", lambda request, operation: prepared)

    with pytest.raises(ProviderError) as raised:
        adapter.complete(LLMRequest(messages=[Message(role="user", content="hi")],
                                    model_settings={"model_name": "claude-haiku-5-5"}))

    assert raised.value.code == "provider_billing"
    assert isinstance(raised.value.__cause__, anthropic.BadRequestError)


# --- core.model_inference -----------------------------------------------------------


class _Selection:
    adapter_name = "messages"
    provider = "anthropic"
    source = "test"


class _FailingAdapter:
    provider = "anthropic"
    adapter_name = "messages"

    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    def complete(self, request: Any) -> Any:
        raise self.exc

    def stream(self, request: Any):
        yield provider_error_event(self.exc, "anthropic")


def _patch_model_command(monkeypatch: pytest.MonkeyPatch, adapter: Any) -> SimpleNamespace:
    from motet.core.commands.builtin import model as model_mod
    from motet.core.models.adapters import adapter_registry

    fake = SimpleNamespace(
        tenant_id="acme", principal_id="u1", project_id="default", task_id="t1", conversation_id="c1",
        command_id="cmd1", metadata={}, stream_key="acme:task:t1:response", _command=None,
        _worker_context={}, stream_event=lambda *a, **k: None, flush_token_buffer=lambda **k: None,
    )
    monkeypatch.setattr(model_mod, "get_motet_context", lambda: fake)
    monkeypatch.setattr(model_mod, "_check_budget_before_inference", lambda *a, **k: None)
    monkeypatch.setattr(model_mod, "_ensure_request_context_identity", lambda **k: k.get("request_context"))
    monkeypatch.setattr(model_mod, "_apply_model_profile_name", lambda **k: k.get("request_context"))
    monkeypatch.setattr(model_mod, "_build_request_context_for_multimodal", lambda **k: k.get("request_context"))
    monkeypatch.setattr(model_mod, "_select_adapter_and_effective_model_settings",
                        lambda **k: (_Selection(), {"model_name": "claude-haiku-5-5"}, None, None))
    monkeypatch.setattr(model_mod, "_apply_builtin_tools", lambda **k: (k["canonical_tools"], False, [], False))
    monkeypatch.setattr(model_mod, "_resolve_provider_key", lambda **k: None)
    monkeypatch.setattr(model_mod, "_normalize_adapter_credentials", lambda *a, **k: {"api_key": "k"})
    monkeypatch.setattr(adapter_registry, "build", lambda *a, **k: adapter)
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client",
                        lambda: SimpleNamespace(close=lambda: None))
    return fake


def _inference_data() -> Any:
    from motet.core.commands.command_data_classes import ModelInferenceData
    from motet.core.types import Message

    return ModelInferenceData(messages=[Message(role="user", content="hi")],
                              model_settings={"provider": "anthropic", "model_name": "claude-haiku-5-5"})


def test_model_inference_fails_with_the_providers_message_and_code(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin import model as model_mod

    _patch_model_command(monkeypatch, _FailingAdapter(_billing_error()))

    with pytest.raises(ProviderError) as raised:
        model_mod.model_inference.__wrapped__(_inference_data())

    assert raised.value.code == "provider_billing" and raised.value.retryable is False
    assert CREDIT_TEXT in str(raised.value)


def test_a_refused_model_call_still_names_its_model_on_its_audit_row(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.audit.events import CommandAuditRecorder
    from motet.core.commands.builtin import model as model_mod

    _patch_model_command(monkeypatch, _FailingAdapter(_billing_error()))
    recorder = CommandAuditRecorder(envelope={"command_id": "cmd1", "command_type": "core.model_inference"},
                                    enabled=True)
    with recorder.active(), pytest.raises(ProviderError):
        model_mod.model_inference.__wrapped__(_inference_data())

    assert recorder.subject == {"model_provider": "anthropic", "model_name": "claude-haiku-5-5"}


def test_the_error_envelope_serializes_and_motet_do_reads_the_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dev-ovh failure: the envelope held an httpx2.Request and did not serialize."""
    from motet.core.commands.builtin import model as model_mod
    from motet.core.commands.context.composition import MotetCompositionMixin
    from motet.core.commands.response_models import CommandExecutionError

    _patch_model_command(monkeypatch, _FailingAdapter(_billing_error()))
    command = model_mod.model_inference(data=_inference_data(), task_id="t1", tenant_id="acme")

    envelope_dict = command._do_execute({})

    json.dumps(envelope_dict)
    assert envelope_dict["status"] == "error"
    error = envelope_dict["error"]
    assert error["type"] == "ProviderError"
    assert CREDIT_TEXT in error["message"]
    assert error["details"]["code"] == "provider_billing"
    assert error["details"]["status_code"] == 400
    assert error["details"]["request_id"] == "req_011"
    assert error["recoverable"] is False and error["retry_recommended"] is False

    reader = MotetCompositionMixin()
    with pytest.raises(CommandExecutionError) as raised:
        reader._unwrap_do_envelope(reader._parse_envelope(envelope_dict), CommandExecutionError)
    failure = model_call_failure(raised.value)
    assert failure.code == "provider_billing" and failure.retryable is False
    assert CREDIT_TEXT in failure.message


def test_a_rate_limit_is_recoverable_in_the_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin import model as model_mod

    exc = _anthropic_error(anthropic.RateLimitError, 429, "rate_limit_error", "slow down")
    _patch_model_command(monkeypatch, _FailingAdapter(exc))
    envelope = model_mod.model_inference(data=_inference_data(), task_id="t1", tenant_id="acme")._do_execute({})

    assert envelope["error"]["details"]["code"] == "provider_rate_limited"
    assert envelope["error"]["recoverable"] is True


def test_model_stream_fails_with_the_coded_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin import model as model_mod
    from motet.core.commands.command_data_classes import ModelStreamData
    from motet.core.types import Message

    exc = _anthropic_error(anthropic.NotFoundError, 404, "not_found_error", "model: claude-nope")
    _patch_model_command(monkeypatch, _FailingAdapter(exc))

    with pytest.raises(ProviderError) as raised:
        model_mod.model_stream.__wrapped__(ModelStreamData(
            messages=[Message(role="user", content="hi")], stream_key="acme:task:t1:response",
            model_settings={"provider": "anthropic", "model_name": "claude-nope"},
        ))

    assert raised.value.code == "provider_model_not_found"
    assert "model: claude-nope" in str(raised.value)


# --- the envelope guard ------------------------------------------------------------


def test_an_unmapped_exception_with_objects_still_serializes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any exception's non-JSON attributes are dropped from ``details``; plain ones stay."""
    from motet.core.commands.builtin import model as model_mod

    class CarriesObjects(Exception):
        def __init__(self) -> None:
            super().__init__("carries objects")
            self.request = _REQUEST
            self.nested = {"ok": 1, "bad": _REQUEST}
            self.status_code = 418
            self.tags = ["a", "b"]

    command = model_mod.model_inference(data=_inference_data(), task_id="t1", tenant_id="acme")
    details = command._extract_error_details(CarriesObjects())

    json.dumps(details)
    assert details["status_code"] == 418 and details["tags"] == ["a", "b"]
    assert "request" not in details and "nested" not in details


def test_model_call_failure_reads_other_failures() -> None:
    from motet.core.commands.response_models import CommandExecutionError

    rejected = CommandExecutionError("ProviderKeyRejected", "Anthropic rejected your organization's key",
                                     {"reason": "key_rejected"}, False, "core.model_inference", "c1")
    assert model_call_failure(rejected).code == "key_rejected"
    other = CommandExecutionError("RuntimeError", "boom", {}, False, "core.model_inference", "c1")
    failure = model_call_failure(other)
    assert failure.code == "model_call_failed" and failure.message == "boom" and failure.retryable is False
    via_text = RuntimeError("Command execution failed: ProviderError: Anthropic call failed "
                            "(provider_rate_limited, HTTP 429 rate_limit_error): slow down")
    assert model_call_failure(via_text).code == "provider_rate_limited"
    assert model_call_failure(via_text).retryable is True
