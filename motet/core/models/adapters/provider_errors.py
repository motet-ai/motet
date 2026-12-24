"""
Motet - Provider Errors

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    A model provider's refusal as plain data. Provider SDKs (anthropic,
    openai, google-genai) raise exceptions that hold the HTTP request and
    response objects; those never leave the provider boundary. Here they
    become a ``ProviderError`` whose fields are all plain values: the
    provider, a stable ``code``, the HTTP status, the provider's own error
    type and message, its request id, ``retryable`` and, when the provider
    sent one, ``retry_after_seconds``.

    Codes:

    ============================  =========  ===============================================
    code                          retryable  when
    ============================  =========  ===============================================
    ``provider_billing``          no         no credit or quota (402, ``insufficient_quota``,
                                             "credit balance is too low" ...)
    ``provider_auth``             no         the key was refused (401, 403)
    ``provider_model_not_found``  no         the model does not exist for this key (404)
    ``provider_prompt_too_long``  no         a 4xx saying the prompt is longer than the model
                                             takes ("prompt is too long",
                                             ``context_length_exceeded``, "maximum context
                                             length", "input token count ... exceeds")
    ``provider_bad_request``      no         any other 4xx: the request itself is wrong
    ``provider_rate_limited``     yes        429, and a quota over a time window ("per minute",
                                             Gemini's free tier) even in billing words
    ``provider_overloaded``       yes        5xx, 529
    ``provider_timeout``          yes        the call timed out (SDK timeout, 408, 504)
    ``provider_unreachable``      yes        no connection to the provider
    ``provider_error``            no         an SDK error with none of the above
    ============================  =========  ===============================================

    ``retryable`` is about the same request later: the SDK has already
    retried rate limits, 5xx and connection errors by the time a
    ``ProviderError`` exists.

Dependencies:
    - motet.core.types: ``ErrorEvent`` (a stream's terminal error)
    - motet.core.models.provider_keys: provider display names (imported lazily)

Usage:
    from motet.core.models.adapters.provider_errors import provider_error_from, provider_error_event

    try:
        result = await_sdk(client.messages.create(**params))
    except Exception as exc:
        mapped = provider_error_from(exc, "anthropic")
        if mapped is None:
            raise
        raise mapped from exc

    # In an adapter's stream():
    except Exception as exc:
        yield provider_error_event(exc, self.provider)

Notes:
    - ``str(ProviderError)`` reads ``Anthropic call failed (provider_billing,
      HTTP 400 invalid_request_error): <the provider's message>``; the code
      stays readable where only the text crosses a boundary
      (``provider_error_code_in``).
    - ``model_call_failure`` describes any failed model call (a
      ``ProviderError``, ``core.model_inference``'s ``CommandExecutionError``,
      a refused tenant key, or anything else) as ``(code, message,
      retryable)`` for callers such as memory extraction.
    - Gemini answers a request-rate quota (its free tier's requests per
      minute or per day) with 429 ``RESOURCE_EXHAUSTED`` and the words
      "exceeded your current quota ... check your plan and billing": a quota
      that names a time window, in the message or the ``QuotaFailure``
      details, is ``provider_rate_limited``, and the ``RetryInfo`` detail's
      ``retryDelay`` is the retry hint. A quota with no window, or an error
      typed ``insufficient_quota`` (OpenAI's), stays ``provider_billing``.
    - Only exceptions raised by a provider SDK or its HTTP client are
      mapped; anything else is left as it is.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List, Optional

from ...types import ErrorEvent
from ..endpoint_addresses import AddressRefused


class ProviderErrorCode(str, Enum):
    """Why a provider refused or failed a call."""

    BILLING = "provider_billing"
    AUTH = "provider_auth"
    MODEL_NOT_FOUND = "provider_model_not_found"
    PROMPT_TOO_LONG = "provider_prompt_too_long"
    BAD_REQUEST = "provider_bad_request"
    RATE_LIMITED = "provider_rate_limited"
    OVERLOADED = "provider_overloaded"
    TIMEOUT = "provider_timeout"
    UNREACHABLE = "provider_unreachable"
    ERROR = "provider_error"


RETRYABLE_CODES = frozenset(
    {
        ProviderErrorCode.RATE_LIMITED,
        ProviderErrorCode.OVERLOADED,
        ProviderErrorCode.TIMEOUT,
        ProviderErrorCode.UNREACHABLE,
    }
)

# Root packages whose exceptions are a provider's (SDKs and the HTTP clients under them).
_SDK_PACKAGES = frozenset({"anthropic", "openai", "google", "httpx", "httpx2", "httpcore", "requests"})
_MESSAGE_CHARS = 1000

# Out of credit or quota, by the provider's error type or code ...
_BILLING_TYPES = frozenset(
    {
        "billing_error",
        "insufficient_quota",
        "billing_not_active",
        "billing_hard_limit_reached",
        "exceeded_current_quota_error",
        "insufficient_balance",
    }
)
# ... or by its message (Anthropic answers a 400 invalid_request_error).
_BILLING_TEXT = (
    "credit balance",
    "insufficient balance",
    "insufficient_quota",
    "exceeded your current quota",
    "exceeded_current_quota",
    "purchase credits",
)
# ... unless the quota is a rate over a time window (Gemini's free tier says "per minute", its quota ids
# "PerMinute" / "PerDay"): that clears by itself, so it is a rate limit.
_RATE_WINDOW_TEXT = ("per minute", "perminute", "per second", "persecond", "per hour", "perhour", "per day",
                     "perday")
_AUTH_TYPES = frozenset({"authentication_error", "permission_error", "invalid_api_key", "unauthenticated",
                         "permission_denied"})
_NOT_FOUND_TYPES = frozenset({"not_found_error", "model_not_found", "not_found"})
_RATE_TYPES = frozenset({"rate_limit_error", "rate_limit_exceeded", "resource_exhausted"})
_OVERLOADED_TYPES = frozenset({"overloaded_error", "api_error", "unavailable", "internal", "server_error"})
_TIMEOUT_TYPES = frozenset({"deadline_exceeded", "timeout_error"})
# google-genai gives a gRPC-style status name, not an HTTP status, on some errors.
_GRPC_STATUS = {
    "INVALID_ARGUMENT": 400,
    "FAILED_PRECONDITION": 400,
    "UNAUTHENTICATED": 401,
    "PERMISSION_DENIED": 403,
    "NOT_FOUND": 404,
    "RESOURCE_EXHAUSTED": 429,
    "INTERNAL": 500,
    "UNAVAILABLE": 503,
    "DEADLINE_EXCEEDED": 504,
}
# A prompt longer than the model takes, by the provider's error code or its words (Anthropic, OpenAI, DeepSeek,
# Gemini, xAI, Moonshot).
_PROMPT_TOO_LONG_TYPES = frozenset({"context_length_exceeded"})
_PROMPT_TOO_LONG_TEXT = (
    "prompt is too long",
    "context_length_exceeded",
    "maximum context length",
    "maximum prompt length",
    "exceeds the maximum number of tokens",
    "exceeded model token limit",
)
_CODE_IN_TEXT = re.compile(r"\((provider_[a-z_]+)[,)]")


def _label(provider: str) -> str:
    try:
        from motet.core.models.provider_keys import PROVIDER_LABELS

        return PROVIDER_LABELS.get(provider, provider or "The provider")
    except Exception:  # noqa: BLE001 - a display name is never worth failing over
        return provider or "The provider"


class ProviderError(RuntimeError):
    """A provider refused or failed a call. Every attribute is a plain value.

    ``provider_message`` is the provider's own text; ``str()`` adds the
    provider, the code and the status in front of it.
    """

    def __init__(
        self,
        *,
        provider: str,
        code: ProviderErrorCode,
        message: str,
        status_code: Optional[int] = None,
        provider_error_type: Optional[str] = None,
        request_id: Optional[str] = None,
        retry_after_seconds: Optional[int] = None,
    ) -> None:
        self.provider = str(provider or "")
        self.code = ProviderErrorCode(code).value
        self.provider_message = (str(message or "").strip() or "no message")[:_MESSAGE_CHARS]
        self.status_code = status_code if isinstance(status_code, int) else None
        self.provider_error_type = str(provider_error_type) if provider_error_type else None
        self.request_id = str(request_id) if request_id else None
        self.retryable = ProviderErrorCode(code) in RETRYABLE_CODES
        self.retry_after_seconds = retry_after_seconds if self.retryable else None
        where = self.code
        if self.status_code is not None:
            where += f", HTTP {self.status_code}"
        if self.provider_error_type:
            where += f" {self.provider_error_type}" if self.status_code is not None else f", {self.provider_error_type}"
        super().__init__(f"{_label(self.provider)} call failed ({where}): {self.provider_message}")

    def details(self) -> Dict[str, Any]:
        """The plain fields, for logs and error envelopes."""
        return {
            "provider": self.provider,
            "code": self.code,
            "status_code": self.status_code,
            "provider_error_type": self.provider_error_type,
            "provider_message": self.provider_message,
            "request_id": self.request_id,
            "retryable": self.retryable,
            "retry_after_seconds": self.retry_after_seconds,
        }

    def to_error_event(self) -> ErrorEvent:
        """The stream's terminal ``ErrorEvent`` for this error."""
        return ErrorEvent(
            error_type=self.provider_error_type or "ProviderError",
            message=self.provider_message,
            code=self.code,
            provider=self.provider,
            status_code=self.status_code,
            retryable=self.retryable,
            request_id=self.request_id,
        )

    @classmethod
    def from_error_event(cls, event: ErrorEvent, *, provider: str = "") -> Optional["ProviderError"]:
        """The ``ProviderError`` an adapter's ``ErrorEvent`` carries, or None for an event without a code."""
        code = getattr(event, "code", None)
        if not code:
            return None
        try:
            parsed = ProviderErrorCode(code)
        except ValueError:
            parsed = ProviderErrorCode.ERROR
        error_type = event.error_type if event.error_type != "ProviderError" else None
        return cls(
            provider=getattr(event, "provider", None) or provider,
            code=parsed,
            message=event.message,
            status_code=getattr(event, "status_code", None),
            provider_error_type=error_type,
            request_id=getattr(event, "request_id", None),
        )


def _is_sdk_error(exc: BaseException) -> bool:
    for klass in type(exc).__mro__:
        root = (getattr(klass, "__module__", "") or "").split(".")[0]
        if root in _SDK_PACKAGES:
            return True
    return False


def _address_refused(exc: Optional[BaseException]) -> bool:
    for _ in range(8):
        if exc is None:
            return False
        if isinstance(exc, AddressRefused):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _status_of(exc: BaseException) -> Optional[int]:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status
    code = getattr(exc, "code", None)  # google-genai: the HTTP status is ``code``
    if isinstance(code, int) and 100 <= code < 600:
        return code
    grpc = getattr(exc, "status", None)
    if isinstance(grpc, str) and grpc.upper() in _GRPC_STATUS:
        return _GRPC_STATUS[grpc.upper()]
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


def _error_body(exc: BaseException) -> Dict[str, Any]:
    """The provider's error object: Anthropic nests it under ``error``, OpenAI's SDK hands it over bare."""
    body = getattr(exc, "body", None)
    if body is None:
        body = getattr(exc, "details", None)  # google-genai
    if isinstance(body, list) and len(body) == 1:
        body = body[0]
    if not isinstance(body, dict):
        return {}
    inner = body.get("error")
    return inner if isinstance(inner, dict) else body


def _text(value: Any) -> Optional[str]:
    return str(value).strip() if isinstance(value, (str, int)) and str(value).strip() else None


def _retry_after(exc: BaseException) -> Optional[int]:
    headers = getattr(getattr(exc, "response", None), "headers", None)
    try:
        raw = headers.get("retry-after") if headers is not None else None
    except Exception:  # noqa: BLE001 - a header we cannot read is no hint
        return None
    try:
        seconds = int(float(str(raw))) if raw is not None else None
    except ValueError:
        return None
    return seconds if seconds is not None and seconds >= 0 else None


def _details(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    details = body.get("details")
    return [d for d in details if isinstance(d, dict)] if isinstance(details, list) else []


def _quota_ids(body: Dict[str, Any]) -> str:
    """The quota ids and metrics a Google ``QuotaFailure`` detail names, as one string."""
    out = []
    for detail in _details(body):
        for violation in detail.get("violations") or []:
            if isinstance(violation, dict):
                out += [str(violation.get(k)) for k in ("quotaId", "quotaMetric") if violation.get(k)]
    return " ".join(out)


def _retry_delay(body: Dict[str, Any]) -> Optional[int]:
    """Seconds from a Google ``RetryInfo`` detail's ``retryDelay`` (\"21s\", \"0.5s\")."""
    for detail in _details(body):
        delay = detail.get("retryDelay")
        if isinstance(delay, str) and delay.endswith("s"):
            try:
                return max(0, math.ceil(float(delay[:-1])))
            except ValueError:
                return None
    return None


def _class_names(exc: BaseException) -> str:
    return " ".join(k.__name__ for k in type(exc).__mro__)


def _classify(status: Optional[int], kinds: set, text: str, names: str) -> ProviderErrorCode:
    lowered = text.lower()
    if ((status == 429 or kinds & _RATE_TYPES) and not kinds & _BILLING_TYPES
            and any(window in lowered for window in _RATE_WINDOW_TEXT)):
        return ProviderErrorCode.RATE_LIMITED
    if status == 402 or kinds & _BILLING_TYPES or any(marker in lowered for marker in _BILLING_TEXT):
        return ProviderErrorCode.BILLING
    if status in (401, 403) or kinds & _AUTH_TYPES:
        return ProviderErrorCode.AUTH
    if status == 404 or kinds & _NOT_FOUND_TYPES:
        return ProviderErrorCode.MODEL_NOT_FOUND
    if status == 429 or kinds & _RATE_TYPES:
        return ProviderErrorCode.RATE_LIMITED
    if status in (408, 504) or kinds & _TIMEOUT_TYPES:
        return ProviderErrorCode.TIMEOUT
    if (status is not None and status >= 500) or kinds & _OVERLOADED_TYPES:
        return ProviderErrorCode.OVERLOADED
    if ((status is None or 400 <= status < 500)
            and (kinds & _PROMPT_TOO_LONG_TYPES or any(marker in lowered for marker in _PROMPT_TOO_LONG_TEXT))):
        return ProviderErrorCode.PROMPT_TOO_LONG
    if status is not None and 400 <= status < 500:
        return ProviderErrorCode.BAD_REQUEST
    if "Timeout" in names:
        return ProviderErrorCode.TIMEOUT
    if any(n in names for n in ("APIConnectionError", "ConnectError", "NetworkError", "RemoteProtocolError",
                                "ConnectionError")):
        return ProviderErrorCode.UNREACHABLE
    return ProviderErrorCode.ERROR


def provider_error_from(exc: BaseException, provider: str) -> Optional[ProviderError]:
    """``exc`` as a ``ProviderError`` when a provider SDK raised it, else None.

    Reads only plain fields (status, the provider's error type and code,
    its message, the request id, ``retry-after``). The SDK's request and
    response objects are never kept.
    """
    if isinstance(exc, ProviderError):
        return exc
    if not _is_sdk_error(exc):
        return None
    status = _status_of(exc)
    body = _error_body(exc)
    error_type = _text(body.get("type")) or _text(getattr(exc, "type", None))
    error_code = _text(body.get("code")) if not isinstance(body.get("code"), int) else None
    error_code = error_code or (_text(getattr(exc, "code", None)) if isinstance(getattr(exc, "code", None), str) else None)
    grpc = getattr(exc, "status", None)
    kinds = {str(k).lower() for k in (error_type, error_code, grpc) if k}
    message = _text(body.get("message")) or _text(getattr(exc, "message", None)) or str(exc)
    request_id = _text(getattr(exc, "request_id", None))
    names = _class_names(exc)
    retry_after = _retry_after(exc)
    if retry_after is None:
        retry_after = _retry_delay(body)
    code = _classify(status, kinds, f"{message} {error_type or ''} {error_code or ''} {_quota_ids(body)}", names)
    if _address_refused(exc):
        # The SDK reports only "Connection error."; the address is in the worker's log, not here.
        message = "The endpoint's address is not one Motet may connect to; the worker's log names it."
    if status is None and code == ProviderErrorCode.TIMEOUT and message == str(exc):
        message = "The request to the provider timed out."
    return ProviderError(
        provider=provider,
        code=code,
        message=message,
        status_code=status,
        provider_error_type=error_type or error_code or (_text(grpc) if isinstance(grpc, str) else None),
        request_id=request_id,
        retry_after_seconds=retry_after,
    )


def provider_error_event(exc: BaseException, provider: str) -> ErrorEvent:
    """A stream's terminal ``ErrorEvent`` for ``exc``: coded when a provider SDK raised it."""
    mapped = provider_error_from(exc, provider)
    if mapped is not None:
        return mapped.to_error_event()
    return ErrorEvent(error_type=type(exc).__name__, message=str(exc))


def provider_error_code_in(text: Any) -> Optional[str]:
    """The ``provider_*`` code in a ``ProviderError``'s text, after it crossed a boundary as a string."""
    match = _CODE_IN_TEXT.search(str(text or ""))
    return match.group(1) if match else None


@dataclass(frozen=True)
class ModelCallFailure:
    """A failed model call, described for a caller that logs and reports it."""

    code: str
    message: str
    retryable: bool


def model_call_failure(exc: BaseException) -> ModelCallFailure:
    """``(code, message, retryable)`` for any failed model call.

    Reads, in order: a ``ProviderError``; the ``CommandExecutionError``
    ``motet.do(model_inference, ...)`` raises (its ``details`` carry the
    provider error's fields); a refused or rejected key (its ``reason``:
    ``key_rejected``, ``no_key``, ``allowance_exhausted`` ...); a
    blocked budget (``budget_exceeded``); else ``model_call_failed`` with
    the exception's text.
    """
    if isinstance(exc, ProviderError):
        return ModelCallFailure(exc.code, str(exc), exc.retryable)
    details = getattr(exc, "details", None)
    details = details if isinstance(details, dict) else {}
    message = str(getattr(exc, "message", None) or exc)[:_MESSAGE_CHARS]
    error_type = str(getattr(exc, "error_type", None) or type(exc).__name__)
    code = details.get("code")
    if isinstance(code, str) and code.startswith("provider_"):
        return ModelCallFailure(code, message, bool(details.get("retryable")))
    reason = details.get("reason") if isinstance(details.get("reason"), str) else getattr(exc, "reason", None)
    if error_type.startswith("ProviderKey") and reason:
        return ModelCallFailure(str(reason), message, False)
    if "BudgetExceeded" in error_type:
        return ModelCallFailure("budget_exceeded", message, False)
    from_text = provider_error_code_in(message)
    if from_text:
        try:
            return ModelCallFailure(from_text, message, ProviderErrorCode(from_text) in RETRYABLE_CODES)
        except ValueError:
            pass
    return ModelCallFailure("model_call_failed", message, bool(getattr(exc, "recoverable", False)))


__all__ = [
    "ModelCallFailure",
    "ProviderError",
    "ProviderErrorCode",
    "RETRYABLE_CODES",
    "model_call_failure",
    "provider_error_code_in",
    "provider_error_event",
    "provider_error_from",
]
