"""
Motet - Log Safety

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    What every Motet process's logs may never contain: a traceback's local
    variables, and the password in a URL's userinfo. ``install()`` runs when
    the ``motet`` package is imported, so it covers every process that runs
    Motet code (Taskiq workers, the API, the scheduler, seats, the MCP
    manager, migrators, one-shot ``python -m motet...`` tools) before any of
    them logs, whatever logging setup it later chooses.

    - structlog: the module-level Rich and dict traceback formatters are
      switched to ``show_locals=False`` (a ``ConsoleRenderer()`` built with
      its default formatter, and structlog's own unconfigured default, render
      frames and the exception without locals). An unconfigured structlog
      gets Motet's default chain: structlog's own processors with plain
      tracebacks, and the rendered line passed through ``redact_secrets``.
    - stdlib ``logging``: a log record factory redacts each record's message
      and formats its exception (frames and message, never locals) with
      credentials redacted, for every library's logger (redis-py, Taskiq,
      asyncio, uvicorn).
    - uncaught exceptions (``sys.excepthook``, ``threading.excepthook``) print
      the plain traceback with credentials redacted.

    A person's content (a command's inputs and results, a search query,
    conversation text, model output) is not written to a log at all: a line
    that would name it logs ``content_shape(value)``, its kind and size. On a
    developer stack (``MOTET_STACK_KIND=developer``) with ``MOTET_LOG_CONTENT``
    on and ``MOTET_LOG_LEVEL=DEBUG``, ``content_shape`` returns the value
    itself, for a developer debugging their own stack
    (``log_content_enabled``); a production stack refuses to start with the
    switch on (``motet.core.utils.env.enforce_stack_policy``).

Dependencies:
    - structlog: the default chain and the traceback formatters it ships
    - logging / traceback: the stdlib record factory and exception formatting
    - re: the URL-credential pattern

Usage:
    from motet.log_safety import RedactingRenderer, content_shape, redact_secrets

    redact_secrets("redis://user:pw@host:6379/0")  # 'redis://user:***@host:6379/0'
    logger.info("tool_called", parameters=content_shape({"query": "..."}))  # {'keys': ['query']}
    structlog.configure(processors=[..., RedactingRenderer(structlog.processors.JSONRenderer())])

Notes:
    - ``redact_secrets`` replaces the password of any ``scheme://user:password@``
      URL (redis, rediss, postgres, postgresql+asyncpg, http, https, amqp...)
      with ``***``; the user name, host, port and path stay readable. The
      password ends where ``urllib.parse.urlsplit`` ends it: at the last
      ``@`` before the netloc's ``/``, ``?`` or ``#``.
    - Redaction runs on the rendered line (structlog) and on the formatted
      message and exception (stdlib), so a URL in the event, any field, a
      nested value, or an exception's message is covered alike.
    - A chain configured with ``structlog.configure(processors=...)`` must end
      in ``RedactingRenderer``; ``motet.core.observability.logging`` builds
      the API's JSON and the consoles' chains that way, and a unit test keeps
      every other ``structlog.configure`` in ``motet/`` free of ``processors``.
    - A record whose arguments cannot be formatted prints its redacted
      template and the error type, never the arguments.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
import traceback
from typing import Any, Optional

import structlog

# scheme://user:password@ — user stops at the first ':' and password at the
# last '@' before the netloc ends, the same split urlsplit makes.
_URL_CREDENTIALS = re.compile(
    r"(?P<keep>[A-Za-z][A-Za-z0-9+.\-]*://[^\s/?#:'\"<>]*:)[^\s/?#'\"<>]*@"
)

REDACTED = "***"


def log_content_enabled() -> bool:
    """Whether log lines may carry a person's content: a developer stack, ``MOTET_LOG_CONTENT`` on, at DEBUG.

    Never on a production stack (``MOTET_STACK_KIND`` unset counts as one),
    whatever the other two say.
    """
    from motet.core.utils.env import STACK_DEVELOPER, env_flag, stack_kind

    return (stack_kind() == STACK_DEVELOPER and env_flag("MOTET_LOG_CONTENT")
            and (os.environ.get("MOTET_LOG_LEVEL") or "").strip().upper() == "DEBUG")


def content_shape(value: Any) -> Any:
    """What a log line may say about a person's content: its kind and size, never the text.

    A string or bytes is its length, a mapping its key names (at most 50),
    a list or tuple its length; None stays None. Key names of a tool's
    arguments are its schema's, which are metadata. With
    ``log_content_enabled()`` (a developer stack only) the value itself.
    """
    if value is None:
        return None
    if log_content_enabled():
        return value
    if isinstance(value, (str, bytes, bytearray)):
        return {"chars": len(value)}
    if isinstance(value, dict):
        return {"keys": sorted(str(key) for key in value)[:50]}
    if isinstance(value, (list, tuple, set, frozenset)):
        return {"items": len(value)}
    return {"type": type(value).__name__}


def redact_secrets(text: str) -> str:
    """``text`` with the password of every ``scheme://user:password@`` URL shown as ``***``."""
    if "://" not in text or "@" not in text:
        return text
    return _URL_CREDENTIALS.sub(rf"\g<keep>{REDACTED}@", text)


class RedactingRenderer:
    """Wrap a structlog renderer (the chain's last processor) so its line passes ``redact_secrets``."""

    def __init__(self, renderer: Any) -> None:
        self.renderer = renderer

    def __call__(self, logger: Any, method_name: str, event_dict: Any) -> Any:
        out = self.renderer(logger, method_name, event_dict)
        if isinstance(out, str):
            return redact_secrets(out)
        if isinstance(out, (bytes, bytearray)):
            text = bytes(out).decode("utf-8", "surrogateescape")
            clean = redact_secrets(text)
            return out if clean == text else clean.encode("utf-8", "surrogateescape")
        return out


def console_renderer(**kwargs: Any) -> RedactingRenderer:
    """structlog's ``ConsoleRenderer`` with plain tracebacks (frames and message, no locals), redacted."""
    kwargs["exception_formatter"] = structlog.dev.plain_traceback
    return RedactingRenderer(structlog.dev.ConsoleRenderer(**kwargs))


def default_processors() -> list:
    """structlog's built-in default chain, with plain tracebacks and the rendered line redacted."""
    return [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.StackInfoRenderer(),
        structlog.dev.set_exc_info,
        structlog.processors.TimeStamper(fmt="%Y-%m-%d %H:%M:%S", utc=False),
        console_renderer(),
    ]


def _no_locals_in_structlog_formatters() -> None:
    # The formatter instances structlog uses as defaults: ConsoleRenderer's
    # exception_formatter default and dict_tracebacks' transformer.
    for name in (
        "rich_traceback",
        "rich_monochrome_traceback",
        "default_exception_formatter",
        "default_monochrome_exception_formatter",
    ):
        formatter = getattr(structlog.dev, name, None)
        if formatter is not None and hasattr(formatter, "show_locals"):
            formatter.show_locals = False
    transformer = getattr(structlog.processors.dict_tracebacks, "format_exception", None)
    if transformer is not None and hasattr(transformer, "show_locals"):
        transformer.show_locals = False
    structlog.tracebacks.SHOW_LOCALS = False


def _redact_structlog_chain() -> None:
    if not structlog.is_configured():
        structlog.configure(processors=default_processors())
        return
    processors = list(structlog.get_config()["processors"])
    if processors and not isinstance(processors[-1], RedactingRenderer):
        structlog.configure(processors=[*processors[:-1], RedactingRenderer(processors[-1])])


_traceback_formatter = logging.Formatter()


def _redact_record(record: logging.LogRecord) -> None:
    try:
        message = record.getMessage()
    except (TypeError, ValueError, KeyError, IndexError) as exc:  # arguments that don't fit the template: never print them
        record.msg = f"{redact_secrets(str(record.msg))} (log arguments not formatted: {type(exc).__name__})"
        record.args = ()
    else:
        clean = redact_secrets(message)
        if clean != message:
            record.msg, record.args = clean, ()
    if record.exc_info and record.exc_info[0] is not None and not record.exc_text:
        # Formatter.format uses exc_text when set, so the handler prints this text.
        record.exc_text = redact_secrets(_traceback_formatter.formatException(record.exc_info))
    if record.stack_info:
        record.stack_info = redact_secrets(record.stack_info)


def _install_record_factory() -> None:
    base = logging.getLogRecordFactory()
    if getattr(base, "_motet_redacting", False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = base(*args, **kwargs)
        _redact_record(record)
        return record

    factory._motet_redacting = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)


def _redacted_traceback(exc_type: Any, exc: Optional[BaseException], tb: Any) -> str:
    return redact_secrets("".join(traceback.format_exception(exc_type, exc, tb)))


def _excepthook(exc_type: Any, exc: BaseException, tb: Any) -> None:
    sys.stderr.write(_redacted_traceback(exc_type, exc, tb))


def _thread_excepthook(args: Any) -> None:
    if args.exc_type is SystemExit:
        return
    name = args.thread.name if args.thread is not None else threading.get_ident()
    sys.stderr.write(f"Exception in thread {name}:\n"
                     + _redacted_traceback(args.exc_type, args.exc_value, args.exc_traceback))


def install() -> None:
    """Apply the rules above to this process. Idempotent; leaves a non-default excepthook alone."""
    _no_locals_in_structlog_formatters()
    _redact_structlog_chain()
    _install_record_factory()
    if sys.excepthook is sys.__excepthook__:
        sys.excepthook = _excepthook
    if threading.excepthook is threading.__excepthook__:
        threading.excepthook = _thread_excepthook


__all__ = ["REDACTED", "RedactingRenderer", "console_renderer", "content_shape", "default_processors", "install", "log_content_enabled", "redact_secrets"]
