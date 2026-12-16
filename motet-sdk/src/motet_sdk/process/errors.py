"""
Motet SDK - Bundle process errors: the named errors as Python exceptions.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-19

Description:
    An error reply names its error (``error.data.name``, see
    ``motet_sdk.process.wire.ERRORS``). ``raise_for_error`` turns one into the
    exception bundle code expects: a failed command is ``CommandExecutionError``
    (or ``GatherExecutionError`` / ``ApplyExecutionError`` when the details say
    so), a refused permission is ``BundlePermissionRefused`` (a
    ``PermissionError``), a helper's own error is the builtin it raised
    (``ValueError``, ``RuntimeError``, ...; a required bundle secret that is
    not set is ``BundleSecretMissing``, a ``LookupError``), and a suspended wait is
    ``CallSuspended``, a ``BaseException`` that unwinds the body without being
    caught by ``except Exception``. ``error_from_exception`` does the reverse
    for the bundle's side: the exception a function raised becomes a
    ``CallFailed`` error with its traceback as text.

    Usage:
        from motet_sdk.process.errors import raise_for_error
        raise_for_error(reply["error"], method="compose.do")   # raises the matching exception
"""

from __future__ import annotations

import traceback as _traceback
from typing import Any, Dict, Optional, Tuple, Type

from motet_sdk.bundle_credentials import BundleSecretMissing
from motet_sdk.models import ApplyExecutionError, CommandExecutionError, GatherExecutionError
from motet_sdk.process import wire


class RemoteError(Exception):
    """An error reply the bundle process received; ``name`` is the named error."""

    def __init__(self, name: str, message: str, details: Optional[Dict[str, Any]] = None,
                 traceback: Optional[str] = None) -> None:
        super().__init__(message)
        self.name = name
        self.message = message
        self.details = dict(details or {})
        self.traceback = traceback

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.name!r}, {self.message!r})"


class ProtocolError(RemoteError):
    """A frame, method, version or parameter the other end did not accept."""


class BundlePermissionRefused(PermissionError, RemoteError):
    """The bundle's manifest does not let its code reach what it asked for."""

    def __init__(self, name: str, message: str, details: Optional[Dict[str, Any]] = None,
                 traceback: Optional[str] = None) -> None:
        RemoteError.__init__(self, name, message, details, traceback)
        PermissionError.__init__(self, message)
        self.bundle_id = str(self.details.get("bundle_id") or "")
        self.area = str(self.details.get("area") or "")


class CallCancelled(RemoteError):
    """The call this code runs under was cancelled or timed out; the runtime has answered it."""


class CallTimeout(RemoteError):
    """The call ran past its deadline."""


class ProcessGone(RemoteError):
    """The session closed (the bundle process exited, or the seat quiesced) while a request was pending."""


class CallSuspended(BaseException):
    """The runtime suspended a resumable wait: the slice ends here and the body re-enters later.

    A ``BaseException`` so a body's ``except Exception`` cannot swallow it.
    """


_HELPER_BUILTINS: Dict[str, Type[BaseException]] = {
    "ValueError": ValueError,
    "TypeError": TypeError,
    "RuntimeError": RuntimeError,
    "KeyError": KeyError,
    "LookupError": LookupError,
    "PermissionError": PermissionError,
    "NotImplementedError": NotImplementedError,
    "AttributeError": AttributeError,
    "TimeoutError": TimeoutError,
    "FileNotFoundError": FileNotFoundError,
}


def _command_error(details: Dict[str, Any]) -> CommandExecutionError:
    base = dict(
        error_type=str(details.get("error_type") or "UnknownError"),
        message=str(details.get("message") or "Command execution failed"),
        details=dict(details.get("details") or {}),
        recoverable=bool(details.get("recoverable", False)),
        command_type=str(details.get("command_type") or "unknown"),
        command_id=str(details.get("command_id") or ""),
    )
    if "total_inputs" in details:
        return ApplyExecutionError(
            **base,
            total_inputs=int(details.get("total_inputs") or 0),
            successful=int(details.get("successful") or 0),
            failed=int(details.get("failed") or 0),
        )
    if "partial_results" in details:
        return GatherExecutionError(**base, partial_results=list(details.get("partial_results") or []))
    return CommandExecutionError(**base)


def exception_for_error(error: Dict[str, Any], *, method: str = "") -> BaseException:
    """The exception an error reply maps to (not raised)."""
    name = wire.error_name(error)
    message = str(error.get("message") or name)
    data = error.get("data") if isinstance(error.get("data"), dict) else {}
    details = dict(data.get("details") or {})
    tb = data.get("traceback") if isinstance(data.get("traceback"), str) else None
    if name == wire.E_COMMAND_FAILED:
        return _command_error(details)
    if name == wire.E_SUSPENDED:
        return CallSuspended()
    if name == wire.E_PERMISSION:
        return BundlePermissionRefused(name, message, details, tb)
    if name == wire.E_CANCELLED:
        return CallCancelled(name, message, details, tb)
    if name == wire.E_TIMEOUT:
        return CallTimeout(name, message, details, tb)
    if name == wire.E_PROCESS_GONE:
        return ProcessGone(name, message, details, tb)
    if name == wire.E_HELPER:
        if details.get("exception") == BundleSecretMissing.__name__:
            missing = BundleSecretMissing(str(details.get("bundle_id") or ""), str(details.get("name") or ""),
                                          message=str(details.get("message") or message))
            setattr(missing, "remote_traceback", tb)
            return missing
        builtin = _HELPER_BUILTINS.get(str(details.get("exception") or ""))
        if builtin is not None:
            exc: BaseException = builtin(str(details.get("message") or message))
            setattr(exc, "remote_traceback", tb)
            return exc
        return RemoteError(name, message, details, tb)
    if name in (wire.E_PROTOCOL,) or error.get("code") in wire.STANDARD_CODES:
        return ProtocolError(name, f"{method}: {message}" if method else message, details, tb)
    return RemoteError(name, message, details, tb)


def raise_for_error(error: Dict[str, Any], *, method: str = "") -> None:
    """Raise the exception an error reply maps to."""
    raise exception_for_error(error, method=method)


def error_from_exception(exc: BaseException, *, name: str = wire.E_CALL_FAILED) -> Tuple[str, str, Dict[str, Any], str]:
    """``(name, message, details, traceback)`` for an exception the bundle's code raised."""
    if isinstance(exc, RemoteError) and exc.name in wire.ERRORS:
        return exc.name, exc.message, dict(exc.details), exc.traceback or ""
    tb = "".join(_traceback.format_exception(type(exc), exc, exc.__traceback__))
    return name, f"{type(exc).__name__}: {exc}", {"exception": type(exc).__name__, "message": str(exc)}, tb


__all__ = [
    "BundlePermissionRefused",
    "CallCancelled",
    "CallSuspended",
    "CallTimeout",
    "ProcessGone",
    "ProtocolError",
    "RemoteError",
    "error_from_exception",
    "exception_for_error",
    "raise_for_error",
]
