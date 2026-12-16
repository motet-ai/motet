"""
Motet - API Public Errors

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-07

Description:
    HTTP rendering of the public error contract. An API failure answers with
    its real status and a JSON body
    ``{"detail": <user-safe message>, "code", "retryable", "retry_after_seconds"}``
    (plus ``error_type`` for a command's own error) and a ``Retry-After``
    header when a retry should wait. ``detail`` stays a string so clients that
    read only ``detail`` keep working.

Dependencies:
    - fastapi: HTTPException, JSONResponse, exception handlers
    - motet.core.commands.public_errors: PublicError, classification, CommandDispatchError

Usage:
    from motet.interfaces.api.shared.errors import public_http_error, raise_for_dispatch_failure

    try:
        result = await asyncio.to_thread(global_invoker.execute_command, command)
    except Exception as exc:
        raise_for_dispatch_failure(exc, operation="list_conversations")

    raise public_http_error(public_error(PublicErrorCode.CONVERSATION_NOT_FOUND))

Notes:
    - ``register_error_handlers(app)`` renders ``PublicHTTPException``,
      ``PublicErrorException`` and any uncaught ``CommandDispatchError`` (an
      endpoint that dispatches without catching, such as artifact upload)
      in this shape, and any uncaught ``RecordUnreadable`` (a stored record
      that is there but does not decrypt) as ``record_unreadable`` (500),
      any uncaught ``VaultUnavailable`` (a vault read that could not reach
      its store) as ``unavailable`` (503, retryable),
      and ``AuthRefused`` from authentication (``organization_not_member``
      403, ``organization_required`` 400, and ``access_denied`` 403 for a
      route a permission-set role does not reach or an origin an identity
      provider does not list).
      ``create_app`` calls it.
    - The internal reason is logged with the operation name, never returned.
"""

from __future__ import annotations

from typing import Any, NoReturn, Optional

import structlog
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from motet.core.commands.public_errors import (
    CommandDispatchError,
    PublicError,
    PublicErrorCode,
    PublicErrorException,
    public_error,
    public_error_for,
)

logger = structlog.get_logger(__name__)


class PublicHTTPException(HTTPException):
    """An HTTPException that carries a ``PublicError`` (rendered with its code and retry hint)."""

    def __init__(self, error: PublicError) -> None:
        super().__init__(
            status_code=error.http_status,
            detail=error.message,
            headers=error.http_headers() or None,
        )
        self.error = error


def public_http_error(error: PublicError) -> PublicHTTPException:
    """The exception to raise for ``error``."""
    return PublicHTTPException(error)


def public_error_response(error: PublicError) -> JSONResponse:
    """A JSON response for ``error`` (status, body and ``Retry-After``)."""
    return JSONResponse(error.http_body(), status_code=error.http_status, headers=error.http_headers() or None)


def raise_for_dispatch_failure(
    exc: BaseException,
    *,
    operation: str,
    default: PublicErrorCode = PublicErrorCode.UNAVAILABLE,
    **log_fields: Any,
) -> NoReturn:
    """Log ``exc`` with its internal reason and raise the public error for it."""
    error = public_error_for(exc, default=default)
    logger.warning(
        "api_dispatch_failed",
        operation=operation,
        code=error.code.value,
        http_status=error.http_status,
        error=str(exc),
        error_type=type(exc).__name__,
        **log_fields,
    )
    raise PublicHTTPException(error) from exc


def raise_for_envelope_error(
    error_type: Optional[str],
    message: str,
    *,
    operation: str,
    default: PublicErrorCode = PublicErrorCode.UNAVAILABLE,
    **log_fields: Any,
) -> NoReturn:
    """Raise the public error for a command that answered with an error envelope."""
    text = f"{error_type}: {message}" if error_type else message
    raise_for_dispatch_failure(RuntimeError(text), operation=operation, default=default, **log_fields)


async def _public_http_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, PublicHTTPException)
    return public_error_response(exc.error)


async def _public_error_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, PublicErrorException)
    return public_error_response(exc.error)


async def _auth_refused_handler(request: Request, exc: Exception) -> JSONResponse:
    from motet.core.security.auth import AuthRefused

    assert isinstance(exc, AuthRefused)
    return public_error_response(exc.error)


async def _dispatch_error_handler(request: Request, exc: Exception) -> JSONResponse:
    error = public_error_for(exc, default=PublicErrorCode.UNAVAILABLE)
    logger.warning(
        "api_dispatch_failed_uncaught",
        path=request.url.path,
        method=request.method,
        code=error.code.value,
        error=str(exc),
    )
    return public_error_response(error)


async def _record_unreadable_handler(request: Request, exc: Exception) -> JSONResponse:
    # The store already logged stored_record_unreadable with the key and reason.
    logger.error("api_record_unreadable", path=request.url.path, method=request.method, error=str(exc))
    return public_error_response(public_error(PublicErrorCode.RECORD_UNREADABLE))


async def _vault_unavailable_handler(request: Request, exc: Exception) -> JSONResponse:
    # The vault already logged vault_read_unavailable with the key and reason.
    logger.error("api_vault_unavailable", path=request.url.path, method=request.method,
                 credential_key=getattr(exc, "credential_key", None))
    return public_error_response(public_error(PublicErrorCode.UNAVAILABLE))


def register_error_handlers(app: FastAPI) -> None:
    """Render public errors (and uncaught dispatch failures, unreadable records and vault outages) in the contract shape."""
    from motet.core.security.record_errors import RecordUnreadable, VaultUnavailable

    from motet.core.security.auth import AuthRefused

    app.add_exception_handler(PublicHTTPException, _public_http_exception_handler)
    app.add_exception_handler(AuthRefused, _auth_refused_handler)
    app.add_exception_handler(PublicErrorException, _public_error_exception_handler)
    app.add_exception_handler(CommandDispatchError, _dispatch_error_handler)
    app.add_exception_handler(RecordUnreadable, _record_unreadable_handler)
    app.add_exception_handler(VaultUnavailable, _vault_unavailable_handler)


__all__ = [
    "PublicHTTPException",
    "public_error_response",
    "public_http_error",
    "raise_for_dispatch_failure",
    "raise_for_envelope_error",
    "register_error_handlers",
]
